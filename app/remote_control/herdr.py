"""Read the running herdr layout so the Phone group can copy it as tabs.

herdr shows its panes side by side, which does not fit a phone. "Auto" copies
the herdr workspace you pick into a workspace of Phone, each pane a tab that
reopens the same conversation in the same folder, with the pane's owner.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from .workspaces import AUTO_RESUME, _profile_home, cli_profile, detect_cli, foreground_argv, rerun_line, resume_command

LABEL_MAX = 60


def _herdr_bin() -> str:
    return shutil.which("herdr") or str(Path.home() / ".local" / "bin" / "herdr")


def _api(*args: str) -> dict | None:
    try:
        result = subprocess.run(
            [_herdr_bin(), *args],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout)
    except ValueError:
        return None
    out = data.get("result") if isinstance(data, dict) else None
    return out if isinstance(out, dict) else None


def _pane_command(pane_id: str) -> str:
    """What to type in the copied tab: the conversation resume, a known CLI, or nothing."""
    info = _api("pane", "process-info", "--pane", pane_id)
    proc = (info or {}).get("process_info") or {}
    shell_pid = proc.get("shell_pid")
    if isinstance(shell_pid, int) and shell_pid > 0:
        profile = cli_profile(shell_pid)
        home = _profile_home(profile)
        cli, resume = detect_cli(shell_pid, home=home)
        line = resume_command(cli, resume, home=home)
        if line:
            return (f"RC_PROFILE={profile} " if home else "") + line
        argv = foreground_argv(shell_pid)
    else:
        argv = []
    if not argv:
        fg = proc.get("foreground_processes") or []
        argv = fg[0].get("argv") if fg and isinstance(fg[0], dict) else []
    if (
        isinstance(argv, list)
        and argv
        and all(isinstance(a, str) and "\n" not in a and "\r" not in a for a in argv)
        and os.path.basename(argv[0]) in AUTO_RESUME
    ):
        return rerun_line(argv)
    return ""


def _short(text: str) -> str:
    return " ".join(str(text or "").split())[:LABEL_MAX]


def herdr_plan(workspace: str = "") -> dict:
    """{"workspaces": [{id, name, panes: [{label, cwd, command, owner}]}]} or {"error": ...}.

    ``workspace`` (a herdr workspace id): only that one.
    """
    workspaces = _api("workspace", "list")
    panes = _api("pane", "list")
    if workspaces is None or panes is None:
        return {"error": "herdr no está corriendo"}
    home = str(Path.home())
    owners = _load_owners()
    by_ws: dict[str, list[dict]] = {}
    for pane in panes.get("panes") or []:
        if isinstance(pane, dict) and pane.get("workspace_id"):
            by_ws.setdefault(pane["workspace_id"], []).append(pane)
    out = []
    for ws in sorted(workspaces.get("workspaces") or [], key=lambda w: w.get("number") or 0):
        wid = str(ws.get("workspace_id") or "")
        if workspace and wid != workspace:
            continue
        items = []
        # pane list already comes in tab order, then pane order inside the tab
        for pane in by_ws.get(wid, []):
            pid = str(pane.get("pane_id") or "")
            cwd = str(pane.get("foreground_cwd") or pane.get("cwd") or home)
            if not os.path.isdir(cwd):
                cwd = home
            label = _short(pane.get("label") or pane.get("terminal_title_stripped") or os.path.basename(cwd))
            items.append({"id": pid, "label": label, "cwd": cwd, "command": _pane_command(pid), "owner": owners.get(pid, "")})
        if items:
            out.append({"id": wid, "name": _short(ws.get("label")) or f"herdr {ws.get('number', '')}".strip(), "panes": items})
    if not out:
        return {"error": "Ese space de herdr ya no existe" if workspace else "herdr no tiene paneles abiertos"}
    return {"workspaces": out}


def tab_launch_context() -> tuple[Path, str, dict[str, str]]:
    """tmux conf, login shell and environment that tunnel tabs start with."""
    from .tunnel import TunnelService

    service = TunnelService()
    return service.run_dir / "tmux.tab.conf", service._resolve_user_shell(), service._session_env()


# --- who opened each herdr pane ------------------------------------------------
# The page marks every herdr pane with the avatar of the profile that opened
# it. herdr does not know about profiles, so a pane belongs to the profile
# active (the device that typed last, profiles.py) when it first shows up in
# the snapshot. The page polls every few seconds while a herdr tab is open,
# so that is the device that just split or opened it.

MARK_BOXES = 32
MARK_LINES = 8
SHAPE_TOLERANCE = 0.06
# Two layouts this much closer in shape than the next: the closest is the one.
SHAPE_MARGIN = 0.02
# herdr's scrollbar and frame glyphs at the ends of a line the page read.
EDGE_GLYPHS_RE = re.compile(r"^[\u2500-\u259f\s]+|[\u2500-\u259f\s]+$")
# Several tabs with the same shape and nothing on screen to tell them apart:
# each device keeps the tab it was last found on.
_last_tab: dict[str, str] = {}
# A new pane (a split, a new tab) belongs to whoever made it: of the devices
# showing that herdr tab, the one that acted (key or click) last, if that was
# just now. Only failing that the active profile (the device that typed last
# anywhere, maybe someone else on another screen).
# dev -> {"prof": id, "tab": herdr tab id, "seen": epoch, "acted": epoch}
_viewers: dict[str, dict] = {}
VIEWER_TTL_S = 10.0
NEW_PANE_ACT_S = 8.0
# A new pane another device's scan finds first: its maker's own scan comes
# within a moment (the page looks again right after a key or a click), so
# the decision waits that long before falling back to the active profile.
NEW_PANE_WAIT_S = 3.0
_unsure: dict[str, float] = {}


def _owners_file() -> Path:
    from .profiles import base_dir

    return base_dir() / "herdr-owners.json"


def _load_owners() -> dict[str, str]:
    try:
        data = json.loads(_owners_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def _save_owners(owners: dict[str, str]) -> None:
    path = _owners_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(owners), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _clean_boxes(raw: object) -> list[dict]:
    """Pane frames the page found on its own screen: cells plus a few lines of text."""
    boxes = []
    if not isinstance(raw, list):
        return boxes
    for item in raw[:MARK_BOXES]:
        if not isinstance(item, dict):
            return []
        try:
            x, y, w, h = (int(item[k]) for k in ("x", "y", "w", "h"))
        except (KeyError, TypeError, ValueError):
            return []
        if w < 3 or h < 3 or x < 0 or y < 0:
            return []
        lines = item.get("lines")
        lines = [EDGE_GLYPHS_RE.sub("", " ".join(str(t).split()))[:200] for t in lines[:MARK_LINES]] if isinstance(lines, list) else []
        boxes.append({"x": x, "y": y, "w": w, "h": h, "lines": [t for t in lines if len(t) >= 4]})
    return boxes


def _outer_boxes(boxes: list[dict]) -> list[dict]:
    """Without the boxes inside another: a CLI's table in a pane is not a pane."""

    def inside(a: dict, b: dict) -> bool:
        return a is not b and a["x"] >= b["x"] and a["y"] >= b["y"] and a["x"] + a["w"] <= b["x"] + b["w"] and a["y"] + a["h"] <= b["y"] + b["h"]

    return [a for a in boxes if not any(inside(a, b) for b in boxes)]


