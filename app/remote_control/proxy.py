"""HTTP/WebSocket sidecar in front of ttyd.

Serves cacheable fonts + JS, /rc-scrollback, /rc-history, /rc-hist-size, /rc-scroll,
/rc-session-close,
reserved clipboard uploads, and proxies everything else (including the
tty WebSocket) to ttyd on the internal port.

When started with --gate, every request needs the rc_gate cookie except the
login page and POST /rc-login.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import mimetypes
import queue
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from remote_control.gate import LOGIN_PAGE, Gate, clear_cookie, load_gate, set_cookie
from remote_control.history import (
    cancel_copy_mode,
    close_session,
    history_payload,
    list_sessions,
    scroll_history,
    scrollback_payload,
    scrollback_state,
)
from remote_control import files as fs
from remote_control import unpack
from remote_control import adapters, agent_context, devlocal, profiles
from remote_control.agents import write_rc_command
from remote_control.paste import PasteError, paste_dir, reserve_paste_file, write_paste_file
from remote_control import backgrounds
from remote_control.workspaces import change_workspaces, delete_background, snapshot, workspaces_payload
from remote_control.mobile import (
    load_manifest,
    manifest_for_client,
    pick_mobile_font_url,
    request_is_mobile,
    rewrite_index_for_mobile,
)

ASSET_CACHE = "public, max-age=31536000, immutable"
SCRIPT_CACHE = "public, max-age=300"
MAX_HEADER = 1024 * 1024
# Background files are named by a hash of their bytes: they never change.
IMMUTABLE = "private, max-age=31536000, immutable"
_API_EXTRA = [
    ("Cache-Control", "no-store"),
    ("Access-Control-Allow-Origin", "*"),
    ("Access-Control-Allow-Methods", "GET, HEAD, POST, PUT, OPTIONS"),
    ("Access-Control-Allow-Headers", "Content-Type, X-RC-Paste-Name"),
]


def _safe_asset(assets: Path, name: str) -> Path | None:
    if not name or ".." in name or name.startswith("/") or "\\" in name:
        return None
    try:
        root = assets.resolve()
        path = (root / name).resolve()
    except OSError:
        return None
    if path != root and root not in path.parents:
        return None
    if path.is_file():
        return path
    return None


def _rewrite_connection_close(header: bytes) -> bytes:
    lines = header.split(b"\r\n")
    if not lines:
        return header
    out = [lines[0]]
    for line in lines[1:]:
        if not line:
            continue
        if line.lower().startswith(b"connection:"):
            continue
        out.append(line)
    out.append(b"Connection: close")
    return b"\r\n".join(out)


def _header_map(header_block: bytes) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in header_block.split(b"\r\n")[1:]:
        if b":" not in raw:
            continue
        key, value = raw.split(b":", 1)
        out[key.decode("latin1").lower()] = value.decode("latin1").strip()
    return out


def _read_request(sock: socket.socket) -> tuple[bytes, bytes] | None:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            return None
        data += chunk
        if len(data) > MAX_HEADER:
            return None
    header, _, rest = data.partition(b"\r\n\r\n")
    headers = _header_map(header)
    te = (headers.get("transfer-encoding") or "").lower()
    if "chunked" in te:
        body = _read_chunked(sock, rest)
        return header, body or b""
    need = int(headers.get("content-length") or 0)
    body = rest
    while len(body) < need:
        chunk = sock.recv(min(65536, need - len(body)))
        if not chunk:
            break
        body += chunk
    return header, body[:need] if need else body


def _read_chunked(sock: socket.socket, initial: bytes) -> bytes | None:
    buf = initial
    out = b""
    while True:
        while b"\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                return out or None
            buf += chunk
        line, _, buf = buf.partition(b"\r\n")
        try:
            size = int(line.split(b";", 1)[0].strip() or b"0", 16)
        except ValueError:
            return None
        if size == 0:
            return out
        while len(buf) < size + 2:
            chunk = sock.recv(min(65536, size + 2 - len(buf)))
            if not chunk:
                return None
            buf += chunk
        out += buf[:size]
        buf = buf[size:]
        if buf.startswith(b"\r\n"):
            buf = buf[2:]


def _read_http_response(
    sock: socket.socket,
) -> tuple[str, dict[str, str], bytes] | None:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            return None
        data += chunk
        if len(data) > MAX_HEADER:
            return None
    header, _, rest = data.partition(b"\r\n\r\n")
    first = header.split(b"\r\n", 1)[0].decode("latin1", "replace")
    parts = first.split(" ", 2)
    if len(parts) < 2:
        status = "502 Bad Gateway"
    else:
        status = parts[1] + (" " + parts[2] if len(parts) > 2 else "")
    headers = _header_map(header)
    te = (headers.get("transfer-encoding") or "").lower()
    if "chunked" in te:
        body = _read_chunked(sock, rest)
        if body is None:
            return None
        return status, headers, body
    if "content-length" in headers:
        need = int(headers["content-length"])
        body = rest
        while len(body) < need:
            chunk = sock.recv(min(65536, need - len(body)))
            if not chunk:
                break
            body += chunk
        return status, headers, body[:need]
    body = rest
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            break
        body += chunk
    return status, headers, body


def _http_response(
    status: str,
    body: bytes,
    content_type: str,
    extra: list[tuple[str, str]] | None = None,
) -> bytes:
    headers = [
        f"HTTP/1.1 {status}",
        f"Content-Type: {content_type}",
        f"Content-Length: {len(body)}",
        "Connection: close",
    ]
    for key, value in extra or []:
        headers.append(f"{key}: {value}")
    headers.append("")
    headers.append("")
    return ("\r\n".join(headers)).encode("latin1") + body


# A paste larger than this goes in pieces (extra_keys.js keeps them smaller).
HERDR_INPUT_MAX = 1 << 20
# "Ver historial" live: how often it checks the terminal's size, and how
# often a tab's screen is read (herdr panes stream their own changes).
LIVE_SIZE_EVERY_S = 1.0
LIVE_TAB_EVERY_S = 0.15


def _ws_accept(key: str) -> str:
    digest = hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("latin1")).digest()
    return base64.b64encode(digest).decode("ascii")


def _ws_frame(payload: bytes, opcode: int) -> bytes:
    """One unmasked, final WebSocket frame (server to page)."""
    size = len(payload)
    if size < 126:
        head = bytes([0x80 | opcode, size])
    elif size < 1 << 16:
        head = bytes([0x80 | opcode, 126]) + size.to_bytes(2, "big")
    else:
        head = bytes([0x80 | opcode, 127]) + size.to_bytes(8, "big")
    return head + payload


def _recv_exact(conn: socket.socket, size: int) -> bytes | None:
    data = b""
    while len(data) < size:
        part = conn.recv(size - len(data))
        if not part:
            return None
        data += part
    return data


def _ws_read(conn: socket.socket, limit: int) -> tuple[int, bytes] | None:
    """(opcode, unmasked payload) of the page's next WebSocket frame; None when it went away."""
    head = _recv_exact(conn, 2)
    if head is None:
        return None
    size = head[1] & 0x7F
    if size == 126:
        size = int.from_bytes(_recv_exact(conn, 2) or b"\0\0", "big")
    elif size == 127:
        size = int.from_bytes(_recv_exact(conn, 8) or bytes(8), "big")
    if size > limit:
        return None
    mask = _recv_exact(conn, 4) if head[1] & 0x80 else b"\0\0\0\0"
    data = _recv_exact(conn, size) if size else b""
    if mask is None or data is None:
        return None
    return head[0] & 0x0F, bytes(b ^ mask[i % 4] for i, b in enumerate(data))


def _ws_upgrade(conn: socket.socket, key: str) -> None:
    conn.sendall(
        "\r\n".join(
            [
                "HTTP/1.1 101 Switching Protocols",
                "Upgrade: websocket",
                "Connection: Upgrade",
                "Sec-WebSocket-Accept: " + _ws_accept(key),
                "",
                "",
            ]
        ).encode("latin1")
    )


def _splice(left: socket.socket, right: socket.socket) -> None:
    def pump(src: socket.socket, dst: socket.socket) -> None:
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    first = threading.Thread(target=pump, args=(left, right), daemon=True)
    second = threading.Thread(target=pump, args=(right, left), daemon=True)
    first.start()
    second.start()
    first.join()
    second.join()


