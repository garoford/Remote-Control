"""tmux pane history + fingerprint reconcile for the tty cache."""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path

TAB_RE = re.compile(r"^rc[a-z0-9]{10,32}$")
MAX_RETURN_LINES = 20000
TMUX_SOCKET = "cf-remote"
CLOSED_KEEP_S = 7 * 24 * 3600
BUSY_S = 8


def closed_dir() -> Path:
    """Closed tab ids. tab_session.sh will not bring one of these back."""
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "cf-quick-tunnel" / "closed"


def closed_tabs() -> list[str]:
    folder = closed_dir()
    if not folder.is_dir():
        return []
    cutoff = time.time() - CLOSED_KEEP_S
    out = []
    for item in folder.iterdir():
        try:
            if item.stat().st_mtime < cutoff:
                item.unlink()
            elif TAB_RE.match(item.name):
                out.append(item.name)
        except OSError:
            continue
    return out


def _mark_closed(tab: str) -> None:
    try:
        folder = closed_dir()
        folder.mkdir(parents=True, exist_ok=True)
        (folder / tab).touch()
    except OSError:
        pass


def normalize_line(line: str) -> str:
    return line.rstrip("\n\r").rstrip()


def find_suffix(lines: list[str], fingerprint: list[str]) -> tuple[str, list[str]]:
    """Return ('suffix', new_lines) or ('full', last N lines)."""
    if not fingerprint:
        return "full", lines[-MAX_RETURN_LINES:]
    fp = [normalize_line(item) for item in fingerprint if normalize_line(item)]
    if not fp:
        return "full", lines[-MAX_RETURN_LINES:]
    norm = [normalize_line(item) for item in lines]
    length = len(fp)
    for index in range(len(norm) - length, -1, -1):
        if norm[index : index + length] == fp:
            return "suffix", lines[index + length :]
    return "full", lines[-MAX_RETURN_LINES:]