def _norm(rects: list[tuple[int, int, int, int]]) -> list[tuple[float, float, float, float]]:
    left = min(r[0] for r in rects)
    top = min(r[1] for r in rects)
    width = max(r[0] + r[2] for r in rects) - left or 1
    height = max(r[1] + r[3] for r in rects) - top or 1
    return [((r[0] - left) / width, (r[1] - top) / height, r[2] / width, r[3] / height) for r in rects]


def _layout_panes(layout: dict) -> list[tuple[str, tuple[int, int, int, int]]]:
    panes = []
    if layout.get("zoomed"):
        # A zoomed tab shows only its focused pane, filling the area.
        area = layout.get("area") or {}
        pid = layout.get("focused_pane_id")
        if isinstance(pid, str):
            panes.append((pid, (area.get("x", 0), area.get("y", 0), area.get("width", 1), area.get("height", 1))))
        return panes
    for pane in layout.get("panes") or []:
        rect = pane.get("rect") if isinstance(pane, dict) else None
        if isinstance(rect, dict) and isinstance(pane.get("pane_id"), str):
            panes.append((pane["pane_id"], (rect.get("x", 0), rect.get("y", 0), rect.get("width", 1), rect.get("height", 1))))
    return panes


def _shape_match(boxes: list[dict], panes: list[tuple[str, tuple]]) -> list[str] | None:
    """Pane id for each box when the layout has the same shape, else None."""
    found = _shape_fit(boxes, panes)
    return found[0] if found else None


def _shape_fit(boxes: list[dict], panes: list[tuple[str, tuple]], tolerance: float = SHAPE_TOLERANCE) -> tuple[list[str], float] | None:
    """Pane id for each box and how far off the shape is, None past the tolerance."""
    if len(panes) != len(boxes):
        return None
    seen = _norm([(b["x"], b["y"], b["w"], b["h"]) for b in boxes])
    want = _norm([rect for _, rect in panes])
    out: list[str] = []
    used: set[int] = set()
    worst = 0.0
    for box in seen:
        best, best_d = -1, 9.0
        for i, rect in enumerate(want):
            if i in used:
                continue
            d = max(abs(a - b) for a, b in zip(box, rect))
            if d < best_d:
                best, best_d = i, d
        if best < 0 or best_d > tolerance:
            return None
        used.add(best)
        worst = max(worst, best_d)
        out.append(panes[best][0])
    return out, worst


def _line_seen(line: str, text: str) -> bool:
    # A frame narrower than the pane cuts its lines: their start still counts.
    return line in text or (len(line) >= 16 and line[:16] in text)


def _text_score(boxes: list[dict], ids: list[str]) -> int:
    total = 0
    for box, pid in zip(boxes, ids):
        if box["lines"]:
            text = _pane_text_cached(pid)
            total += sum(1 for line in box["lines"] if _line_seen(line, text))
    return total


def _title_holds(boxes: list[dict], ids: list[str], layout: dict, snap: dict) -> bool:
    """The tab the client's title names is the one on screen: no other tab of
    the same shape shows the frames' text better.

    The title lags: switching workspaces from herdr's sidebar can leave the
    old name, and a twin tab (two equal columns) fits its shape as well. Then
    the marks, the sizes held (hold_pane) and "Ver historial" all went to
    the other tab's panes.
    """
    others = []
    for lay in snap.get("layouts") or []:
        if not isinstance(lay, dict) or lay is layout or lay.get("tab_id") == layout.get("tab_id"):
            continue
        found = _shape_fit(boxes, _layout_panes(lay), VIEW_TOLERANCE)
        if found:
            others.append(found[0])
    if not others:
        return True
    mine = _text_score(boxes, ids)
    return all(_text_score(boxes, cand) <= mine for cand in others)


def _pick_layout(boxes: list[dict], candidates: list[tuple[dict, list[str], float]], dev: str) -> list[str] | None:
    """Which of the layouts with this shape the page is showing.

    The text on screen first; then a shape clearly closer than the rest; then
    the tab this device was last found on.
    """
    if len(candidates) == 1:
        return candidates[0][1]
    scored = []
    for layout, ids, dist in candidates:
        score = 0
        for box, pid in zip(boxes, ids):
            text = " ".join(_pane_text(pid).split())
            score += sum(1 for line in box["lines"] if _line_seen(line, text))
        scored.append((score, layout, ids))
    scored.sort(key=lambda item: item[0], reverse=True)
    if scored[0][0] > 0 and (len(scored) < 2 or scored[1][0] < scored[0][0]):
        return scored[0][2]
    by_shape = sorted(candidates, key=lambda item: item[2])
    if by_shape[1][2] - by_shape[0][2] >= SHAPE_MARGIN:
        return by_shape[0][1]
    last = _last_tab.get(dev)
    for layout, ids, _ in candidates:
        if last and layout.get("tab_id") == last:
            return ids
    return None


