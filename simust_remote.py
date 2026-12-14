"""Queue lab operator commands from the public Android / tablet UI."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

ALLOWED_ACTIONS = {
    "start-realtime-playback",
    "join-realtime-field",
    "stop-realtime",
    "pause-realtime",
    "set-simulation",
    "simulator-score-mode",
    "set-visualization",
    "lab-upsert-player",
    "unlock-level",
    "lock-level",
    "homography-capture",
    "homography-compute",
    "homography-save",
    "homography-reset",
    "homography-test",
    "goal-lines-capture",
    "goal-lines-save",
    "goal-lines-reset",
    "goal-lines-preview",
    "goal-lines-paint/save",
    "goal-lines-paint/clear",
    "goal-lines-sculpt/mesh",
    "goal-lines-sculpt/save",
    "goal-lines-sculpt/reload",
    "goal-lines-sculpt/clear",
    "lab-tools/run",
    "hip-zone-capture",
    "hip-zone-save",
    "hip-zone-reset",
    "sampling-capture",
    "sampling-live",
    "sampling-start",
    "sampling-stop",
    "instagram-live",
    "cabinet-controls",
    "manual-coach/start",
    "manual-coach/cue",
    "manual-coach/clear",
    "manual-coach/stop",
}

GET_STATUS_KEYS = {
    "playback-status": "playback-status",
    "realtime-results": "realtime-results",
    "results": "results",
    "homography": "homography",
    "goal_lines": "goal_lines",
    "hip_zone": "hip_zone",
    "sampling": "sampling",
    "cabinet-controls": "cabinet-controls",
    "manual-coach/status": "manual-coach/status",
    "manual-coach/layout": "manual-coach/layout",
}

COMMANDS_FILE = os.environ.get("SIMUST_REMOTE_FILE", "remote_commands.json")
REMOTE_COMMAND_TTL_SEC = int(os.environ.get("SIMUST_REMOTE_COMMAND_TTL", "90"))
# Long-poll wait for lab pull (Play/Stop should wake immediately on enqueue).
try:
    LONG_POLL_MAX_SEC = float(os.environ.get("SIMUST_REMOTE_LONG_POLL_SEC") or 25)
except (TypeError, ValueError):
    LONG_POLL_MAX_SEC = 25.0
_LOCK = threading.Lock()
_WAKE = threading.Event()

# Process Stop/Pause before Start. Manual start before Area A/B vis (start resets viz off).
_ACTION_PRIORITY = {
    "stop-realtime": 0,
    "pause-realtime": 1,
    "manual-coach/stop": 1,
    "manual-coach/start": 2,
    "set-visualization": 3,
    "manual-coach/cue": 4,
    "manual-coach/clear": 4,
    "cabinet-controls": 3,
    "join-realtime-field": 4,
    "start-realtime-playback": 5,
}


def _empty_state() -> Dict[str, Any]:
    return {"pending": [], "status": {"lab_online": False, "updated_at": ""}}


def _priority(action: str) -> int:
    return int(_ACTION_PRIORITY.get(str(action or "").strip(), 50))


def _sort_pending(pending: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    indexed = list(enumerate(pending or []))
    indexed.sort(key=lambda pair: (_priority(pair[1].get("action")), pair[0]))
    return [row for _i, row in indexed]


def _load() -> Dict[str, Any]:
    if not os.path.isfile(COMMANDS_FILE):
        return _empty_state()
    try:
        with open(COMMANDS_FILE, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            return _empty_state()
        data.setdefault("pending", [])
        data.setdefault("status", {})
        return data
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Could not read remote command file: %s", exc)
        return _empty_state()


def _save(state: Dict[str, Any]) -> None:
    tmp = COMMANDS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, ensure_ascii=False)
    os.replace(tmp, COMMANDS_FILE)


def _created_ts(item: Dict[str, Any]) -> Optional[float]:
    created = (item or {}).get("created_at") or ""
    try:
        return time.mktime(time.strptime(str(created)[:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, OverflowError, OSError, TypeError):
        return None


def _fresh_pending(pending: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    now = time.time()
    fresh = []
    for row in pending:
        if not isinstance(row, dict):
            continue
        created = _created_ts(row)
        if created is not None and (now - created) > REMOTE_COMMAND_TTL_SEC:
            continue
        fresh.append(row)
    return fresh


def enqueue(action: str, payload: Dict[str, Any], actor: str) -> Dict[str, Any]:
    action = (action or "").strip().lstrip("/")
    if action not in ALLOWED_ACTIONS:
        raise ValueError("Unsupported operator action")
    item = {
        "id": str(uuid.uuid4()),
        "action": action,
        "payload": payload or {},
        "actor": actor or "",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "created_ts": time.time(),
    }
    with _LOCK:
        state = _load()
        pending = _fresh_pending([row for row in state.get("pending") or [] if isinstance(row, dict)])
        pending.append(item)
        state["pending"] = pending[-50:]
        _save(state)
    # Wake any lab long-poll waiting on export-remote-commands.
    _WAKE.set()
    return item


def take_pending(limit: int = 20) -> List[Dict[str, Any]]:
    with _LOCK:
        state = _load()
        pending = _sort_pending(
            _fresh_pending([row for row in state.get("pending") or [] if isinstance(row, dict)])
        )
        taken = pending[: max(1, int(limit))] if pending else []
        state["pending"] = pending[len(taken) :]
        _save(state)
        if not state["pending"]:
            _WAKE.clear()
    return taken


def wait_take_pending(timeout_sec: float = 0.0, limit: int = 20) -> List[Dict[str, Any]]:
    """Return pending commands, waiting up to timeout_sec when the queue is empty.

    Used by the lab long-poll so Play/Stop from My SIMUST / Android arrive in
    tens of milliseconds after enqueue instead of waiting for the next 1s tick.
    """
    try:
        timeout_sec = float(timeout_sec or 0.0)
    except (TypeError, ValueError):
        timeout_sec = 0.0
    timeout_sec = max(0.0, min(float(LONG_POLL_MAX_SEC), timeout_sec))
    if timeout_sec <= 0:
        return take_pending(limit=limit)
    deadline = time.time() + timeout_sec
    while True:
        taken = take_pending(limit=limit)
        if taken:
            return taken
        remaining = deadline - time.time()
        if remaining <= 0:
            return []
        _WAKE.wait(timeout=remaining)


def peek_pending(limit: int = 20) -> List[Dict[str, Any]]:
    with _LOCK:
        state = _load()
        pending = _fresh_pending([row for row in state.get("pending") or [] if isinstance(row, dict)])
        if pending != (state.get("pending") or []):
            state["pending"] = pending
            _save(state)
    return pending[: max(1, int(limit))] if pending else []


def ack_ids(ids) -> int:
    drop = {item for item in (ids or []) if item}
    if not drop:
        return 0
    with _LOCK:
        state = _load()
        pending = _fresh_pending([row for row in state.get("pending") or [] if isinstance(row, dict)])
        kept = [row for row in pending if row.get("id") not in drop]
        state["pending"] = kept
        _save(state)
        return len(pending) - len(kept)


def set_status(status: Dict[str, Any]) -> None:
    with _LOCK:
        state = _load()
        merged = dict(state.get("status") or {})
        merged.update(status or {})
        merged["lab_online"] = True
        merged["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        state["status"] = merged
        _save(state)


def get_status() -> Dict[str, Any]:
    with _LOCK:
        status = dict((_load().get("status") or {}))
    updated = status.get("updated_at") or ""
    if updated:
        try:
            stamp = time.strptime(updated[:19], "%Y-%m-%dT%H:%M:%S")
            # Lab heartbeat / status push stops when the training PC or uvicorn dies.
            # Keep this short so Android/web clear "RUNNING" blink promptly.
            if time.time() - time.mktime(stamp) > 20:
                status["lab_online"] = False
        except (ValueError, OverflowError, OSError):
            pass
    return status