def close_session(tab: str, socket: str = TMUX_SOCKET) -> bool:
    """Kill one tunnel session. Refuses anything that is not a tab id."""
    if not TAB_RE.match(tab):
        return False
    # Before the kill: another device's socket reconnects right away and
    # would otherwise start the tab again.
    _mark_closed(tab)
    result = subprocess.run(
        ["tmux", "-L", socket, "kill-session", "-t", f"={tab}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    # Per-device herdr views of this tab (tab_session.sh) go with it.
    names = _tmux(socket, "list-sessions", "-F", "#{session_name}", text=True)
    for name in (names.stdout or "").splitlines() if names.returncode == 0 else []:
        if name.startswith("hv-") and name.endswith(f"-{tab}"):
            _tmux(socket, "kill-session", "-t", f"={name}")
    return result.returncode == 0


def has_session(tab: str, socket: str = TMUX_SOCKET) -> bool:
    if not TAB_RE.match(tab):
        return False
    result = subprocess.run(
        ["tmux", "-L", socket, "has-session", "-t", tab],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return result.returncode == 0


def capture_pane(tab: str, socket: str = TMUX_SOCKET) -> list[str] | None:
    if not TAB_RE.match(tab):
        return None
    result = subprocess.run(
        ["tmux", "-L", socket, "capture-pane", "-p", "-J", "-S", "-", "-t", tab],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    text = result.stdout
    if text.endswith("\n"):
        text = text[:-1]
    return text.split("\n") if text else []


def _pane_in_mode(tab: str, socket: str) -> bool:
    result = subprocess.run(
        ["tmux", "-L", socket, "display-message", "-p", "-t", tab, "#{pane_in_mode}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0 and result.stdout.strip() == "1"


def _tmux(socket: str, *args: str, text: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["tmux", "-L", socket, *args],
        capture_output=True,
        text=text,
        check=False,
    )


def _send_copy(tab: str, socket: str, *keys: str) -> bool:
    for target in (tab, f"{tab}:1.1"):
        result = _tmux(socket, "send-keys", "-t", target, *keys)
        if result.returncode == 0:
            return True
    return False


def pane_scroll_state(tab: str, socket: str = TMUX_SOCKET) -> dict | None:
    if not TAB_RE.match(tab) or not has_session(tab, socket):
        return None
    result = _tmux(
        socket,
        "display-message",
        "-p",
        "-t",
        tab,
        "#{pane_in_mode}\t#{scroll_position}\t#{history_size}\t#{pane_height}",
        text=True,
    )
    if result.returncode != 0:
        return None
    parts = result.stdout.strip().split("\t")
    if len(parts) < 4:
        return None
    return {
        "in_mode": parts[0] == "1",
        "position": int(parts[1]) if parts[1].isdigit() else 0,
        "history": int(parts[2]) if parts[2].isdigit() else 0,
        "height": int(parts[3]) if parts[3].isdigit() else 0,
    }


def cancel_copy_mode(tab: str, socket: str = TMUX_SOCKET) -> bool:
    """Leave tmux copy-mode. No-ops (False) if the pane is already live."""
    if not TAB_RE.match(tab) or not has_session(tab, socket):
        return False
    if not _pane_in_mode(tab, socket):
        return False
    if _send_copy(tab, socket, "-X", "cancel"):
        return not _pane_in_mode(tab, socket)
    return False


def scroll_history(tab: str, lines: int, socket: str = TMUX_SOCKET) -> dict | None:
    """Move tmux copy-mode. Negative lines go toward older history."""
    state = pane_scroll_state(tab, socket)
    if state is None:
        return None
    try:
        delta = int(lines)
    except (TypeError, ValueError):
        return {**state, "ok": True, "moved": 0}
    delta = max(-80, min(80, delta))
    if delta == 0:
        return {**state, "ok": True, "moved": 0}

    if delta < 0:
        want = -delta
        if state["history"] <= 0:
            return {**state, "ok": True, "moved": 0}
        if not state["in_mode"]:
            _tmux(socket, "copy-mode", "-e", "-t", tab)
            state = pane_scroll_state(tab, socket) or state
        room = max(0, state["history"] - state["position"])
        moved = min(want, room)
        if moved:
            _send_copy(tab, socket, "-X", "-N", str(moved), "scroll-up")
        after = pane_scroll_state(tab, socket) or state
        return {**after, "ok": True, "moved": -moved}

    if not state["in_mode"]:
        return {**state, "ok": True, "moved": 0}
    moved = min(delta, state["position"])
    if moved:
        _send_copy(tab, socket, "-X", "-N", str(moved), "scroll-down")
    after = pane_scroll_state(tab, socket) or state
    if after["in_mode"] and after["position"] <= 0:
        cancel_copy_mode(tab, socket)
        after = pane_scroll_state(tab, socket) or after
    return {**after, "ok": True, "moved": moved}


def history_payload(
    tab: str,
    fingerprint: list[str],
    socket: str = TMUX_SOCKET,
) -> dict | None:
    if not TAB_RE.match(tab) or not has_session(tab, socket):
        return None
    lines = capture_pane(tab, socket)
    if lines is None:
        return None
    capped = lines[-MAX_RETURN_LINES:]
    mode, out = find_suffix(lines, fingerprint)
    return {"mode": mode, "lines": out, "all": capped, "count": len(lines)}


def _empty_scrollback() -> dict:
    return {"size": 0, "w": 0, "h": 0, "alt": 0, "mode": "none", "lines": []}


def scrollback_state(tab: str, socket: str = TMUX_SOCKET) -> dict | None:
    if not TAB_RE.match(tab) or not has_session(tab, socket):
        return None
    result = _tmux(
        socket,
        "display-message",
        "-p",
        "-t",
        tab,
        "#{history_size}\t#{pane_width}\t#{pane_height}\t#{alternate_on}",
        text=True,
    )
    if result.returncode != 0:
        return None
    parts = result.stdout.strip().split("\t")
    if len(parts) < 4:
        return None
    return {
        "history_size": int(parts[0]) if parts[0].isdigit() else 0,
        "pane_width": int(parts[1]) if parts[1].isdigit() else 0,
        "pane_height": int(parts[2]) if parts[2].isdigit() else 0,
        "alternate_on": 1 if parts[3] == "1" else 0,
    }


def capture_scrollback(
    tab: str,
    count: int | None = None,
    socket: str = TMUX_SOCKET,
) -> list[str] | None:
    if not TAB_RE.match(tab):
        return None
    if count is not None and count <= 0:
        return []
    start = f"-{int(count)}" if count is not None else "-"
    result = subprocess.run(
        [
            "tmux",
            "-L",
            socket,
            "capture-pane",
            "-p",
            "-e",
            "-S",
            start,
            "-E",
            "-1",
            "-t",
            tab,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    text = result.stdout
    if text.endswith("\n"):
        text = text[:-1]
    return text.split("\n") if text else []


def capture_visible(tab: str, socket: str = TMUX_SOCKET) -> list[str] | None:
    if not TAB_RE.match(tab):
        return None
    result = subprocess.run(
        ["tmux", "-L", socket, "capture-pane", "-p", "-e", "-S", "0", "-t", tab],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    text = result.stdout
    if text.endswith("\n"):
        text = text[:-1]
    return text.split("\n") if text else []


def scrollback_payload(
    tab: str,
    since: int | None,
    w: int | None,
    socket: str = TMUX_SOCKET,
) -> dict:
    if not TAB_RE.match(tab) or not has_session(tab, socket):
        return _empty_scrollback()
    state = scrollback_state(tab, socket)
    if state is None:
        return _empty_scrollback()
    size = state["history_size"]
    pane_w = state["pane_width"]
    pane_h = state["pane_height"]
    alt = state["alternate_on"]
    need_full = since is None or w is None or int(w) != pane_w or int(since) > size
    if need_full:
        lines = capture_scrollback(tab, None, socket) or []
        if len(lines) > MAX_RETURN_LINES:
            lines = lines[-MAX_RETURN_LINES:]
        return {
            "size": size,
            "w": pane_w,
            "h": pane_h,
            "alt": alt,
            "mode": "full",
            "lines": lines,
        }
    delta = size - int(since)
    lines = capture_scrollback(tab, delta, socket) or [] if delta > 0 else []
    return {
        "size": size,
        "w": pane_w,
        "h": pane_h,
        "alt": alt,
        "mode": "append",
        "lines": lines,
    }


def list_sessions(socket: str = TMUX_SOCKET) -> list[dict]:
    """Terminal sessions on this tunnel's tmux socket, newest activity first."""
    result = _tmux(
        socket,
        "list-sessions",
        "-F",
        "#{session_name}\t#{session_activity}\t#{pane_current_path}\t"
        "#{pane_current_command}\t#{session_attached}\t#{session_created}\t#{window_activity}\t#{@rc_prof}\t#{@rc_lock}",
        text=True,
    )
    now = time.time()
    if result.returncode != 0 or not result.stdout.strip():
        return []
    sessions: list[dict] = []
    for raw in result.stdout.splitlines():
        parts = raw.split("\t")
        if len(parts) < 5:
            continue
        name = parts[0].strip()
        if not TAB_RE.match(name):
            continue
        try:
            activity = int(parts[1])
        except ValueError:
            activity = 0
        try:
            attached = int(parts[4])
        except ValueError:
            attached = 0
        created = 0
        if len(parts) > 5:
            try:
                created = int(parts[5])
            except ValueError:
                created = 0
        # Output in the last few seconds (window_activity moves on output):
        # the tab strip shows it as a live dot.
        try:
            busy = len(parts) > 6 and now - int(parts[6]) < BUSY_S
        except ValueError:
            busy = False
        # Profile that opened the tab ("p" + id, tab_session.sh); the tab strip
        # shows its avatar. None until a current page has connected.
        prof = parts[7].strip() if len(parts) > 7 else ""
        path = parts[2]
        home = str(Path.home())
        if path == home:
            path = "~"
        elif path.startswith(home + "/"):
            path = "~" + path[len(home) :]
        sessions.append(
            {
                "id": name,
                "activity": activity,
                "path": path,
                "command": parts[3],
                "attached": attached,
                "created": created,
                "busy": busy,
                "owner": prof[1:] if prof.startswith("p") else None,
                "locked": len(parts) > 8 and parts[8].strip() == "1",
            }
        )
    sessions.sort(key=lambda item: item["activity"], reverse=True)
    return sessions


PROF_RE = re.compile(r"^p([a-z0-9][a-z0-9_-]{0,31})?$")


DEVICE_RE = re.compile(r"^d[a-z0-9]{8,32}$")


def tab_size(tab: str, prof: str, socket: str = TMUX_SOCKET, dev: str = "") -> dict:
    """The tab's size, and whether this profile only watches it.

    The profile that opened a tab owns its size (tab_session.sh); another
    profile's page scales the owner's columns and rows to fit its screen.
    Tabs running herdr follow herdr_size instead.
    """
    if not TAB_RE.match(tab or "") or not PROF_RE.match(prof or ""):
        return {"guest": False}
    result = _tmux(
        socket, "display-message", "-p", "-t", f"={tab}:", "#{window_width}\t#{window_height}\t#{@rc_prof}\t#{pane_current_command}", text=True
    )
    parts = result.stdout.strip().split("\t") if result.returncode == 0 else []
    if len(parts) >= 4 and parts[3] == "herdr":
        return herdr_size(tab, dev, socket=socket)
    try:
        cols, rows = int(parts[0]), int(parts[1])
    except (IndexError, ValueError):
        return {"guest": False}
    if len(parts) < 4 or not parts[2] or parts[2] == prof:
        # The owner's devices get the size too: one that did not type last
        # follows it, scaled (extra_keys.js), instead of tmux's dots.
        return {"guest": False, "cols": cols, "rows": rows}
    return {"guest": True, "cols": cols, "rows": rows}


# The "Ver historial" window: everything a tab or a herdr pane still holds,
# with its colors, for a read-only terminal scaled to the screen.
LOG_LINES = 5000
LOG_MAX_BYTES = 4 * 1024 * 1024


def pane_log(tab: str, pane: str, socket: str = TMUX_SOCKET) -> dict:
    """{"ok", "cols", "text"} of a tab (tmux history) or a herdr pane."""
    if pane:
        from .herdr import PANE_RE, _herdr_bin

        if not PANE_RE.match(pane):
            return {"ok": False}
        try:
            out = subprocess.run(
                [_herdr_bin(), "pane", "read", pane, "--source", "recent", "--lines", str(LOG_LINES), "--format", "ansi"],
                capture_output=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return {"ok": False}
        if out.returncode != 0:
            return {"ok": False}
        raw = out.stdout
        cols = 0
    else:
        if not TAB_RE.match(tab or ""):
            return {"ok": False}
        size = _tmux(socket, "display-message", "-p", "-t", f"={tab}:", "#{pane_width}", text=True)
        if size.returncode != 0:
            return {"ok": False}
        out = _tmux(socket, "capture-pane", "-p", "-e", "-S", f"-{LOG_LINES}", "-t", f"={tab}:")
        if out.returncode != 0:
            return {"ok": False}
        raw = out.stdout
        try:
            cols = int(size.stdout.strip())
        except ValueError:
            cols = 0
    text = raw[-LOG_MAX_BYTES:].decode("utf-8", errors="replace").rstrip("\n")
    return {"ok": True, "cols": cols, "text": text}


# A device of the owner's profile that types takes the tab's size
# (extra_keys.js). Tapping, focusing or opening the tab only watches.
CLAIM_MAX = 1000


def claim_tab_size(tab: str, prof: str, cols: int, rows: int, socket: str = TMUX_SOCKET, dev: str = "") -> dict:
    """Resize the tab's window to the screen of the device that typed.

    Only the owner's devices drive it; another profile only watches. In a
    herdr tab each device has its own view (herdr_size): typing there sizes
    only that device's view, never anyone else's, so whichever of its
    connections (two browser tabs, a reconnect) typed last gets its screen.
    """
    if not TAB_RE.match(tab or "") or not PROF_RE.match(prof or ""):
        return {"ok": False}
    if not (1 < cols <= CLAIM_MAX and 1 < rows <= CLAIM_MAX):
        return {"ok": False}
    result = _tmux(
        socket, "display-message", "-p", "-t", f"={tab}:", "#{window_width}\t#{window_height}\t#{@rc_prof}\t#{pane_current_command}", text=True
    )
    parts = result.stdout.strip().split("\t") if result.returncode == 0 else []
    if len(parts) >= 4 and parts[3] == "herdr":
        return _claim_herdr_view(tab, dev, cols, rows, socket)
    if len(parts) < 4 or (parts[2] and parts[2] != prof):
        return {"ok": False}
    if parts[0] == str(cols) and parts[1] == str(rows):
        # Same size: a resize would make herdr repaint every device for nothing.
        return {"ok": True}
    done = _tmux(socket, "resize-window", "-t", f"={tab}:", "-x", str(cols), "-y", str(rows))
    return {"ok": done.returncode == 0}


def _herdr_view(tab: str, dev: str, socket: str) -> tuple[str, str]:
    """This device's own herdr session for the tab, and its window size "WxH".

    Its view (hv-<dev>-<tab>), or the tab itself when this device opened it.
    ("", "") when it has none.
    """
    if not DEVICE_RE.match(dev or ""):
        return "", ""
    listing = _tmux(socket, "list-sessions", "-F", "#{session_name}\t#{@rc_dev}\t#{window_width}x#{window_height}", text=True)
    sessions: dict[str, tuple[str, str]] = {}
    if listing.returncode == 0:
        for line in listing.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) >= 2:
                sessions[fields[0]] = (fields[1], fields[2] if len(fields) >= 3 else "")
    view = f"hv-{dev}-{tab}"
    if view in sessions:
        return view, sessions[view][1]
    if tab in sessions and sessions[tab][0] == dev:
        return tab, sessions[tab][1]
    return "", ""


def _claim_herdr_view(tab: str, dev: str, cols: int, rows: int, socket: str) -> dict:
    mine, size = _herdr_view(tab, dev, socket)
    if not mine:
        return {"ok": False}
    if size == f"{cols}x{rows}":
        return {"ok": True}
    done = _tmux(socket, "resize-window", "-t", f"={mine}:", "-x", str(cols), "-y", str(rows))
    return {"ok": done.returncode == 0}


def herdr_size(tab: str, dev: str, socket: str = TMUX_SOCKET) -> dict:
    """herdr tabs: every device's view keeps its own screen's size.

    Each device looks through its own herdr client (tab_session.sh), so
    nobody's resolution follows anyone else's. A view left following another
    one (ignore-size, from before) gets this screen's size back.
    """
    mine, size = _herdr_view(tab, dev, socket)
    if not mine:
        return {"guest": False}
    clients = _tmux(socket, "list-clients", "-F", "#{client_name}\t#{client_session}\t#{client_width}\t#{client_height}\t#{client_flags}", text=True)
    for raw in (clients.stdout or "").splitlines():
        cols = raw.split("\t")
        if len(cols) >= 5 and cols[1] == mine and "ignore-size" in cols[4].split(","):
            _tmux(socket, "refresh-client", "-t", cols[0], "-f", "!ignore-size")
            _tmux(socket, "resize-window", "-t", f"={mine}:", "-x", cols[2], "-y", cols[3])
            size = f"{cols[2]}x{cols[3]}"
    # The view's size, so the page can tell when its claim no longer holds
    # (extra_keys.js). Not cols/rows: herdr views never follow anyone.
    return {"guest": False, "view": size} if size else {"guest": False}