# Keys go straight to a pane (send_input) only when the page's frames are
# surely that tab's panes: other tabs with the same shape (common: two equal
# columns) and the page would type into a pane of another tab, and the keys
# vanish from the screen. Then the text on screen must name it.
# Asked on every look (a cached "yes" would outlive a switch to a twin tab);
# each pane's text is read at most once a second (_pane_text_cached).
_text_cache: dict[str, tuple[str, float]] = {}
TEXT_TTL_S = 1.0


def _pane_text_cached(pid: str) -> str:
    now = time.time()
    hit = _text_cache.get(pid)
    if hit and now - hit[1] < TEXT_TTL_S:
        return hit[0]
    for old in [k for k, (_, at) in _text_cache.items() if now - at > 10 * TEXT_TTL_S]:
        _text_cache.pop(old, None)
    text = " ".join(_pane_text(pid).split())
    _text_cache[pid] = (text, now)
    return text


def _surely(boxes: list[dict], ids: list[str], snap: dict) -> bool:
    """These frames are these panes beyond doubt: no other tab has the shape, or the text says so."""
    others = []
    for lay in snap.get("layouts") or []:
        if not isinstance(lay, dict):
            continue
        found = _shape_fit(boxes, _layout_panes(lay), VIEW_TOLERANCE)
        if found and found[0] != ids:
            others.append(found[0])
    if not others:
        sure = True
    else:

        def score(cand: list[str]) -> int:
            total = 0
            for box, pid in zip(boxes, cand):
                if box["lines"]:
                    text = _pane_text_cached(pid)
                    total += sum(1 for line in box["lines"] if _line_seen(line, text))
            return total

        mine = score(ids)
        sure = mine > 0 and all(score(o) < mine for o in others)
    return sure