class Sidecar:
    def __init__(
        self,
        listen_host: str,
        listen_port: int,
        upstream_host: str,
        upstream_port: int,
        assets: Path,
        tmux_socket: str = "cf-remote",
        paste_home: Path | None = None,
        gate_path: Path | None = None,
    ) -> None:
        self.listen_host = listen_host
        self.listen_port = listen_port
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self.assets = assets
        self.tmux_socket = tmux_socket
        self.paste_home = paste_home
        self.gate: Gate | None = load_gate(gate_path) if gate_path is not None else None
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        try:
            paste_dir(self.paste_home).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    def _snapshot_loop(self) -> None:
        # Folder, screen and conversation id of every tab, so a PC restart can
        # bring the workspaces back.
        while not self._stop.wait(10):
            try:
                snapshot(socket=self.tmux_socket)
            except Exception:
                pass
            # A new AI CLI seen in a tab or pane is learned in the background.
            try:
                adapters.scan()
            except Exception:
                pass

    def serve_forever(self) -> None:
        threading.Thread(target=self._snapshot_loop, daemon=True).start()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.listen_host, self.listen_port))
        sock.listen(64)
        sock.settimeout(0.5)
        self._sock = sock
        try:
            while not self._stop.is_set():
                try:
                    conn, _addr = sock.accept()
                except TimeoutError:
                    continue
                except OSError:
                    if self._stop.is_set():
                        break
                    raise
                thread = threading.Thread(
                    target=self._handle, args=(conn,), daemon=True
                )
                thread.start()
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass

    def _handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(30)
            parsed = _read_request(conn)
            if parsed is None:
                return
            header, body = parsed
            first = header.split(b"\r\n", 1)[0].decode("latin1", "replace")
            parts = first.split(" ")
            if len(parts) < 2:
                conn.sendall(_http_response("400 Bad Request", b"bad request", "text/plain"))
                return
            method, raw_target = parts[0], parts[1]
            parsed_url = urlparse(raw_target)
            path = unquote(parsed_url.path)
            if path != "/" and path.endswith("/"):
                path = path.rstrip("/")
            headers = _header_map(header)
            # A local environment's own name (subdomain or its own tunnel):
            # everything there is that server's, Remote Control's included paths.
            hosted = devlocal.share_for_host(_host_name(headers.get("host", "")))
            if hosted is not None:
                self._serve_dev_host(conn, method, header, body, headers, raw_target, hosted)
                return
            if path == "/rc-planner-local":
                self._serve_planner_local(conn, method, headers, body)
                return
            if self.gate is not None and not self.gate.cookie_ok(headers.get("cookie", "")):
                self._serve_gated(conn, method, path, body, headers)
                return
            dev = devlocal.route(raw_target, headers)
            if dev is not None:
                self._serve_dev(conn, method, header, body, headers, dev)
                return
            if path == "/rc-local" and method in ("GET", "POST"):
                self._serve_local(conn, method, body, parse_qs(parsed_url.query))
                return
            if method == "OPTIONS" and path.startswith("/rc-"):
                self._serve_options(conn)
                return
            if method == "POST" and path == "/rc-logout":
                # Only this browser signs out: its cookie expires, and the next
                # load shows the password page again.
                conn.sendall(
                    _http_response(
                        "200 OK",
                        b'{"ok":true}',
                        "application/json; charset=utf-8",
                        [("Cache-Control", "no-store"), ("Set-Cookie", clear_cookie(headers.get("host", "")))],
                    )
                )
                return
            if method in {"GET", "HEAD"} and path.startswith("/rc-assets/"):
                self._serve_asset(
                    conn,
                    path[len("/rc-assets/") :],
                    method == "HEAD",
                    headers,
                )
                return
            if method == "GET" and path.rstrip("/").endswith("/rc-sessions"):
                self._serve_sessions(conn)
                return
            if path.rstrip("/").endswith("/rc-workspaces") and method in ("GET", "POST"):
                self._serve_workspaces(conn, method, body)
                return
            if method == "POST" and path.rstrip("/").endswith("/rc-session-close"):
                self._serve_session_close(conn, parse_qs(parsed_url.query))
                return
            if method == "GET" and path == "/rc-tab-size":
                from remote_control.history import tab_size

                query = parse_qs(parsed_url.query)
                self._json(
                    conn,
                    tab_size(
                        (query.get("tab") or [""])[0],
                        (query.get("prof") or [""])[0],
                        socket=self.tmux_socket,
                        dev=(query.get("dev") or [""])[0],
                    ),
                )
                return
            if method == "POST" and path == "/rc-tab-claim":
                from remote_control.history import claim_tab_size

                query = parse_qs(parsed_url.query)
                try:
                    cols = int((query.get("cols") or ["0"])[0])
                    rows = int((query.get("rows") or ["0"])[0])
                except ValueError:
                    cols = rows = 0
                self._json(
                    conn,
                    claim_tab_size(
                        (query.get("tab") or [""])[0],
                        (query.get("prof") or [""])[0],
                        cols,
                        rows,
                        socket=self.tmux_socket,
                        dev=(query.get("dev") or [""])[0],
                    ),
                )
                return
            if method == "GET" and path.rstrip("/").endswith("/rc-hist-size"):
                self._serve_hist_size(conn, parse_qs(parsed_url.query))
                return
            if method == "GET" and path.rstrip("/").endswith("/rc-scrollback"):
                self._serve_scrollback(conn, parse_qs(parsed_url.query))
                return
            if method == "GET" and path.rstrip("/").endswith("/rc-history"):
                self._serve_history(conn, parse_qs(parsed_url.query))
                return
            if method == "POST" and path == "/rc-copy-cancel":
                self._serve_copy_cancel(conn, parse_qs(parsed_url.query))
                return
            if method == "POST" and path == "/rc-scroll":
                self._serve_scroll(conn, parse_qs(parsed_url.query))
                return
            if path == "/rc-bg" or path.startswith("/rc-bg/"):
                self._serve_backgrounds(
                    conn, method, path[len("/rc-bg/") :] if path.startswith("/rc-bg/") else "", body, parse_qs(parsed_url.query), headers
                )
                return
            if path == "/rc-profiles" and method in ("GET", "POST"):
                self._serve_profiles(conn, method, body)
                return
            if path == "/rc-live" and method == "GET":
                self._serve_live(conn, parse_qs(parsed_url.query), headers)
                return
            if path == "/rc-herdr-input" and method == "GET":
                self._serve_herdr_input(conn, parse_qs(parsed_url.query), headers)
                return
            if path == "/rc-sound" and method == "GET":
                self._serve_sound(conn, parse_qs(parsed_url.query), headers)
                return
            if path == "/rc-herdr-marks" and method == "POST":
                from remote_control.herdr import pane_marks

                try:
                    req = json.loads(body.decode("utf-8") or "{}")
                except (UnicodeDecodeError, ValueError):
                    req = {}
                if not isinstance(req, dict):
                    req = {}
                self._json(conn, pane_marks(req.get("boxes"), req.get("viewer")))
                return
            if path == "/rc-pane-which" and method == "POST":
                from remote_control.herdr import which_pane

                try:
                    req = json.loads(body.decode("utf-8") or "{}")
                except (UnicodeDecodeError, ValueError):
                    req = {}
                if not isinstance(req, dict):
                    req = {}
                self._json(conn, which_pane(req.get("pane"), req.get("lines")))
                return
            if path == "/rc-tab-owner" and method == "POST":
                from remote_control.herdr import set_tab_owner

                try:
                    req = json.loads(body.decode("utf-8") or "{}")
                except (UnicodeDecodeError, ValueError):
                    req = {}
                if not isinstance(req, dict):
                    req = {}
                self._json(conn, set_tab_owner(req.get("tab"), req.get("profile"), req.get("by")))
                return
            if path == "/rc-lock" and method == "POST":
                from remote_control.herdr import set_lock

                try:
                    req = json.loads(body.decode("utf-8") or "{}")
                except (UnicodeDecodeError, ValueError):
                    req = {}
                if not isinstance(req, dict):
                    req = {}
                self._json(conn, set_lock(req.get("kind"), req.get("target"), req.get("locked"), req.get("by")))
                return
            if path == "/rc-log" and method == "GET":
                from remote_control.history import pane_log

                query = parse_qs(parsed_url.query)
                self._json(conn, pane_log((query.get("tab") or [""])[0], (query.get("pane") or [""])[0], socket=self.tmux_socket))
                return
            if path == "/rc-herdr-owner" and method == "POST":
                from remote_control.herdr import set_pane_owner

                try:
                    req = json.loads(body.decode("utf-8") or "{}")
                except (UnicodeDecodeError, ValueError):
                    req = {}
                if not isinstance(req, dict):
                    req = {}
                self._json(conn, set_pane_owner(req.get("pane"), req.get("profile"), req.get("by")))
                return
            if path == "/rc-profile-ping" and method == "POST":
                try:
                    req = json.loads(body.decode("utf-8") or "{}")
                except (UnicodeDecodeError, ValueError):
                    req = {}
                pid = req.get("profile") if isinstance(req, dict) else ""
                self._json(conn, profiles.set_active(str(pid or "")))
                return
            if path.startswith("/rc-fs/"):
                self._serve_fs(conn, method, path[len("/rc-fs/") :], parse_qs(parsed_url.query), body, headers)
                return
            if method == "POST" and path == "/rc-paste-reserve":
                self._serve_paste_reserve(conn, body)
                return
            if method == "PUT" and path == "/rc-paste-file":
                name = (parse_qs(parsed_url.query).get("name") or [""])[0]
                if not name:
                    name = headers.get("x-rc-paste-name", "")
                self._serve_paste_write(conn, body, name)
                return
            if path.startswith("/rc-") and not path.startswith("/rc-assets/"):
                conn.sendall(
                    _http_response(
                        "404 Not Found",
                        b'{"error":"not found"}',
                        "application/json; charset=utf-8",
                        _API_EXTRA,
                    )
                )
                return
            self._proxy(conn, header, body, headers)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _serve_gated(
        self,
        conn: socket.socket,
        method: str,
        path: str,
        body: bytes,
        headers: dict[str, str],
    ) -> None:
        # application/json is not a simple request, so the browser preflights
        # POST /rc-login before it can send the password.
        if method == "OPTIONS" and path == "/rc-login":
            self._serve_options(conn)
            return
        if method == "POST" and path == "/rc-login":
            self._serve_gate_login(conn, body, headers)
            return
        # A published local environment asks for the same password.
        if method in {"GET", "HEAD"} and (path in {"/", "/index.html"} or path.startswith("/p/")):
            self._serve_gate_page(conn, method == "HEAD")
            return
        conn.sendall(
            _http_response(
                "401 Unauthorized",
                b'{"error":"unauthorized"}',
                "application/json; charset=utf-8",
                [("Cache-Control", "no-store")],
            )
        )

    def _serve_gate_page(self, conn: socket.socket, head_only: bool) -> None:
        raw = _http_response(
            "200 OK",
            LOGIN_PAGE,
            "text/html; charset=utf-8",
            [("Cache-Control", "no-store")],
        )
        if head_only:
            raw = raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
        conn.sendall(raw)

    def _serve_gate_login(
        self,
        conn: socket.socket,
        body: bytes,
        headers: dict[str, str],
    ) -> None:
        password = _login_password(body)
        if password is None:
            conn.sendall(
                _http_response(
                    "400 Bad Request",
                    b'{"error":"bad request"}',
                    "application/json; charset=utf-8",
                    [("Cache-Control", "no-store")],
                )
            )
            return
        gate = self.gate
        if gate is None or not gate.check(password):
            conn.sendall(
                _http_response(
                    "401 Unauthorized",
                    '{"error":"contraseña incorrecta"}'.encode(),
                    "application/json; charset=utf-8",
                    [("Cache-Control", "no-store")],
                )
            )
            return
        conn.sendall(
            _http_response(
                "200 OK",
                b'{"ok":true}',
                "application/json; charset=utf-8",
                [
                    ("Cache-Control", "no-store"),
                    ("Set-Cookie", set_cookie(gate.token(), headers.get("host", ""))),
                ],
            )
        )

    def _serve_asset(
        self,
        conn: socket.socket,
        name: str,
        head_only: bool,
        req_headers: dict[str, str] | None = None,
    ) -> None:
        path = _safe_asset(self.assets, name)
        if path is None:
            conn.sendall(_http_response("404 Not Found", b"not found", "text/plain"))
            return
        extra = [("Access-Control-Allow-Origin", "*")]
        if path.name == "manifest.json":
            extra.append(("Cache-Control", "no-store"))
            extra.append(("Vary", "User-Agent, Sec-CH-UA-Mobile"))
        else:
            extra.append(
                ("Cache-Control", ASSET_CACHE if path.suffix == ".woff2" else SCRIPT_CACHE)
            )
        if path.name == "sw.js":
            extra.append(("Service-Worker-Allowed", "/"))
        if path.name == "manifest.json":
            try:
                raw_man = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                raw_man = {}
            if not isinstance(raw_man, dict):
                raw_man = {}
            payload = manifest_for_client(
                raw_man,
                request_is_mobile(req_headers or {}),
                self.assets,
            )
            data = json.dumps(payload).encode("utf-8")
            ctype = "application/json; charset=utf-8"
            if head_only:
                data = b""
            conn.sendall(_http_response("200 OK", data if not head_only else b"", ctype, extra))
            return
        data = b"" if head_only else path.read_bytes()
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if path.suffix == ".woff2":
            ctype = "font/woff2"
        elif path.suffix == ".js":
            ctype = "application/javascript; charset=utf-8"
        if head_only:
            lines = [
                "HTTP/1.1 200 OK",
                f"Content-Type: {ctype}",
                f"Content-Length: {path.stat().st_size}",
                "Connection: close",
            ]
            for key, value in extra:
                lines.append(f"{key}: {value}")
            lines.extend(["", ""])
            conn.sendall("\r\n".join(lines).encode("latin1"))
            return
        conn.sendall(_http_response("200 OK", data, ctype, extra))

    def _serve_options(self, conn: socket.socket) -> None:
        conn.sendall(
            _http_response(
                "204 No Content",
                b"",
                "text/plain",
                _API_EXTRA + [("Access-Control-Max-Age", "86400")],
            )
        )

    def _serve_sessions(self, conn: socket.socket) -> None:
        body = json.dumps(
            {"sessions": list_sessions(socket=self.tmux_socket)},
            ensure_ascii=False,
        ).encode("utf-8")
        conn.sendall(
            _http_response(
                "200 OK",
                body,
                "application/json; charset=utf-8",
                _API_EXTRA,
            )
        )

    def _serve_workspaces(self, conn: socket.socket, method: str, body: bytes) -> None:
        if method == "GET":
            payload = workspaces_payload(socket=self.tmux_socket)
        else:
            try:
                op = json.loads(body.decode("utf-8") or "{}")
            except (UnicodeDecodeError, ValueError):
                op = {}
            payload = change_workspaces(op if isinstance(op, dict) else {}, socket=self.tmux_socket)
        conn.sendall(
            _http_response(
                "200 OK",
                json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                "application/json; charset=utf-8",
                _API_EXTRA,
            )
        )

    def _serve_session_close(self, conn: socket.socket, query: dict[str, list[str]]) -> None:
        tab = (query.get("tab") or [""])[0]
        ok = close_session(tab, socket=self.tmux_socket)
        if ok:
            change_workspaces({"op": "forget", "tab": tab}, socket=self.tmux_socket)
        body = json.dumps({"ok": ok}).encode("utf-8")
        conn.sendall(
            _http_response(
                "200 OK",
                body,
                "application/json; charset=utf-8",
                _API_EXTRA,
            )
        )

    def _serve_hist_size(self, conn: socket.socket, query: dict[str, list[str]]) -> None:
        tab = (query.get("tab") or [""])[0]
        state = scrollback_state(tab, socket=self.tmux_socket)
        size = None if state is None else state["history_size"]
        body = json.dumps({"size": size}).encode("utf-8")
        conn.sendall(
            _http_response(
                "200 OK",
                body,
                "application/json; charset=utf-8",
                _API_EXTRA,
            )
        )

    def _serve_scrollback(self, conn: socket.socket, query: dict[str, list[str]]) -> None:
        tab = (query.get("tab") or [""])[0]
        raw_since = (query.get("since") or [""])[0]
        raw_w = (query.get("w") or [""])[0]
        since: int | None = None
        width: int | None = None
        if raw_since != "":
            try:
                since = int(raw_since)
            except ValueError:
                since = None
        if raw_w != "":
            try:
                width = int(raw_w)
            except ValueError:
                width = None
        payload = scrollback_payload(tab, since, width, socket=self.tmux_socket)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        conn.sendall(
            _http_response(
                "200 OK",
                body,
                "application/json; charset=utf-8",
                _API_EXTRA,
            )
        )

    def _serve_history(self, conn: socket.socket, query: dict[str, list[str]]) -> None:
        tab = (query.get("tab") or [""])[0]
        raw_fp = (query.get("fp") or [""])[0]
        fingerprint: list[str] = []
        if raw_fp:
            try:
                parsed = json.loads(raw_fp)
                if isinstance(parsed, list):
                    fingerprint = [str(item) for item in parsed][:8]
            except json.JSONDecodeError:
                fingerprint = [raw_fp]
        payload = history_payload(tab, fingerprint, socket=self.tmux_socket)
        if payload is None:
            body = b'{"mode":"none","lines":[],"all":[],"count":0}'
            conn.sendall(
                _http_response(
                    "200 OK",
                    body,
                    "application/json; charset=utf-8",
                    _API_EXTRA,
                )
            )
            return
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        conn.sendall(
            _http_response(
                "200 OK",
                body,
                "application/json; charset=utf-8",
                _API_EXTRA,
            )
        )

    def _serve_copy_cancel(self, conn: socket.socket, query: dict[str, list[str]]) -> None:
        tab = (query.get("tab") or [""])[0]
        cancelled = cancel_copy_mode(tab, socket=self.tmux_socket)
        body = json.dumps({"ok": True, "cancelled": cancelled}).encode("utf-8")
        conn.sendall(
            _http_response(
                "200 OK",
                body,
                "application/json; charset=utf-8",
                _API_EXTRA,
            )
        )

    def _serve_scroll(self, conn: socket.socket, query: dict[str, list[str]]) -> None:
        tab = (query.get("tab") or [""])[0]
        raw = (query.get("lines") or ["0"])[0]
        try:
            lines = int(raw)
        except ValueError:
            lines = 0
        payload = scroll_history(tab, lines, socket=self.tmux_socket)
        if payload is None:
            body = b'{"ok":false,"moved":0}'
        else:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        conn.sendall(
            _http_response(
                "200 OK",
                body,
                "application/json; charset=utf-8",
                _API_EXTRA,
            )
        )

    def _paste_error(self, conn: socket.socket, exc: PasteError) -> None:
        reason = str(exc)
        status = "400 Bad Request"
        if reason == "too large":
            status = "413 Payload Too Large"
        elif reason == "not reserved":
            status = "404 Not Found"
        elif reason == "exists":
            status = "409 Conflict"
        conn.sendall(
            _http_response(
                status,
                json.dumps({"error": reason}).encode("utf-8"),
                "application/json; charset=utf-8",
                _API_EXTRA,
            )
        )

    def _paste_ok(self, conn: socket.socket, path: Path) -> None:
        conn.sendall(
            _http_response(
                "200 OK",
                json.dumps({"path": str(path), "name": path.name}).encode("utf-8"),
                "application/json; charset=utf-8",
                _API_EXTRA,
            )
        )

    def _serve_paste_reserve(self, conn: socket.socket, body: bytes) -> None:
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        name = str(payload.get("name") or "")
        try:
            path = reserve_paste_file(name, home=self.paste_home)
        except PasteError as exc:
            self._paste_error(conn, exc)
            return
        except OSError:
            conn.sendall(
                _http_response(
                    "500 Internal Server Error",
                    b'{"error":"write failed"}',
                    "application/json; charset=utf-8",
                    _API_EXTRA,
                )
            )
            return
        self._paste_ok(conn, path)

    def _serve_paste_write(self, conn: socket.socket, body: bytes, name: str) -> None:
        try:
            path = write_paste_file(name, body, home=self.paste_home)
        except PasteError as exc:
            self._paste_error(conn, exc)
            return
        except OSError:
            conn.sendall(
                _http_response(
                    "500 Internal Server Error",
                    b'{"error":"write failed"}',
                    "application/json; charset=utf-8",
                    _API_EXTRA,
                )
            )
            return
        self._paste_ok(conn, path)

    # --- terminal backgrounds ------------------------------------------------

    def _backgrounds_payload(self) -> dict:
        return {
            "images": backgrounds.list_images(),
            "videos": backgrounds.list_videos(),
            "catalog": backgrounds.catalog(),
            "catalogMore": backgrounds.more_available(),
        }

    def _serve_backgrounds(
        self, conn: socket.socket, method: str, name: str, body: bytes, query: dict, headers: dict[str, str]
    ) -> None:
        def arg(key: str) -> str:
            return (query.get(key) or [""])[0]

        if not name and method == "GET":
            self._json(conn, self._backgrounds_payload())
            return
        if name == "more" and method == "POST":
            try:
                req = json.loads(body.decode("utf-8") or "{}")
                group = str(req.get("group") or "") if isinstance(req, dict) else ""
                result = backgrounds.discover_more(group)
            except (UnicodeDecodeError, ValueError):
                self._json(conn, {"ok": False, "error": "bad request"}, "400 Bad Request")
                return
            except backgrounds.BackgroundError as exc:
                self._json(conn, {"ok": False, "error": str(exc)}, "400 Bad Request")
                return
            self._json(conn, {**result, **self._backgrounds_payload()})
            return
        if name == "upload" and method == "PUT":
            try:
                self._json(conn, backgrounds.upload_chunk(arg("token"), int(arg("offset") or 0), int(arg("total") or 0), body))
            except ValueError:
                self._json(conn, {"ok": False, "error": "Trozo no válido"}, "400 Bad Request")
            except backgrounds.BackgroundError as exc:
                self._json(conn, {"ok": False, "error": str(exc)}, "400 Bad Request")
            except OSError:
                self._json(conn, {"ok": False, "error": "No pude guardar el video"}, "500 Internal Server Error")
            return
        if name == "fetch" and method == "POST":
            try:
                req = json.loads(body.decode("utf-8") or "{}")
                self._json(conn, backgrounds.fetch_catalog(str(req.get("id") or "") if isinstance(req, dict) else ""))
            except (UnicodeDecodeError, ValueError):
                self._json(conn, {"ok": False, "error": "bad request"}, "400 Bad Request")
            except backgrounds.BackgroundError as exc:
                self._json(conn, {"ok": False, "error": str(exc)}, "400 Bad Request")
            return
        if name.startswith("thumb/") and method in ("GET", "HEAD"):
            path = backgrounds.catalog_thumb(name[len("thumb/") :])
            if path is None:
                conn.sendall(_http_response("404 Not Found", b"not found", "text/plain"))
                return
            self._send_file(conn, path, path.stat().st_size, "image/jpeg", headers, "", method == "HEAD", cache=IMMUTABLE)
            return
        if name.startswith("v/") and method in ("GET", "HEAD"):
            vid, _, which = name[len("v/") :].partition("/")
            path = backgrounds.video_file(vid, which)
            if path is None:
                conn.sendall(_http_response("404 Not Found", b"not found", "text/plain"))
                return
            mime = backgrounds.VIDEO_MIME[path.suffix[1:]]
            # Range requests: iOS only plays a <video> that can seek.
            self._send_file(conn, path, path.stat().st_size, mime, headers, "", method == "HEAD", cache=IMMUTABLE)
            return
        if not name and method in ("PUT", "POST"):
            try:
                saved = backgrounds.save(body)
            except backgrounds.BackgroundError as exc:
                self._json(conn, {"ok": False, "error": str(exc)}, "400 Bad Request")
                return
            except OSError:
                self._json(conn, {"ok": False, "error": "No pude guardar la imagen"}, "500 Internal Server Error")
                return
            self._json(conn, {"ok": True, "name": saved, "images": backgrounds.list_images()})
            return
        if name and method == "DELETE":
            ok = delete_background(name)
            self._json(conn, {"ok": ok, **self._backgrounds_payload()}, "200 OK" if ok else "404 Not Found")
            return
        if name and method in ("GET", "HEAD"):
            path = backgrounds.path_of(name)
            if path is None:
                conn.sendall(_http_response("404 Not Found", b"not found", "text/plain"))
                return
            data = b"" if method == "HEAD" else path.read_bytes()
            ctype = backgrounds.MIME[path.suffix[1:]]
            # The name is a hash of the bytes: it never changes.
            extra = [("Cache-Control", "private, max-age=31536000, immutable")]
            conn.sendall(_http_response("200 OK", data, ctype, extra))
            return
        self._json(conn, {"ok": False, "error": "bad request"}, "400 Bad Request")

    # --- file explorer -------------------------------------------------------

    def _serve_sound(self, conn: socket.socket, query: dict, headers: dict[str, str]) -> None:
        """This page's share of the terminals' sounds (sound.py), over a WebSocket.

        A WebSocket and not server-sent events: Cloudflare's quick tunnel
        holds any long HTTP response until it ends.
        """
        from remote_control import sound

        key = headers.get("sec-websocket-key", "")
        if headers.get("upgrade", "").lower() != "websocket" or not key:
            self._json(conn, {"ok": False, "error": "websocket"}, "400 Bad Request")
            return
        dev = (query.get("dev") or [""])[0]
        prof = (query.get("prof") or [""])[0]
        prof = prof[1:] if prof.startswith("p") else prof
        sound._watcher.tmux_socket = self.tmux_socket
        item = sound.listen(dev, prof)
        if item is None:
            self._json(conn, {"ok": False, "error": "sin sonido"}, "404 Not Found")
            return
        gone = threading.Event()

        def drain() -> None:
            # The page only reports how its audio is doing; notice when it goes.
            try:
                while not gone.is_set():
                    head = _recv_exact(conn, 2)
                    if head is None or head[0] & 0x0F == 0x8:
                        break
                    size = head[1] & 0x7F
                    if size == 126:
                        size = int.from_bytes(_recv_exact(conn, 2) or b"\0\0", "big")
                    elif size == 127:
                        size = int.from_bytes(_recv_exact(conn, 8) or bytes(8), "big")
                    mask = _recv_exact(conn, 4) if head[1] & 0x80 else b"\0\0\0\0"
                    data = _recv_exact(conn, size) if size else b""
                    if mask is None or data is None:
                        break
                    if head[0] & 0x0F == 0x1 and size <= 4096:
                        text = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
                        try:
                            report = json.loads(text.decode("utf-8"))
                        except (UnicodeDecodeError, ValueError):
                            report = None
                        if isinstance(report, dict):
                            item.status = report
            except OSError:
                pass
            gone.set()

        try:
            conn.sendall(
                "\r\n".join(
                    [
                        "HTTP/1.1 101 Switching Protocols",
                        "Upgrade: websocket",
                        "Connection: Upgrade",
                        "Sec-WebSocket-Accept: " + _ws_accept(key),
                        "",
                        "",
                    ]
                ).encode("latin1")
            )
            conn.settimeout(None)
            threading.Thread(target=drain, daemon=True).start()
            while not gone.is_set() and not self._stop.is_set():
                try:
                    event = item.events.get(timeout=15)
                except queue.Empty:
                    # Keeps the tunnel from closing an idle socket.
                    conn.sendall(_ws_frame(b"", 0x9))
                    continue
                conn.sendall(_ws_frame(json.dumps(event, separators=(",", ":")).encode(), 0x1))
        except OSError:
            pass
        finally:
            gone.set()
            sound.unlisten(item)

    def _serve_herdr_input(self, conn: socket.socket, query: dict, headers: dict[str, str]) -> None:
        """What a page types in a herdr tab, each message for the pane it meant
        ({"pane", "text"}), over a WebSocket: herdr's own focus is shared by
        everyone in the tab (herdr.send_input)."""
        from remote_control import herdr

        key = headers.get("sec-websocket-key", "")
        if headers.get("upgrade", "").lower() != "websocket" or not key:
            self._json(conn, {"ok": False, "error": "websocket"}, "400 Bad Request")
            return
        prof = (query.get("prof") or [""])[0]
        me = prof[1:] if herdr.PROF_ARG_RE.match(prof) else None
        try:
            _ws_upgrade(conn, key)
            conn.settimeout(None)
            while not self._stop.is_set():
                got = _ws_read(conn, HERDR_INPUT_MAX)
                if got is None or got[0] == 0x8:
                    break
                opcode, payload = got
                if opcode == 0x9:
                    conn.sendall(_ws_frame(payload, 0xA))
                    continue
                if opcode != 0x1:
                    continue
                try:
                    msg = json.loads(payload.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    continue
                if not isinstance(msg, dict):
                    continue
                ident = msg.get("id") if isinstance(msg.get("id"), int) else None
                # The page's heartbeat: a socket that stops answering is
                # replaced there, instead of swallowing every key (extra_keys.js).
                if "ping" in msg:
                    conn.sendall(_ws_frame(json.dumps({"pong": True, "id": ident}).encode(), 0x1))
                    continue
                pane = str(msg.get("pane") or "")
                text = msg.get("text")
                if not isinstance(text, str):
                    continue
                # Its owner locked it: nobody else's keys go in.
                holder = herdr.lock_owner(pane) if herdr.PANE_RE.match(pane) else None
                if holder is not None and holder != me:
                    reply = {"pane": pane, "blocked": herdr._label(holder)}
                else:
                    reply = {"pane": pane, "ok": herdr.send_input(pane, text)}
                if ident is not None:
                    reply["id"] = ident
                if msg.get("ack") or not reply.get("ok"):
                    conn.sendall(_ws_frame(json.dumps(reply).encode(), 0x1))
        except OSError:
            pass

    def _serve_live(self, conn: socket.socket, query: dict, headers: dict[str, str]) -> None:
        """"Ver historial" live: a herdr pane's or a tab's screen as it changes,
        and what the page types into it. First a {"cols", "rows"} text frame
        (again whenever the size changes), then binary frames of terminal
        output; the page sends {"text"} frames."""
        from remote_control import herdr
        from remote_control.history import TAB_RE, _tmux

        key = headers.get("sec-websocket-key", "")
        if headers.get("upgrade", "").lower() != "websocket" or not key:
            self._json(conn, {"ok": False, "error": "websocket"}, "400 Bad Request")
            return
        pane = (query.get("pane") or [""])[0]
        tab = (query.get("tab") or [""])[0]
        prof = (query.get("prof") or [""])[0]
        me = prof[1:] if herdr.PROF_ARG_RE.match(prof) else None
        if pane and herdr.PANE_RE.match(pane):
            target = pane
        elif tab and TAB_RE.match(tab):
            target = "rc:" + tab
        else:
            self._json(conn, {"ok": False, "error": "target"}, "400 Bad Request")
            return
        gone = threading.Event()
        send_lock = threading.Lock()

        def send(payload: bytes, opcode: int) -> None:
            with send_lock:
                conn.sendall(_ws_frame(payload, opcode))

        def type_in() -> None:
            try:
                while not gone.is_set():
                    got = _ws_read(conn, HERDR_INPUT_MAX)
                    if got is None or got[0] == 0x8:
                        break
                    opcode, payload = got
                    if opcode != 0x1:
                        continue
                    try:
                        msg = json.loads(payload.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        continue
                    text = msg.get("text") if isinstance(msg, dict) else None
                    if not isinstance(text, str) or not text:
                        continue
                    holder = herdr.lock_owner(target)
                    if holder is not None and holder != me:
                        send(json.dumps({"blocked": herdr._label(holder)}).encode(), 0x1)
                    elif pane:
                        herdr.send_input(pane, text)
                    else:
                        _tmux(self.tmux_socket, "send-keys", "-t", f"={tab}:", "-l", text)
            except OSError:
                pass
            gone.set()

        proc = None
        try:
            _ws_upgrade(conn, key)
            conn.settimeout(None)
            threading.Thread(target=type_in, daemon=True).start()
            size = None
            last = b""
            checked = 0.0
            frames: queue.Queue = queue.Queue()
            while not gone.is_set() and not self._stop.is_set():
                now = time.monotonic()
                if now - checked >= LIVE_SIZE_EVERY_S:
                    checked = now
                    if pane:
                        fresh = herdr.pane_size(pane)
                    else:
                        out = _tmux(self.tmux_socket, "display-message", "-p", "-t", f"={tab}:", "#{pane_width} #{pane_height}", text=True)
                        parts = out.stdout.split() if out.returncode == 0 else []
                        fresh = (int(parts[0]), int(parts[1])) if len(parts) == 2 and all(x.isdigit() for x in parts) else None
                    if fresh is None:
                        break
                    if fresh != size:
                        size = fresh
                        last = b""
                        send(json.dumps({"cols": size[0], "rows": size[1]}).encode(), 0x1)
                        if pane:
                            if proc is not None:
                                proc.terminate()
                            # herdr renders the pane at its own size; frames are ANSI.
                            proc = subprocess.Popen(
                                [herdr._herdr_bin(), "terminal", "session", "observe", pane, "--cols", str(size[0]), "--rows", str(size[1])],
                                stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL,
                                text=True,
                            )

                            def pump(src=proc) -> None:
                                for line in iter(src.stdout.readline, ""):
                                    frames.put((src, line))
                                frames.put((src, None))

                            threading.Thread(target=pump, daemon=True).start()
                if pane:
                    try:
                        src, line = frames.get(timeout=0.25)
                    except queue.Empty:
                        continue
                    if src is not proc:
                        continue
                    if line is None:
                        break
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    data = event.get("bytes") if isinstance(event, dict) else None
                    if isinstance(data, str) and data:
                        send(base64.b64decode(data), 0x2)
                    continue
                # A tab: its screen when it changes, redrawn whole.
                out = _tmux(self.tmux_socket, "capture-pane", "-p", "-e", "-t", f"={tab}:")
                cur = _tmux(self.tmux_socket, "display-message", "-p", "-t", f"={tab}:", "#{cursor_x} #{cursor_y}", text=True).stdout.split()
                if out.returncode == 0:
                    screen = out.stdout.rstrip(b"\n").replace(b"\n", b"\r\n")
                    if len(cur) == 2 and all(x.isdigit() for x in cur):
                        screen += f"\x1b[{int(cur[1]) + 1};{int(cur[0]) + 1}H".encode()
                    if screen != last:
                        last = screen
                        send(b"\x1b[H\x1b[2J" + screen, 0x2)
                gone.wait(LIVE_TAB_EVERY_S)
        except OSError:
            pass
        finally:
            gone.set()
            if proc is not None:
                proc.terminate()

    def _json(self, conn: socket.socket, payload: dict, status: str = "200 OK") -> None:
        conn.sendall(
            _http_response(
                status,
                # File names that are not valid UTF-8 come back with "?" instead
                # of breaking the whole listing.
                json.dumps(payload, ensure_ascii=False).encode("utf-8", "replace"),
                "application/json; charset=utf-8",
                _API_EXTRA,
            )
        )

    def _serve_profiles(self, conn: socket.socket, method: str, body: bytes) -> None:
        if method == "GET":
            self._json(conn, profiles.public())
            return
        try:
            req = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, ValueError):
            req = {}
        req = req if isinstance(req, dict) else {}
        kind = req.get("op")
        if kind == "create":
            result = profiles.create(str(req.get("label") or ""))
        elif kind == "delete":
            result = profiles.delete(str(req.get("id") or ""))
        elif kind == "rename":
            result = profiles.rename(str(req.get("id") or ""), str(req.get("label") or ""))
        else:
            result = {"ok": False, "error": "Operación desconocida"}
        if result.get("ok"):
            # Every CLI's context lists the users (agent_context.py).
            try:
                agent_context.sync()
            except Exception:
                pass
        self._json(conn, {**profiles.public(), **result})

    def _serve_fs(
        self,
        conn: socket.socket,
        method: str,
        route: str,
        query: dict[str, list[str]],
        body: bytes,
        headers: dict[str, str],
    ) -> None:
        def arg(name: str) -> str:
            return (query.get(name) or [""])[0]

        try:
            if method == "GET" and route == "list":
                where = arg("path")
                if where == "recent://":
                    self._json(conn, fs.recent())
                elif where == "trash://":
                    self._json(conn, fs.trash_list())
                else:
                    self._json(conn, fs.list_dir(where))
            elif method == "GET" and route == "places":
                self._json(conn, fs.places())
            elif method == "GET" and route == "search":
                self._json(conn, fs.search(arg("path"), arg("q"), arg("hidden") == "1"))
            elif method == "GET" and route == "text":
                self._json(conn, fs.text_preview(arg("path")))
                fs.note_recent(fs.resolve(arg("path")))
            elif method == "GET" and route == "thumb":
                found = fs.thumb(arg("path"))
                if found is None:
                    self._json(conn, {"error": "sin miniatura"}, "404 Not Found")
                    return
                data = found.read_bytes()
                conn.sendall(
                    _http_response("200 OK", data, "image/png", [("Cache-Control", "private, max-age=3600")])
                )
            elif method in ("GET", "HEAD") and route == "file":
                path, size, mime = fs.file_for_read(arg("path"))
                # Once per opening: a video asks again for every stretch it plays.
                if method == "GET" and headers.get("range", "bytes=0-").startswith("bytes=0-"):
                    fs.note_recent(path)
                name = path.name
                self._send_file(conn, path, size, mime, headers, name if arg("dl") == "1" else "", method == "HEAD")
            elif method == "POST" and route == "op":
                op = json.loads(body.decode("utf-8") or "{}")
                if not isinstance(op, dict):
                    raise fs.FsError("Operación no válida")
                if op.get("op") == "openTab":
                    self._json(conn, self._fs_open_tab(op))
                else:
                    self._json(conn, fs.apply_op(op))
            elif method == "PUT" and route == "upload":
                self._json(
                    conn,
                    fs.upload_chunk(
                        arg("dir"),
                        arg("name"),
                        int(arg("offset") or 0),
                        int(arg("total") or 0),
                        body,
                        arg("id"),
                        arg("sub"),
                    ),
                )
            elif method == "DELETE" and route == "upload":
                self._json(conn, fs.upload_cancel(arg("dir"), arg("id"), arg("sub")))
            elif method == "POST" and route == "zip":
                req = json.loads(body.decode("utf-8") or "{}")
                req = req if isinstance(req, dict) else {}
                paths = req.get("paths") if isinstance(req.get("paths"), list) else []
                self._json(conn, fs.start_zip(paths, str(req.get("label") or "")))
            elif method == "POST" and route in ("extract", "extract-cancel"):
                req = json.loads(body.decode("utf-8") or "{}")
                req = req if isinstance(req, dict) else {}
                if route == "extract":
                    self._json(conn, unpack.start(str(req.get("path") or ""), str(req.get("password") or "")))
                else:
                    self._json(conn, unpack.cancel(str(req.get("token") or "")))
            elif method == "GET" and route == "extract-status":
                status = unpack.status(arg("token"))
                self._json(conn, status)
                if status.get("state") == "done" and status.get("path"):
                    fs.note_recent(status["path"])
            elif method == "GET" and route == "zip-status":
                self._json(conn, fs.zip_status(arg("token")))
            elif method == "GET" and route == "zip":
                taken = fs.take_zip(arg("token"))
                if taken is None:
                    self._json(conn, {"error": "La descarga ya no está disponible"}, "404 Not Found")
                    return
                zpath, zname = taken
                try:
                    self._send_file(conn, zpath, zpath.stat().st_size, "application/zip", {}, zname, False)
                finally:
                    zpath.unlink(missing_ok=True)
            else:
                self._json(conn, {"error": "not found"}, "404 Not Found")
        except fs.FsError as exc:
            self._json(conn, {"ok": False, "error": str(exc)}, exc.status)
        except (ValueError, UnicodeDecodeError):
            self._json(conn, {"ok": False, "error": "Petición no válida"}, "400 Bad Request")
        except PermissionError:
            self._json(conn, {"ok": False, "error": "Sin permiso"}, "403 Forbidden")
        except OSError as exc:
            if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
                return
            self._json(conn, {"ok": False, "error": str(exc.strerror or exc)}, "500 Internal Server Error")

    def _send_file(
        self,
        conn: socket.socket,
        path: Path,
        size: int,
        mime: str,
        headers: dict[str, str],
        attachment: str,
        head_only: bool,
        cache: str = "no-store",
    ) -> None:
        start, end = 0, size - 1
        status = "200 OK"
        extra = [("Cache-Control", cache), ("Accept-Ranges", "bytes")]
        rng = (headers.get("range") or "").strip()
        if rng.startswith("bytes=") and size > 0 and not attachment:
            first = rng[len("bytes=") :].split(",", 1)[0]
            lo, _, hi = first.partition("-")
            try:
                if lo:
                    start = int(lo)
                    end = min(int(hi), size - 1) if hi else size - 1
                else:
                    start = max(0, size - int(hi))
                if start > end or start >= size:
                    raise ValueError
                status = "206 Partial Content"
                extra.append(("Content-Range", f"bytes {start}-{end}/{size}"))
            except ValueError:
                conn.sendall(
                    _http_response("416 Range Not Satisfiable", b"", "text/plain", [("Content-Range", f"bytes */{size}")])
                )
                return
        if attachment:
            extra.append(("Content-Disposition", fs.content_disposition(attachment)))
        if mime.startswith("text/") or mime in ("application/json", "application/javascript"):
            mime += "; charset=utf-8"
        # Never let a previewed file run as a page on this origin.
        extra.append(("X-Content-Type-Options", "nosniff"))
        if mime.startswith(("text/html", "image/svg", "application/xhtml")):
            extra.append(("Content-Security-Policy", "sandbox"))
        length = max(0, end - start + 1) if size else 0
        lines = [f"HTTP/1.1 {status}", f"Content-Type: {mime}", f"Content-Length: {length}", "Connection: close"]
        lines += [f"{k}: {v}" for k, v in extra]
        conn.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin1", "replace"))
        if head_only or not length:
            return
        conn.settimeout(None)
        with open(path, "rb") as fh:
            conn.sendfile(fh, offset=start, count=length)

    def _fs_open_tab(self, op: dict) -> dict:
        import secrets

        from remote_control.workspaces import start_tab

        folder = fs.resolve(op.get("path"))
        if not folder.is_dir():
            folder = folder.parent
        if not folder.is_dir():
            raise fs.FsError("No existe esa carpeta")
        tab = "rc" + secrets.token_hex(12)
        if not start_tab(tab, folder, socket=self.tmux_socket):
            raise fs.FsError("No pude abrir la terminal")
        return {"ok": True, "tab": tab}

    def _proxy(
        self,
        conn: socket.socket,
        header: bytes,
        body: bytes,
        req_headers: dict[str, str] | None = None,
    ) -> None:
        first = header.split(b"\r\n", 1)[0].decode("latin1", "replace")
        parts = first.split(" ")
        method = parts[0] if parts else ""
        raw_target = parts[1] if len(parts) > 1 else "/"
        parsed_req = urlparse(raw_target)
        path = unquote(parsed_req.path)
        headers = req_headers or _header_map(header)
        upgrade = "upgrade" in (headers.get("connection") or "").lower()
        if (
            not upgrade
            and method in {"GET", "HEAD"}
            and path in {"/", "/index.html"}
        ):
            self._proxy_html(conn, header, body, headers)
            return
        if not upgrade:
            header = _rewrite_connection_close(header)
        upstream = socket.create_connection(
            (self.upstream_host, self.upstream_port), timeout=10
        )
        try:
            upstream.sendall(header + b"\r\n\r\n" + body)
            _splice(conn, upstream)
        finally:
            try:
                upstream.close()
            except OSError:
                pass

    def _own_ports(self) -> set[int]:
        return {self.listen_port, self.upstream_port}

    def _serve_planner_local(self, conn: socket.socket, method: str, headers: dict[str, str], body: bytes) -> None:
        """Allow only this machine's published Planner to use a signed-in RC session."""
        origin = headers.get("origin", "")
        port = _planner_port(origin)
        if not port or method not in ("OPTIONS", "GET", "POST"):
            conn.sendall(_http_response("403 Forbidden", b"", "text/plain"))
            return
        cors = [
            ("Cache-Control", "no-store"), ("Vary", "Origin"),
            ("Access-Control-Allow-Origin", origin), ("Access-Control-Allow-Credentials", "true"),
            ("Access-Control-Allow-Methods", "GET, POST"), ("Access-Control-Allow-Headers", "Content-Type, X-Planner-Addon"),
        ]
        def reply(data: dict, status: str = "200 OK") -> None:
            if "items" in data:
                fields = ("name", "port", "dev", "addr", "share", "web", "down")
                data = {"items": [{k: e.get(k) for k in fields} for e in data["items"]], "error": data.get("error", "")}
            conn.sendall(_http_response(status, json.dumps(data).encode(), "application/json", cors))

        if method == "OPTIONS":
            conn.sendall(_http_response("204 No Content", b"", "text/plain", cors))
            return
        if not self.gate or not self.gate.cookie_ok(headers.get("cookie", "")):
            reply({"error": "Inicia sesión en Remote Control."}, "401 Unauthorized")
            return
        if headers.get("x-planner-addon") != "rc":
            reply({"error": "Solicitud no válida."}, "403 Forbidden")
            return
        if method == "POST":
            try:
                req = json.loads(body)
            except (ValueError, UnicodeError):
                req = None
            if not isinstance(req, dict) or type(req.get("port")) is not int or req.get("op") not in ("share", "stop", "tunnel"):
                reply({"error": "Acción no válida."}, "400 Bad Request")
                return
            target = req["port"]
            entry = next((e for e in devlocal.payload(self._own_ports(), fresh=True)["items"] if e["port"] == target), None)
            if (
                not entry or target in self._own_ports()
                or (req["op"] == "stop" and (target == port or not entry["web"]))
                or (not entry["web"] and (req.get("on") or not entry["share"]))
            ):
                reply({"error": "Entorno no disponible."}, "409 Conflict")
                return
            if req["op"] != "stop" and type(req.get("on")) is not bool:
                reply({"error": "Acción no válida."}, "400 Bad Request")
                return
            body = json.dumps({**req, "addr": entry["addr"], "label": entry["name"]}).encode()
        self._serve_local(conn, method, body, {"fresh": ["1"]}, reply)

    def _serve_local(self, conn: socket.socket, method: str, body: bytes, query: dict[str, list[str]], reply=None) -> None:
        if reply is None:
            def reply(data, status="200 OK"):
                self._json(conn, data, status)
        if method == "POST":
            try:
                req = json.loads(body.decode("utf-8") or "{}")
            except (UnicodeDecodeError, ValueError):
                req = {}
            req = req if isinstance(req, dict) else {}
            try:
                port = int(req.get("port") or 0)
            except (TypeError, ValueError):
                port = 0
            if not 0 < port < 65536:
                reply({"ok": False, "error": "Puerto no válido"}, "400 Bad Request")
                return
            if req.get("op") == "stop":
                error = devlocal.stop(port, self._own_ports())
                reply({**devlocal.payload(self._own_ports(), fresh=True), "ok": not error, "error": error})
                return
            if req.get("op") == "tunnel":
                error = devlocal.share_tunnel(
                    port, bool(req.get("on")), str(req.get("label") or "")[:60], str(req.get("addr") or "127.0.0.1"), proxy_port=self.listen_port
                )
                reply({**devlocal.payload(self._own_ports()), "ok": not error, "error": error})
                return
            devlocal.share(
                port, bool(req.get("on")), str(req.get("label") or "")[:60], str(req.get("addr") or "127.0.0.1"), proxy_port=self.listen_port
            )
        reply(devlocal.payload(self._own_ports(), fresh=(query.get("fresh") or [""])[0] == "1"))

    def _serve_dev_host(
        self,
        conn: socket.socket,
        method: str,
        header: bytes,
        body: bytes,
        headers: dict[str, str],
        raw_target: str,
        hosted: tuple[str, dict],
    ) -> None:
        """A local environment on its own name: public, everything there is
        that server's (see devlocal)."""
        slug, share = hosted
        self._serve_dev(conn, method, header, body, headers, (slug, share, raw_target, False), hosted=True)

    def _serve_dev(
        self,
        conn: socket.socket,
        method: str,
        header: bytes,
        body: bytes,
        headers: dict[str, str],
        dev: tuple[str, dict, str, bool],
        hosted: bool = False,
    ) -> None:
        """A published local environment (devlocal.py): its server, as if the
        browser were on this machine."""
        slug, share, target, entering = dev
        raw_path = header.split(b"\r\n", 1)[0].split(b" ")[1].split(b"?", 1)[0].decode("latin1")
        if entering and raw_path == f"/p/{slug}":
            # Relative links need the trailing slash.
            conn.sendall(_http_response("302 Found", b"", "text/plain", [("Location", f"/p/{slug}/"), ("Cache-Control", "no-store")]))
            return
        upgrade = "upgrade" in (headers.get("connection") or "").lower()
        wants_html = not upgrade and method == "GET" and "text/html" in (headers.get("accept") or "")
        try:
            upstream = socket.create_connection((devlocal._connect_host(share["addr"]), share["port"]), timeout=10)
        except OSError:
            page = (
                "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
                "<title>Sin respuesta</title><body style='font:16px system-ui;background:#111;color:#ddd;display:grid;place-items:center;height:90vh'>"
                f"<div><h2>{slug} no responde</h2><p>Nada escucha en el puerto {share['port']} de la máquina. ¿Se detuvo el servidor?</p></div>"
            ).encode()
            conn.sendall(_http_response("502 Bad Gateway", page, "text/html; charset=utf-8", [("Cache-Control", "no-store")]))
            return
        try:
            upstream.sendall(devlocal.request_head(method, target, header, share, upgrade, wants_html) + body)
            if not wants_html:
                conn.settimeout(None)
                upstream.settimeout(None)
                _splice(conn, upstream)
                return
            upstream.settimeout(30)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = upstream.recv(65536)
                if not chunk:
                    return
                data += chunk
                if len(data) > MAX_HEADER:
                    return
            head, _, rest = data.partition(b"\r\n\r\n")
            lines = head.split(b"\r\n")
            resp = _header_map(head)
            if "chunked" in (resp.get("transfer-encoding") or "").lower():
                resp_body = _read_chunked(upstream, rest) or b""
            elif "content-length" in resp:
                need = int(resp["content-length"])
                resp_body = rest
                while len(resp_body) < need:
                    chunk = upstream.recv(min(65536, need - len(resp_body)))
                    if not chunk:
                        break
                    resp_body += chunk
            else:
                resp_body = rest
                while chunk := upstream.recv(65536):
                    resp_body += chunk
            encoded = (resp.get("content-encoding") or "identity").lower() != "identity"
            if "html" in (resp.get("content-type") or "").lower() and not encoded:
                resp_body = devlocal.rewrite_html(resp_body, slug, hosted)
            out = [lines[0]]
            for line in lines[1:]:
                key = line.split(b":", 1)[0].strip().lower()
                if key in (b"content-length", b"transfer-encoding", b"connection", b"keep-alive"):
                    continue
                if key == b"location":
                    value = line.split(b":", 1)[1].strip().decode("latin1")
                    line = b"Location: " + devlocal.fix_location(value, slug, hosted).encode("latin1")
                out.append(line)
            if entering:
                out.append(f"Set-Cookie: {devlocal.COOKIE}={slug}; Path=/; SameSite=Lax; HttpOnly".encode())
            out += [f"Content-Length: {len(resp_body)}".encode(), b"Connection: close"]
            conn.sendall(b"\r\n".join(out) + b"\r\n\r\n" + resp_body)
        finally:
            try:
                upstream.close()
            except OSError:
                pass

    def _mobile_font_url(self) -> str:
        return pick_mobile_font_url(load_manifest(self.assets), self.assets)

    def _proxy_html(
        self,
        conn: socket.socket,
        header: bytes,
        body: bytes,
        req_headers: dict[str, str],
    ) -> None:
        header = _rewrite_connection_close(header)
        upstream = socket.create_connection(
            (self.upstream_host, self.upstream_port), timeout=10
        )
        try:
            upstream.sendall(header + b"\r\n\r\n" + body)
            raw = _read_http_response(upstream)
            if raw is None:
                return
            status, resp_headers, resp_body = raw
            ctype = resp_headers.get("content-type") or ""
            is_html = "html" in ctype.lower() or not ctype
            if is_html:
                text = resp_body.decode("utf-8", "replace")
                if request_is_mobile(req_headers):
                    text = rewrite_index_for_mobile(text, self._mobile_font_url())
                resp_body = text.encode("utf-8")
            skip = {
                "content-length",
                "transfer-encoding",
                "connection",
                "content-encoding",
                "content-type",
                "cache-control",
            }
            extra = [
                (key.title() if key != "vary" else "Vary", value)
                for key, value in resp_headers.items()
                if key not in skip
            ]
            extra.append(("Cache-Control", "no-store"))
            if request_is_mobile(req_headers):
                extra.append(("Vary", "User-Agent, Sec-CH-UA-Mobile"))
            out_type = "text/html; charset=utf-8" if is_html else ctype
            conn.sendall(
                _http_response(
                    status,
                    resp_body,
                    out_type,
                    extra,
                )
            )
        finally:
            try:
                upstream.close()
            except OSError:
                pass


def _planner_port(origin: str) -> int:
    """Check the exact HTTPS publication and the process currently serving it."""
    base = devlocal.subdomain_base().lower()
    if not base or not origin.endswith("." + base) or not origin.startswith("https://"):
        return 0
    host = origin[len("https://"):]
    if any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789-.:" for ch in host):
        return 0
    share = devlocal.share_for_host(_host_name(host))
    if not share:
        return 0
    _, item = share
    if item["kind"] != "sub" or item["url"].rstrip("/") != origin:
        return 0
    for listener in devlocal.listening():
        if listener["port"] != item["port"] or listener["addr"] != item["addr"]:
            continue
        pid = listener["pid"]
        try:
            args = Path(f"/proc/{pid}/cmdline").read_bytes().decode().split("\0")
            if len(args) < 2 or Path(args[0]).name not in ("node", "nodejs"):
                continue
            script = (Path(f"/proc/{pid}/cwd") / args[1]).resolve(strict=True)
            if script.name == "server.js" and (script.parent / "addons/rc-local.js").is_file():
                return item["port"]
        except (OSError, UnicodeError):
            continue
    return 0


def _host_name(host: str) -> str:
    host = host.strip().lower()
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def _login_password(body: bytes) -> str | None:
    try:
        payload = json.loads(body.decode("utf-8") or "null")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    password = payload.get("password")
    if not isinstance(password, str):
        return None
    return password


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Remote Control ttyd sidecar")
    parser.add_argument("--listen", default="127.0.0.1:7681")
    parser.add_argument("--upstream", default="127.0.0.1:7682")
    parser.add_argument("--assets", required=True)
    parser.add_argument("--tmux-socket", default="cf-remote")
    parser.add_argument("--gate", default=None, help="runtime gate.json from tunnel start")
    parser.add_argument("--public", default=None, help="HOST:PORT for HTTPS on your own domain (tls_front.py)")
    parser.add_argument("--tls-cert", default=None)
    parser.add_argument("--tls-key", default=None)
    args = parser.parse_args(argv)

    def split_addr(value: str) -> tuple[str, int]:
        host, port = value.rsplit(":", 1)
        return host, int(port)

    listen_host, listen_port = split_addr(args.listen)
    up_host, up_port = split_addr(args.upstream)
    gate_path = Path(args.gate) if args.gate else None
    if gate_path is not None and not gate_path.is_file():
        print(f"error: no está el archivo de contraseña: {gate_path}", file=sys.stderr)
        return 1
    # A restarted proxy brings the agents' context and `rc` up to date.
    try:
        agent_context.sync()
        write_rc_command()
    except Exception:
        pass
    sidecar = Sidecar(
        listen_host,
        listen_port,
        up_host,
        up_port,
        Path(args.assets),
        tmux_socket=args.tmux_socket,
        gate_path=gate_path,
    )
    if args.public:
        from remote_control.tls_front import TlsFront, keep_domain

        pub_host, pub_port = split_addr(args.public)
        front = TlsFront((pub_host, pub_port), (listen_host, listen_port), Path(args.tls_cert), Path(args.tls_key))
        front.start()
        threading.Thread(target=keep_domain, args=(front,), daemon=True).start()
    allow_reload()
    try:
        sidecar.serve_forever()
    except KeyboardInterrupt:
        sidecar.stop()
    return 0


def reload_marker(pid: int, home: Path | None = None) -> Path:
    return (home or Path.home()) / ".cache" / "cf-quick-tunnel" / "pids" / "reloadable" / str(pid)


def allow_reload() -> None:
    """SIGHUP: run again as the same process (same arguments, password file
    included; same environment and service), with the code installed now.
    tmux keeps the terminals: browsers only reconnect. The marker tells
    `remote-control reload` this proxy knows the signal (an older one would
    just die of it)."""
    import os
    import signal

    def again(_sig, _frame) -> None:
        os.execv(sys.executable, sys.orig_argv)

    signal.signal(signal.SIGHUP, again)
    try:
        marker = reload_marker(os.getpid())
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except OSError:
        pass


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
