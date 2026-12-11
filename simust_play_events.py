"""Realtime play / level-up event log for diagnosis.

Writes JSONL under the smart-player data folder so operators can see why a
Sim Mode 2 session stopped, failed to unlock, or did not continue.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

_LOCK = threading.Lock()
_ACTIVE: Dict[str, Any] = {
    "session_id": "",
    "started_at": 0.0,
    "players": {},
    "sim_mode": None,
    "fields": {},
}

# Prefer the live player data folder; fall back next to the repo.
_PLAYER_DIR = os.environ.get(
    "SIMUST_PLAYER_DIRECTORY",
    r"C:\Users\siama\Documents\simust_player",
)
EVENTS_ROOT = os.path.join(_PLAYER_DIR, "play_events")


def _ensure_dirs() -> None:
    os.makedirs(EVENTS_ROOT, exist_ok=True)
    os.makedirs(os.path.join(EVENTS_ROOT, "players"), exist_ok=True)


def active_session_id() -> str:
    with _LOCK:
        return str(_ACTIVE.get("session_id") or "")


def begin_session(
    *,
    players: Optional[Dict[str, Any]] = None,
    sim_mode: Any = None,
    simulation_fields: Optional[Dict[str, Any]] = None,
    admin_test: bool = False,
    source: str = "start",
    extra: Optional[Dict[str, Any]] = None,
) -> str:
    """Start a new play session id and log play_start."""
    session_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:8]
    with _LOCK:
        _ACTIVE["session_id"] = session_id
        _ACTIVE["started_at"] = time.time()
        _ACTIVE["players"] = dict(players or {})
        _ACTIVE["sim_mode"] = sim_mode
        _ACTIVE["fields"] = dict(simulation_fields or {})
        _ACTIVE["admin_test"] = bool(admin_test)
        _ACTIVE["source"] = str(source or "start")
    emit(
        "play_start",
        severity="info",
        players=players or {},
        sim_mode=sim_mode,
        simulation_fields=simulation_fields or {},
        admin_test=bool(admin_test),
        source=source,
        **(extra or {}),
    )
    return session_id


def end_session(
    *,
    reason: str = "stop",
    abort: bool = False,
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    """Log play_stop / play_abort and clear the active session."""
    with _LOCK:
        session_id = str(_ACTIVE.get("session_id") or "")
        started = float(_ACTIVE.get("started_at") or 0.0)
        players = dict(_ACTIVE.get("players") or {})
        sim_mode = _ACTIVE.get("sim_mode")
    elapsed = (time.time() - started) if started else None
    emit(
        "play_abort" if abort else "play_stop",
        severity="warning" if abort else "info",
        reason=reason,
        abort=bool(abort),
        elapsed_sec=round(elapsed, 2) if elapsed is not None else None,
        players=players,
        sim_mode=sim_mode,
        session_id=session_id or None,
        **(extra or {}),
    )
    with _LOCK:
        _ACTIVE["session_id"] = ""
        _ACTIVE["started_at"] = 0.0
        _ACTIVE["players"] = {}


def emit(event: str, *, severity: str = "info", player_id: str = "", **detail: Any) -> Dict[str, Any]:
    """Append one structured event to the day log and optional player log."""
    with _LOCK:
        session_id = str(_ACTIVE.get("session_id") or detail.get("session_id") or "")
    row: Dict[str, Any] = {
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
        "epoch": round(time.time(), 3),
        "session_id": session_id,
        "event": str(event or "").strip() or "unknown",
        "severity": str(severity or "info"),
    }
    if player_id:
        row["player_id"] = str(player_id).strip()
    for key, value in (detail or {}).items():
        if key in ("session_id", "event", "severity", "player_id"):
            continue
        if value is None:
            continue
        row[str(key)] = value
    try:
        _ensure_dirs()
        day = datetime.now().strftime("%Y%m%d")
        day_path = os.path.join(EVENTS_ROOT, f"{day}.jsonl")
        line = json.dumps(row, ensure_ascii=False, default=str) + "\n"
        with _LOCK:
            with open(day_path, "a", encoding="utf-8") as handle:
                handle.write(line)
            pid = str(row.get("player_id") or "").strip()
            if pid and all(ch.isalnum() or ch in "._-" for ch in pid):
                player_path = os.path.join(EVENTS_ROOT, "players", f"{pid}.jsonl")
                with open(player_path, "a", encoding="utf-8") as handle:
                    handle.write(line)
    except Exception:
        pass
    return row


def progress_snapshot(progress: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Compact progress fields for the log."""
    progress = progress or {}
    unlocked = list(progress.get("unlocked_levels") or [])
    playlists = list(progress.get("unlocked_playlists") or [])
    return {
        "current_level": progress.get("current_level"),
        "current_playlist": progress.get("current_playlist"),
        "unlocked_levels": unlocked[-12:],
        "unlocked_levels_count": len(unlocked),
        "unlocked_playlists": playlists,
        "completed_levels_count": len(progress.get("completed_levels") or []),
        "passed_playlists": list(progress.get("passed_playlists") or [])[-8:],
    }


def recent(
    *,
    player_id: str = "",
    limit: int = 200,
    event: str = "",
    session_id: str = "",
) -> List[Dict[str, Any]]:
    """Return newest matching events (from player file or recent day files)."""
    limit = max(1, min(int(limit or 200), 2000))
    rows: List[Dict[str, Any]] = []
    try:
        _ensure_dirs()
        paths: List[str] = []
        pid = str(player_id or "").strip()
        if pid:
            paths.append(os.path.join(EVENTS_ROOT, "players", f"{pid}.jsonl"))
        else:
            names = sorted(
                (name for name in os.listdir(EVENTS_ROOT) if name.endswith(".jsonl")),
                reverse=True,
            )
            for name in names[:5]:
                paths.append(os.path.join(EVENTS_ROOT, name))
        want_event = str(event or "").strip()
        want_session = str(session_id or "").strip()
        for path in paths:
            if not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    lines = handle.readlines()
            except OSError:
                continue
            for line in reversed(lines):
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                if want_event and str(row.get("event") or "") != want_event:
                    continue
                if want_session and str(row.get("session_id") or "") != want_session:
                    continue
                if pid and str(row.get("player_id") or "") not in ("", pid):
                    # day files include other players; player file is already scoped
                    if "players" not in path.replace("\\", "/"):
                        continue
                rows.append(row)
                if len(rows) >= limit:
                    return rows
    except Exception:
        return rows
    return rows