def _pane_text(pane_id: str) -> str:
    try:
        result = subprocess.run(
            [_herdr_bin(), "pane", "read", pane_id, "--source", "visible"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return " ".join(result.stdout.split()) if result.returncode == 0 else ""


# --- which tab each device sees ----------------------------------------------------
# No guessing from shapes when herdr can say it. Each device looks through its
# own herdr client: a tmux session hv-<device>-<tab> (tab_session.sh), or the
# tab itself for the device that opened it. herdr titles that client's
# terminal "workspace: <name>", and a workspace's active tab and focused
# pane are the same for every client (session.json keeps one of each). So:
# device -> its client -> its workspace -> that workspace's active tab, whose
# layout lists exactly the panes on that screen.

WORKSPACE_TITLE_RE = re.compile(r"^workspace: (.+)$")
# The page's frames, from this device's screen, against the snapshot's
# layout, computed at another client's size: same tab, so only rounding
# separates them (more on a narrow phone).
VIEW_TOLERANCE = 0.3
# Last "workspace: <name>" title of each client session. Anything a pane
# prints can overwrite a tmux pane title: an image escape (kitty graphics,
# `\e_Ga=d,...\e\\`) becomes the title until herdr sets it again.
_last_title: dict[str, str] = {}


def _device_client(dev: str, tab: str) -> str:
    """The tmux session where this device's herdr client runs, "" if unknown."""
    from .history import TAB_RE, TMUX_SOCKET, _tmux

    if not DEVICE_ID_RE.match(dev or "") or not TAB_RE.match(tab or ""):
        return ""
    listing = _tmux(TMUX_SOCKET, "list-sessions", "-F", "#{session_name}\t#{@rc_dev}", text=True)
    sessions = dict(line.split("\t", 1) for line in (listing.stdout or "").splitlines() if "\t" in line)
    view = f"hv-{dev}-{tab}"
    if view in sessions:
        return view
    return tab if sessions.get(tab) == dev else ""


def device_view(dev: str, tab: str, snap: dict) -> dict | None:
    """The layout of the herdr tab this device is looking at, None if herdr does not say."""
    from .history import TMUX_SOCKET, _tmux

    session = _device_client(dev, tab)
    if not session:
        return None
    title = _tmux(TMUX_SOCKET, "display-message", "-p", "-t", f"={session}:", "#{pane_title}", text=True).stdout.strip()
    m = WORKSPACE_TITLE_RE.match(title)
    if m:
        _last_title[session] = title
    else:
        m = WORKSPACE_TITLE_RE.match(_last_title.get(session, ""))
    if not m:
        return None
    named = [w for w in snap.get("workspaces") or [] if isinstance(w, dict) and w.get("label") == m.group(1)]
    # Two workspaces with that name: the title cannot tell them apart.
    if len(named) != 1:
        return None
    active = named[0].get("active_tab_id")
    return next((lay for lay in snap.get("layouts") or [] if isinstance(lay, dict) and lay.get("tab_id") == active), None)


def which_pane(pane: object, raw_lines: object) -> dict:
    """The herdr pane showing these lines: ``pane`` (a mark's) unless its text
    does not match and another pane's does.

    A mark is only as right as the guess behind it: with a stale client
    title, frames are matched by shape, and twin layouts (two equal columns)
    in other tabs fit as well. "Ver historial" must open what the person
    clicked, so the frame's own text decides.
    """
    pane = pane if isinstance(pane, str) and PANE_RE.match(pane) else ""
    lines = []
    if isinstance(raw_lines, list):
        for t in raw_lines[:MARK_LINES]:
            text = EDGE_GLYPHS_RE.sub("", " ".join(str(t).split()))[:200]
            if len(text) >= 4:
                lines.append(text)
    if not lines:
        return {"ok": bool(pane), "pane": pane}
    snap = (_api("api", "snapshot") or {}).get("snapshot")
    live = [p["pane_id"] for p in (snap or {}).get("panes") or [] if isinstance(p, dict) and isinstance(p.get("pane_id"), str)]

    def score(pid: str) -> int:
        text = _pane_text_cached(pid)
        return sum(1 for line in lines if _line_seen(line, text))

    mine = score(pane) if pane in live else -1
    if mine >= len(lines):
        return {"ok": True, "pane": pane}
    best, top = pane, mine
    for pid in live:
        if pid == pane:
            continue
        got = score(pid)
        if got > top:
            best, top = pid, got
    if top <= 0:
        return {"ok": bool(pane), "pane": pane}
    return {"ok": True, "pane": best}


def pane_marks(raw_boxes: object, viewer: object = None) -> dict:
    """Owner profile of each pane frame the page sees ("" is the primary user).

    ``viewer`` ({prof, dev, single, idle_ms}) says who measured the frames:
    the panes of that profile get held at the size they have on its screen.
    ``acted_ms``: how long ago it pressed a key or clicked (a new pane in the
    tab it shows is then its own).
    """
    boxes = _outer_boxes(_clean_boxes(raw_boxes))
    snap = (_api("api", "snapshot") or {}).get("snapshot")
    if not boxes or not isinstance(snap, dict):
        return {"ok": True, "marks": []}
    live = {p["pane_id"] for p in snap.get("panes") or [] if isinstance(p, dict) and isinstance(p.get("pane_id"), str)}
    _drop_dead_holds(live)
    _drop_dead_locks(live)
    if not live:
        return {"ok": True, "marks": []}
    dev = str(viewer.get("dev") or "") if isinstance(viewer, dict) else ""
    tab = str(viewer.get("tab") or "") if isinstance(viewer, dict) else ""
    layout = device_view(dev, tab, snap)
    ids: list[str] | None = None
    if layout is not None:
        # Known tab: its frames are its panes.
        found = _shape_fit(boxes, _layout_panes(layout), VIEW_TOLERANCE)
        ids = found[0] if found else None
        if ids and not _title_holds(boxes, ids, layout, snap):
            ids = None
        if not ids:
            # They are not: the title is stale (a new workspace, a title a
            # pane overwrote). Look for the tab by its shape instead.
            layout = None
    exact = layout is not None
    if layout is None:
        # An older page (no tab) or herdr without the title: by shape, as before.
        candidates = []
        for lay in snap.get("layouts") or []:
            if isinstance(lay, dict) and (found := _shape_fit(boxes, _layout_panes(lay))):
                candidates.append((lay, found[0], found[1]))
        ids = _pick_layout(boxes, candidates, dev) if candidates else None
        if ids and DEVICE_ID_RE.match(dev):
            for lay, cand, _ in candidates:
                if cand == ids and isinstance(lay.get("tab_id"), str):
                    _last_tab[dev] = lay["tab_id"]
                    layout = lay
    if ids and isinstance(layout, dict):
        _note_viewer(dev, viewer, layout.get("tab_id"))
    fresh = _pane_owners(snap, live)
    if not ids:
        return {"ok": True, "marks": []}
    if isinstance(viewer, dict):
        _hold_owned(boxes, ids, fresh, viewer)
    locks = _load_locks()
    focused = layout.get("focused_pane_id") if isinstance(layout, dict) else None
    return {
        "ok": True,
        "exact": exact,
        # Typing may go straight to these panes (else through herdr).
        "sure": _surely(boxes, ids, snap),
        "marks": [
            {"box": i, "pane": pid, "owner": fresh.get(pid, ""), "locked": pid in locks, "focused": pid == focused}
            for i, pid in enumerate(ids)
        ],
    }


# --- each pane keeps its owner's size ------------------------------------------------
# A herdr pane is one terminal with one size, and herdr gives it the size of
# the last herdr client that attached: another person opening the tab would
# reflow the owner's agent. Instead, while its owner's page reports the
# pane's frame, a herdr terminal controller holds the pane at that size
# (`herdr terminal session control --takeover`: it owns the size only; input
# from every herdr client still goes through). Everyone else sees the pane
# at the owner's size inside their own layout.

PROF_ARG_RE = re.compile(r"^p([a-z0-9][a-z0-9_-]{0,31})?$")
DEVICE_ID_RE = re.compile(r"^d[a-z0-9]{8,32}$")
HOLD_MIN = (10, 3)
HOLD_MAX = (1000, 500)
# Two devices of the owner on screen: the one used last (a key, a click, a
# drag of a split: herdr's own rule) sets the size. A device whose page stopped
# reporting (closed, hidden, on another tab) for HOLD_STALE_S no longer
# keeps it: any device showing the pane takes it, or its size stays stuck
# at a phone's that left days ago. Pages report every 1.5 s.
HOLD_STALE_S = 8.0
_holds: dict[str, dict] = {}
_holds_lock = threading.Lock()


def _note_viewer(dev: str, viewer: object, tab_id: object) -> None:
    """This device shows that herdr tab, and acted this long ago."""
    if not isinstance(viewer, dict) or not DEVICE_ID_RE.match(dev) or not isinstance(tab_id, str):
        return
    prof = str(viewer.get("prof") or "")
    if not PROF_ARG_RE.match(prof):
        return
    try:
        acted_ms = max(0, int(viewer.get("acted_ms", viewer.get("idle_ms")) or 0))
    except (TypeError, ValueError):
        return
    now = time.time()
    for old in [d for d, v in _viewers.items() if now - v["seen"] > VIEWER_TTL_S]:
        _viewers.pop(old, None)
    _viewers[dev] = {"prof": prof[1:], "tab": tab_id, "seen": now, "acted": now - acted_ms / 1000}


def _maker(tab_id: object) -> str | None:
    """The profile of whoever just acted on the device showing this tab, None if nobody did."""
    now = time.time()
    near = [
        v
        for v in _viewers.values()
        if v["tab"] == tab_id and now - v["seen"] <= VIEWER_TTL_S and now - v["acted"] <= NEW_PANE_ACT_S
    ]
    return max(near, key=lambda v: v["acted"])["prof"] if near else None


def _pane_owners(snap: dict, live: set[str]) -> dict[str, str]:
    """Every live pane's owner; a new one gets its maker's (or else the active profile)."""
    from .profiles import read_active

    owners = _load_owners()
    fresh = {pid: owners.get(pid, "") for pid in live if pid in owners}
    if len(fresh) != len(live) or len(owners) != len(fresh):
        tabs = {p["pane_id"]: p.get("tab_id") for p in snap.get("panes") or [] if isinstance(p, dict) and isinstance(p.get("pane_id"), str)}
        active = read_active()
        now = time.time()
        for gone in [pid for pid in _unsure if pid not in live]:
            _unsure.pop(gone, None)
        waiting: dict[str, str] = {}
        for pid in live - fresh.keys():
            maker = _maker(tabs.get(pid))
            if maker is None:
                # A CLI started there first already noted its owner (profiles.zsh).
                guess = _read_pin(pid, active)
                if now - _unsure.setdefault(pid, now) < NEW_PANE_WAIT_S:
                    waiting[pid] = guess
                else:
                    _unsure.pop(pid, None)
                    fresh[pid] = guess
                continue
            _unsure.pop(pid, None)
            fresh[pid] = maker
            # Over the guess profiles.zsh may have noted (the active profile).
            try:
                _pins_dir().mkdir(parents=True, exist_ok=True)
                (_pins_dir() / pid).write_text(maker + "\n", encoding="utf-8")
            except OSError:
                pass
        _save_owners(fresh)
        _drop_dead_pins(live)
        _write_missing_pins(fresh)
        # Shown with the guess meanwhile; not kept until it is sure.
        return {**fresh, **waiting}
    _write_missing_pins(fresh)
    return fresh


def _owner_size(box: dict, single: bool) -> tuple[int, int]:
    """Pane size from the frame measured on screen.

    Framed panes: the box includes the frame, and herdr keeps one column for
    its scrollbar. A tab with one pane has no frame: the box is the area
    right of the sidebar, still minus the scrollbar column.
    """
    if single:
        return box["w"] - 1, box["h"]
    return box["w"] - 3, box["h"] - 2


def _hold_owned(boxes: list[dict], ids: list[str], owners: dict[str, str], viewer: dict) -> None:
    prof = str(viewer.get("prof") or "")
    dev = str(viewer.get("dev") or "")
    if not PROF_ARG_RE.match(prof) or not DEVICE_ID_RE.match(dev):
        return
    try:
        idle_ms = max(0, int(viewer.get("acted_ms", viewer.get("idle_ms")) or 0))
    except (TypeError, ValueError):
        idle_ms = 0
    typed_at = time.time() - idle_ms / 1000
    single = viewer.get("single") is True and len(boxes) == 1
    for box, pid in zip(boxes, ids):
        if owners.get(pid, "") != prof[1:]:
            continue
        cols, rows = _owner_size(box, single)
        if HOLD_MIN[0] <= cols <= HOLD_MAX[0] and HOLD_MIN[1] <= rows <= HOLD_MAX[1]:
            hold_pane(pid, cols, rows, dev, typed_at)


def hold_pane(pane: str, cols: int, rows: int, dev: str, typed_at: float) -> bool:
    """Keep a pane at cols x rows. Returns whether this report changed anything."""
    with _holds_lock:
        hold = _holds.get(pane)
        alive = hold is not None and hold["proc"].poll() is None
        now = time.time()
        stale = alive and now - hold.get("seen", 0.0) > HOLD_STALE_S
        if alive and hold["dev"] != dev and typed_at <= hold["typed_at"] and not stale:
            return False
        if alive and hold["size"] == (cols, rows):
            hold.update(dev=dev, seen=now, typed_at=max(typed_at, hold["typed_at"]) if hold["dev"] == dev else typed_at)
            return False
        if alive:
            try:
                hold["proc"].stdin.write(json.dumps({"type": "terminal.resize", "cols": cols, "rows": rows}) + "\n")
                hold["proc"].stdin.flush()
                hold.update(size=(cols, rows), dev=dev, seen=now, typed_at=typed_at)
                return True
            except (OSError, ValueError):
                _stop(hold)
        try:
            proc = subprocess.Popen(
                [_herdr_bin(), "terminal", "session", "control", pane, "--takeover", "--cols", str(cols), "--rows", str(rows)],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
                start_new_session=True,
            )
        except OSError:
            _holds.pop(pane, None)
            return False
        _holds[pane] = {"proc": proc, "size": (cols, rows), "dev": dev, "seen": now, "typed_at": typed_at}
        return True


# --- each device types into its own pane ------------------------------------------
# herdr keeps one focused pane per tab for every client: when two people share
# a tab and one clicks another pane, the other one's keys follow that focus.
# So the page sends what its person types with the pane it meant (the one
# they last clicked), and it goes straight into that pane through its
# terminal controller (the one that holds its size, or a new one), whatever
# herdr has focused.


def send_input(pane: str, text: str) -> bool:
    if not PANE_RE.match(pane or "") or not text:
        return False
    with _holds_lock:
        hold = _holds.get(pane)
        if hold is None or hold["proc"].poll() is not None:
            # At the size it has: a controller without one gets herdr's
            # headless size (120x40) and the pane reflows ("Ver historial"
            # typing into a pane its owner's page is not holding).
            size = pane_size(pane)
            sized = ["--cols", str(size[0]), "--rows", str(size[1])] if size else []
            try:
                proc = subprocess.Popen(
                    [_herdr_bin(), "terminal", "session", "control", pane, "--takeover", *sized],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    start_new_session=True,
                )
            except OSError:
                _holds.pop(pane, None)
                return False
            # Nobody's: the owner's page takes it over at its next report.
            hold = {"proc": proc, "size": size, "dev": "", "seen": 0.0, "typed_at": 0.0}
            _holds[pane] = hold
        try:
            hold["proc"].stdin.write(json.dumps({"type": "terminal.input", "text": text}) + "\n")
            hold["proc"].stdin.flush()
            return True
        except (OSError, ValueError):
            _holds.pop(pane, None)
            return False


def pane_size(pane: str) -> tuple[int, int] | None:
    """(cols, rows) of a pane's terminal, read from its pty: herdr does not say."""
    import fcntl
    import struct
    import termios

    if not PANE_RE.match(pane or ""):
        return None
    info = (_api("pane", "process-info", "--pane", pane) or {}).get("process_info") or {}
    pid = info.get("shell_pid")
    if not isinstance(pid, int):
        return None
    try:
        fds = os.listdir(f"/proc/{pid}/fd")
    except OSError:
        return None
    for fd in fds:
        try:
            tty = os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            continue
        if not tty.startswith("/dev/pts/"):
            continue
        try:
            handle = os.open(tty, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        except OSError:
            continue
        try:
            rows, cols = struct.unpack("HHHH", fcntl.ioctl(handle, termios.TIOCGWINSZ, b"\0" * 8))[:2]
        except OSError:
            continue
        finally:
            os.close(handle)
        if cols > 0 and rows > 0:
            return cols, rows
    return None


def _stop(hold: dict) -> None:
    proc = hold["proc"]
    try:
        # Closing stdin releases the terminal; herdr lays the pane out again.
        proc.stdin.close()
    except (OSError, ValueError):
        pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()


def release_pane(pane: str) -> None:
    with _holds_lock:
        hold = _holds.pop(pane, None)
    if hold is not None:
        _stop(hold)


def _drop_dead_holds(live: set[str]) -> None:
    with _holds_lock:
        gone = [pid for pid, hold in _holds.items() if pid not in live or hold["proc"].poll() is not None]
        holds = [_holds.pop(pid) for pid in gone]
    for hold in holds:
        _stop(hold)


# --- changing whose a pane is ----------------------------------------------------
# Clicking a pane's mark picks another profile for it. Every pane's owner is
# kept in pane-profile/<pane id>, which the shell wrapper (web/profiles.zsh)
# reads through HERDR_PANE_ID: every CLI started in that pane runs with its
# owner's account, whichever device typed last. A Claude waiting for input
# in the pane comes back right away with the new account, in the same chat
# (rc_sharechats.py links it into every profile).

PANE_RE = re.compile(r"^w[0-9A-Za-z]+:p[0-9A-Za-z]+$")
RESTART_WAIT_S = 6.0


def _pins_dir() -> Path:
    from .profiles import base_dir

    return base_dir() / "pane-profile"


def _read_pin(pane: str, default: str) -> str:
    try:
        return (_pins_dir() / pane).read_text(encoding="utf-8").strip()
    except OSError:
        return default


def _write_missing_pins(owners: dict[str, str]) -> None:
    """Every known pane's owner, where the shell wrapper reads it."""
    try:
        _pins_dir().mkdir(parents=True, exist_ok=True)
        have = {p.name for p in _pins_dir().iterdir()}
    except OSError:
        return
    for pane, prof in owners.items():
        if pane not in have and PANE_RE.match(pane):
            try:
                (_pins_dir() / pane).write_text(prof + "\n", encoding="utf-8")
            except OSError:
                pass


def _drop_dead_pins(live: set[str]) -> None:
    try:
        pins = list(_pins_dir().iterdir())
    except OSError:
        return
    for pin in pins:
        if not PANE_RE.match(pin.name) or pin.name not in live:
            try:
                pin.unlink()
            except OSError:
                pass


def _foreground_pgid(shell_pid: int) -> int | None:
    """Process group of the job in front of the pane's shell, None at a prompt."""
    try:
        stat = Path(f"/proc/{shell_pid}/stat").read_text()
    except OSError:
        return None
    fields = stat[stat.rindex(")") + 2 :].split()
    try:
        pgrp, tpgid = int(fields[2]), int(fields[5])
    except (IndexError, ValueError):
        return None
    return tpgid if tpgid > 0 and tpgid != pgrp else None


def _share_chats() -> None:
    from .profiles import base_dir

    script = Path(__file__).with_name("web") / "rc_sharechats.py"
    try:
        subprocess.run([sys.executable, "-I", str(script), str(base_dir())], timeout=20, check=False)
    except (OSError, subprocess.SubprocessError):
        pass


def _move_cli(pane: str, prof: str, status: str) -> dict:
    """Bring a waiting Claude in a herdr pane back with its new account, same chat."""
    proc = (_api("pane", "process-info", "--pane", pane) or {}).get("process_info") or {}
    shell_pid = proc.get("shell_pid")
    if not isinstance(shell_pid, int) or shell_pid <= 0:
        return {"restarted": False}

    def run(line: str) -> None:
        subprocess.run([_herdr_bin(), "pane", "run", pane, line], capture_output=True, timeout=5, check=False)

    return _restart_cli(shell_pid, prof, status == "working", run)


# The CLIs a profile change closes and reopens with the new account, in the
# same conversation (their chats are shared by every profile: rc_sharechats.py).
CLI_NAMES = {"claude": "Claude", "agent": "Cursor Agent", "agy": "Antigravity", "pi": "pi"}


def _restart_cli(shell_pid: int, prof: str, working: bool, run) -> dict:
    """Close a waiting CLI under shell_pid and reopen it as prof, same chat.

    ``run`` types a command line in that shell. One at work keeps its account
    until someone closes it; one with no conversation yet just reopens.
    """
    fg = _foreground_pgid(shell_pid)
    if fg is None:
        return {"restarted": False}
    current = cli_profile(shell_pid)
    cli, sid = detect_cli(shell_pid, home=_profile_home(current))
    if not cli or current == prof:
        return {"restarted": False}
    name = CLI_NAMES.get(cli)
    if name is None:
        # A learned CLI that knows how to resume reopens the same way (adapters.py).
        from .adapters import get as learned_adapter

        adapter = learned_adapter(cli)
        name = adapter["name"] if adapter and adapter.get("resume") else None
    if name is None:
        return {"restarted": False, "note": f"{cli} sigue con la cuenta anterior hasta que lo cierres"}
    if working:
        return {"restarted": False, "note": f"{name} está trabajando: el cambio aplica cuando lo vuelvas a abrir"}
    # The new account must see this conversation before it is reopened.
    _share_chats()
    try:
        os.killpg(fg, signal.SIGTERM)
    except OSError:
        return {"restarted": False, "note": f"No se pudo cerrar {name}"}
    deadline = time.monotonic() + RESTART_WAIT_S
    while _foreground_pgid(shell_pid) is not None:
        if time.monotonic() > deadline:
            return {"restarted": False, "note": f"{name} no se cerró: ciérralo y ábrelo de nuevo"}
        time.sleep(0.2)
    line = resume_command(cli, sid, home=_profile_home(prof)) or cli
    try:
        run(f" RC_PROFILE={prof} {line}")
    except (OSError, subprocess.SubprocessError):
        return {"restarted": False, "note": f"{name} se cerró: ábrelo de nuevo"}
    return {"restarted": True, "cli": name}


def set_pane_owner(pane: object, prof: object, by: object = None) -> dict:
    """Make a herdr pane another profile's: its mark, and the account its CLIs use."""
    from .profiles import home_of

    if not isinstance(pane, str) or not PANE_RE.match(pane):
        return {"ok": False, "error": "Panel no válido"}
    holder = lock_owner(pane)
    if holder is not None and str(by or "") != "p" + holder:
        return {"ok": False, "error": "Panel bloqueado por " + _label(holder)}
    prof = str(prof or "")
    if prof and home_of(prof) is None:
        return {"ok": False, "error": "Ese perfil no existe"}
    panes = (_api("pane", "list") or {}).get("panes") or []
    info = next((p for p in panes if isinstance(p, dict) and p.get("pane_id") == pane), None)
    if info is None:
        return {"ok": False, "error": "Ese panel ya no existe"}
    owners = _load_owners()
    if owners.get(pane, "") != prof:
        # The new owner's page holds it at their size from its next report.
        release_pane(pane)
    owners[pane] = prof
    _save_owners(owners)
    # A lock is its owner's: a new owner starts unlocked.
    if pane_locked(pane):
        _save_locks(_load_locks() - {pane})
    try:
        _pins_dir().mkdir(parents=True, exist_ok=True)
        (_pins_dir() / pane).write_text(prof + "\n", encoding="utf-8")
    except OSError:
        return {"ok": False, "error": "No se pudo guardar"}
    return {"ok": True, **_move_cli(pane, prof, str(info.get("agent_status") or ""))}


# --- changing whose a tab is ------------------------------------------------------
# A plain tab (no herdr) has one owner: @rc_prof on its tmux session. Its
# devices size the tab, everyone else attaches with ignore-size and sees it
# scaled (tab_session.sh), and its CLIs run with the owner's account
# (web/profiles.zsh reads @rc_prof). tab_session.sh notes each client's
# profile in @rc_cprof_<tty> so their flags can follow the change.

# A CLI at work shows how to stop it under its spinner ("esc to interrupt";
# Gemini: "esc to cancel"); a waiting one does not. The tab's last output
# time is no sign: an idle Claude redraws itself on every resize and when
# it opens, which is just when someone moves the tab to another profile.
WORKING_RE = re.compile(r"\b(esc|ctrl\+c) to (interrupt|cancel|stop)\b", re.I)


def _client_key(client: str) -> str:
    return "@rc_cprof_" + re.sub(r"[^a-z0-9]", "_", client)


def set_tab_owner(tab: object, prof: object, by: object = None) -> dict:
    """Make a tab another profile's: its size, its dot and the account its CLIs use."""
    from .history import TAB_RE, TMUX_SOCKET, _tmux
    from .profiles import home_of

    if not isinstance(tab, str) or not TAB_RE.match(tab):
        return {"ok": False, "error": "Pestaña no válida"}
    holder = lock_owner("rc:" + tab)
    if holder is not None and str(by or "") != "p" + holder:
        return {"ok": False, "error": "Pestaña bloqueada por " + _label(holder)}
    prof = str(prof or "")
    if prof and home_of(prof) is None:
        return {"ok": False, "error": "Ese perfil no existe"}
    info = _tmux(
        TMUX_SOCKET, "display-message", "-p", "-t", f"={tab}:", "#{pane_pid}\t#{pane_current_command}\t#{window_activity}", text=True
    )
    parts = info.stdout.strip().split("\t") if info.returncode == 0 else []
    if len(parts) < 3:
        return {"ok": False, "error": "Esa pestaña ya no existe"}
    if parts[1] == "herdr":
        return {"ok": False, "error": "En herdr se cambia el usuario de cada panel"}
    _tmux(TMUX_SOCKET, "set-option", "-t", f"={tab}:", "@rc_prof", "p" + prof)
    # A lock is its owner's: a new owner starts unlocked.
    if tab_locked(tab):
        _tmux(TMUX_SOCKET, "set-option", "-t", f"={tab}:", "-u", "@rc_lock")
        apply_tab_lock(tab)
    # The new owner's devices size the tab; everyone else's only watch it.
    clients = _tmux(TMUX_SOCKET, "list-clients", "-t", f"={tab}", "-F", "#{client_name}\t#{client_width}\t#{client_height}", text=True)
    owner_size = None
    for raw in (clients.stdout or "").splitlines():
        name, _, size = raw.partition("\t")
        seen = _tmux(TMUX_SOCKET, "show-options", "-sv", _client_key(name), text=True).stdout.strip()
        if not seen:
            continue
        if seen == "p" + prof:
            _tmux(TMUX_SOCKET, "refresh-client", "-t", name, "-f", "!ignore-size")
            owner_size = owner_size or size.split("\t")
        else:
            _tmux(TMUX_SOCKET, "refresh-client", "-t", name, "-f", "ignore-size")
    if owner_size and len(owner_size) == 2:
        _tmux(TMUX_SOCKET, "resize-window", "-t", f"={tab}:", "-x", owner_size[0], "-y", owner_size[1])
    try:
        shell_pid = int(parts[0])
    except ValueError:
        return {"ok": True, "restarted": False}

    def run(line: str) -> None:
        _tmux(TMUX_SOCKET, "send-keys", "-t", f"={tab}:", "-l", line)
        _tmux(TMUX_SOCKET, "send-keys", "-t", f"={tab}:", "Enter")

    screen = _tmux(TMUX_SOCKET, "capture-pane", "-p", "-t", f"={tab}:", text=True).stdout or ""
    working = bool(WORKING_RE.search("\n".join(screen.rstrip().splitlines()[-15:])))
    return {"ok": True, **_restart_cli(shell_pid, prof, working, run)}


# --- locks: only the owner types ---------------------------------------------------
# The owner of a herdr pane or a plain tab can lock it: then only their own
# devices and agents type there; everyone else (people and `rc prompt`) only
# watches. A tab: its other clients turn read-only (tmux). A herdr pane: herdr
# has one input per client, not per pane, so each page sees which of its
# panes is focused (herdr draws that frame in the accent color) and drops the
# keys meant for a locked one that is not its profile's (extra_keys.js).


def _locks_file() -> Path:
    from .profiles import base_dir

    return base_dir() / "herdr-locks.json"


def _load_locks() -> set[str]:
    try:
        data = json.loads(_locks_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {p for p in data if isinstance(p, str) and PANE_RE.match(p)} if isinstance(data, list) else set()


def _save_locks(locks: set[str]) -> None:
    path = _locks_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(locks)), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _drop_dead_locks(live: set[str]) -> None:
    locks = _load_locks()
    if locks - live:
        _save_locks(locks & live)


def pane_locked(pane: str) -> bool:
    return pane in _load_locks()


def tab_locked(tab: str) -> bool:
    from .history import TMUX_SOCKET, _tmux

    out = _tmux(TMUX_SOCKET, "show-options", "-t", f"={tab}:", "-qv", "@rc_lock", text=True)
    return out.returncode == 0 and out.stdout.strip() == "1"


def _tab_owner(tab: str) -> str | None:
    """The tab's owner profile id ("" the primary), None if the tab is gone."""
    from .history import TMUX_SOCKET, _tmux

    out = _tmux(TMUX_SOCKET, "show-options", "-t", f"={tab}:", "-v", "@rc_prof", text=True)
    if out.returncode != 0:
        return None
    raw = out.stdout.strip()
    return raw[1:] if raw.startswith("p") else ""


def _set_readonly(client: str, on: bool, ignore_size: bool) -> None:
    """tmux 3.8 sets read-only with refresh-client -f but only clears it with
    switch-client -r, which flips ignore-size too: put that one back after."""
    from .history import TMUX_SOCKET, _tmux

    listing = _tmux(TMUX_SOCKET, "list-clients", "-F", "#{client_name}\t#{client_flags}", text=True).stdout or ""
    for raw in listing.splitlines():
        name, _, flags = raw.partition("\t")
        if name == client:
            break
    else:
        return
    ro = "read-only" in flags.split(",")
    if on and not ro:
        _tmux(TMUX_SOCKET, "refresh-client", "-t", client, "-f", "read-only")
    elif not on and ro:
        _tmux(TMUX_SOCKET, "switch-client", "-c", client, "-r")
    _tmux(TMUX_SOCKET, "refresh-client", "-t", client, "-f", "ignore-size" if ignore_size else "!ignore-size")


def apply_tab_lock(tab: str) -> None:
    """Read-only for every client of the tab that is not its owner's, while locked."""
    from .history import TMUX_SOCKET, _tmux

    owner = _tab_owner(tab)
    if owner is None:
        return
    locked = tab_locked(tab)
    clients = _tmux(TMUX_SOCKET, "list-clients", "-t", f"={tab}", "-F", "#{client_name}", text=True)
    for name in (clients.stdout or "").split():
        seen = _tmux(TMUX_SOCKET, "show-options", "-sv", _client_key(name), text=True).stdout.strip()
        # A page that never said its profile is not the owner's.
        mine = seen == "p" + owner
        _set_readonly(name, locked and not mine, ignore_size=not mine)


def set_lock(kind: object, target: object, locked: object, by: object) -> dict:
    """Lock or unlock a herdr pane or a plain tab; only its owner may."""
    from .history import TAB_RE, TMUX_SOCKET, _tmux

    by = str(by or "")
    if not PROF_ARG_RE.match(by):
        return {"ok": False, "error": "Perfil no válido"}
    me = by[1:]
    on = locked is True
    if kind == "pane":
        if not isinstance(target, str) or not PANE_RE.match(target):
            return {"ok": False, "error": "Panel no válido"}
        owner = _load_owners().get(target, "")
        if owner != me:
            return {"ok": False, "error": "Solo " + _label(owner) + " puede bloquear este panel"}
        locks = _load_locks()
        locks = locks | {target} if on else locks - {target}
        _save_locks(locks)
        return {"ok": True, "locked": on}
    if kind == "tab":
        if not isinstance(target, str) or not TAB_RE.match(target):
            return {"ok": False, "error": "Pestaña no válida"}
        owner = _tab_owner(target)
        if owner is None:
            return {"ok": False, "error": "Esa pestaña ya no existe"}
        if owner != me:
            return {"ok": False, "error": "Solo " + _label(owner) + " puede bloquear esta pestaña"}
        if on:
            _tmux(TMUX_SOCKET, "set-option", "-t", f"={target}:", "@rc_lock", "1")
        else:
            _tmux(TMUX_SOCKET, "set-option", "-t", f"={target}:", "-u", "@rc_lock")
        apply_tab_lock(target)
        return {"ok": True, "locked": on}
    return {"ok": False, "error": "No se puede bloquear eso"}


def lock_owner(target: str) -> str | None:
    """Whose lock keeps others out of a pane (herdr id) or tab (rc:<name>); None if unlocked."""
    if PANE_RE.match(target):
        return _load_owners().get(target, "") if pane_locked(target) else None
    if target.startswith("rc:"):
        tab = target[3:]
        return _tab_owner(tab) if tab_locked(tab) else None
    return None


def _label(pid: str) -> str:
    from .agents import label_of

    return label_of(pid)
