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
    "level-lock-mode",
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
    "start-elders",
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
    "simulation": "simulation",
    "simulator-score-mode": "simulator-score-mode",
}

COMMANDS_FILE = os.environ.get("SIMUST_REMOTE_FILE", "remote_commands.json")
REMOTE_COMMAND_TTL_SEC = int(os.environ.get("SIMUST_REMOTE_COMMAND_TTL", "90"))
# Lab heartbeat publishes about every 5s. A closed SIMUST.exe must drop offline
# quickly; 20s covers one missed heartbeat without flickering a live session.
LAB_STALE_SEC = int(os.environ.get("SIMUST_LAB_STALE_SEC", "20"))
_OFFLINE_DROP_ACTIONS = {
    "start-realtime-playback",
    "join-realtime-field",
    "manual-coach/start",
    "manual-coach/cue",
    "manual-coach/clear",
    "set-visualization",
    "set-simulation",
    "simulator-score-mode",
    "cabinet-controls",
    "instagram-live",
}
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
    "cabinet-controls": 0,  # System off must beat in-flight Manual/Play
    "pause-realtime": 1,
    "manual-coach/stop": 1,
    "manual-coach/start": 2,
    "set-visualization": 3,
    "manual-coach/cue": 4,
    "manual-coach/clear": 4,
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


def _idle_playback() -> Dict[str, Any]:
    return {
        "state": "idle",
        "message": "Lab is offline",
        "paused": False,
        "processes_alive": False,
        "session_active": False,
        "fields": {"A": "idle", "B": "idle"},
    }


def _playback_looks_live(pb: Any) -> bool:
    if not isinstance(pb, dict):
        return False
    if pb.get("processes_alive") or pb.get("session_active"):
        return True
    state = str(pb.get("state") or "").strip().lower()
    return state in {
        "playing",
        "paused",
        "loading",
        "starting",
        "level_up",
        "level_card",
        "intro",
        "opening",
        "wait_per_video",
        "per_video_results",
        "playing_results",
        "playing_final",
        "final",
        "wait_final",
        "unknown",
    }


def _apply_offline(state: Dict[str, Any]) -> None:
    status = dict(state.get("status") or {})
    status["lab_online"] = False
    status["playback-status"] = _idle_playback()
    status.pop("operator_lock", None)
    status["offline_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    state["status"] = status
    kept = []
    for row in state.get("pending") or []:
        if not isinstance(row, dict):
            continue
        action = str(row.get("action") or "").strip().lstrip("/")
        if action in _OFFLINE_DROP_ACTIONS:
            continue
        kept.append(row)
    state["pending"] = kept


def mark_offline() -> None:
    """Lab PC closed or heartbeat lost. Remotes must see idle, not a ghost session."""
    with _LOCK:
        state = _load()
        _apply_offline(state)
        _save(state)


def _status_is_stale(status: Dict[str, Any]) -> bool:
    updated = status.get("updated_at") or ""
    if not updated:
        return not bool(status.get("lab_online"))
    try:
        stamp = time.strptime(str(updated)[:19], "%Y-%m-%dT%H:%M:%S")
        return (time.time() - time.mktime(stamp)) > LAB_STALE_SEC
    except (ValueError, OverflowError, OSError):
        return True


def set_status(status: Dict[str, Any]) -> None:
    incoming = dict(status or {})
    if incoming.get("lab_online") is False:
        mark_offline()
        return
    with _LOCK:
        state = _load()
        merged = dict(state.get("status") or {})
        # Explicit null clears exclusive Manual lock once lab reports inactive.
        if "operator_lock" in incoming and incoming.get("operator_lock") is None:
            incoming.pop("operator_lock", None)
            merged.pop("operator_lock", None)
        merged.update(incoming)
        merged["lab_online"] = True
        merged["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        merged.pop("offline_at", None)
        state["status"] = merged
        _save(state)


def _norm(value: Any) -> str:
    return str(value or "").strip()


def lock_owned_by(lock: Dict[str, Any], actor: str = "", device_id: str = "") -> bool:
    """True when this remote matches the operator lock (prefer unique device id)."""
    if not isinstance(lock, dict) or lock.get("kind") not in ("manual", "realtime"):
        return True
    lock_device = _norm(lock.get("device_id"))
    lock_actor = _norm(lock.get("actor"))
    device_id = _norm(device_id)
    actor = _norm(actor)
    # Unique Android/web install always wins ownership checks.
    if lock_device and device_id:
        return lock_device == device_id
    if lock_actor and actor:
        return lock_actor.lower() == actor.lower()
    # Incomplete lock — do not block the caller.
    return not lock_actor and not lock_device


def claim_manual_lock(actor: str, client: str = "", device_id: str = "") -> Dict[str, Any]:
    """Exclusive Manual coach ownership for remotes (Android / web)."""
    actor = _norm(actor)
    device_id = _norm(device_id)
    if not actor and not device_id:
        raise ValueError("Missing Manual lock actor/device")
    with _LOCK:
        state = _load()
        status = dict(state.get("status") or {})
        lock = status.get("operator_lock") if isinstance(status.get("operator_lock"), dict) else {}
        if lock.get("kind") == "manual" and not lock_owned_by(lock, actor, device_id):
            who = _norm(lock.get("actor")) or _norm(lock.get("client")) or "another device"
            raise PermissionError(
                f"Manual coach is controlled by {who}. "
                "Wait until they press Stop Manual."
            )
        status["operator_lock"] = {
            "kind": "manual",
            "actor": actor,
            "client": _norm(client),
            "device_id": device_id,
            "since": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "since_ts": time.time(),
        }
        state["status"] = status
        # Drop competing pending starts so Manual stays first-order.
        pending = []
        for row in state.get("pending") or []:
            if not isinstance(row, dict):
                continue
            action = str(row.get("action") or "")
            row_actor = _norm(row.get("actor"))
            row_device = _norm((row.get("payload") or {}).get("_device_id") if isinstance(row.get("payload"), dict) else "")
            same_owner = lock_owned_by(
                {"kind": "manual", "actor": actor, "device_id": device_id},
                row_actor,
                row_device,
            )
            if action == "manual-coach/start" and not same_owner:
                continue
            if action in ("start-realtime-playback", "join-realtime-field") and not same_owner:
                continue
            pending.append(row)
        state["pending"] = pending
        _save(state)
        return dict(status["operator_lock"])


def release_manual_lock(actor: str = "", device_id: str = "", *, force: bool = False) -> None:
    actor = _norm(actor)
    device_id = _norm(device_id)
    with _LOCK:
        state = _load()
        status = dict(state.get("status") or {})
        lock = status.get("operator_lock") if isinstance(status.get("operator_lock"), dict) else {}
        if lock.get("kind") != "manual":
            return
        if not force and not lock_owned_by(lock, actor, device_id):
            who = _norm(lock.get("actor")) or "another device"
            raise PermissionError(
                f"Manual coach is controlled by {who}. Only they can Stop Manual."
            )
        status.pop("operator_lock", None)
        status["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        state["status"] = status
        _save(state)


def _playback_is_live(status: Dict[str, Any]) -> bool:
    pb = status.get("playback-status") if isinstance(status.get("playback-status"), dict) else {}
    if pb.get("processes_alive") or pb.get("session_active"):
        return True
    state = str(pb.get("state") or "").strip().lower()
    return state in {
        "playing",
        "paused",
        "loading",
        "starting",
        "level_up",
        "level_card",
        "intro",
        "opening",
        "wait_per_video",
        "per_video_results",
        "playing_results",
        "playing_final",
        "final",
        "wait_final",
    }


def claim_realtime_lock(actor: str, client: str = "", device_id: str = "") -> Dict[str, Any]:
    """First remote Play owns the lab until that session stops."""
    actor = _norm(actor)
    device_id = _norm(device_id)
    if not actor and not device_id:
        raise ValueError("Missing Realtime lock actor/device")
    with _LOCK:
        state = _load()
        status = dict(state.get("status") or {})
        lock = status.get("operator_lock") if isinstance(status.get("operator_lock"), dict) else {}
        if lock.get("kind") == "manual" and not lock_owned_by(lock, actor, device_id):
            who = _norm(lock.get("actor")) or _norm(lock.get("client")) or "another device"
            raise PermissionError(
                f"Manual coach is controlled by {who}. Wait until they press Stop Manual."
            )
        if lock.get("kind") == "realtime" and not lock_owned_by(lock, actor, device_id):
            if _playback_is_live(status):
                who = _norm(lock.get("actor")) or _norm(lock.get("client")) or "another device"
                raise PermissionError(
                    f"Realtime Play is controlled by {who}. "
                    "Wait until that app presses Stop."
                )
            # Stale lock after Stop / force-close — take over cleanly.
            status.pop("operator_lock", None)
        status["operator_lock"] = {
            "kind": "realtime",
            "actor": actor,
            "client": _norm(client),
            "device_id": device_id,
            "since": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "since_ts": time.time(),
        }
        state["status"] = status
        pending = []
        for row in state.get("pending") or []:
            if not isinstance(row, dict):
                continue
            action = str(row.get("action") or "")
            row_actor = _norm(row.get("actor"))
            row_payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
            row_device = _norm(row_payload.get("_device_id") or row_payload.get("device_id"))
            same_owner = lock_owned_by(
                {"kind": "realtime", "actor": actor, "device_id": device_id},
                row_actor,
                row_device,
            )
            if action in ("start-realtime-playback", "join-realtime-field") and not same_owner:
                continue
            pending.append(row)
        state["pending"] = pending
        _save(state)
        return dict(status["operator_lock"])


def release_realtime_lock(actor: str = "", device_id: str = "", *, force: bool = False) -> None:
    actor = _norm(actor)
    device_id = _norm(device_id)
    with _LOCK:
        state = _load()
        status = dict(state.get("status") or {})
        lock = status.get("operator_lock") if isinstance(status.get("operator_lock"), dict) else {}
        if lock.get("kind") != "realtime":
            return
        if not force and not lock_owned_by(lock, actor, device_id):
            who = _norm(lock.get("actor")) or "another device"
            raise PermissionError(
                f"Realtime Play is controlled by {who}. Only they can Stop."
            )
        status.pop("operator_lock", None)
        status["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        state["status"] = status
        _save(state)


def realtime_lock_blocks(
    actor: str,
    action: str,
    device_id: str = "",
    payload: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Return an error when another operator app owns the live Realtime session."""
    actor = _norm(actor)
    device_id = _norm(device_id)
    action = str(action or "").strip().lstrip("/")
    payload = payload if isinstance(payload, dict) else {}
    # Emergency System off must still reach the lab.
    if action == "cabinet-controls" and payload.get("system_on") is False:
        return None
    status = get_status()
    lock = status.get("operator_lock") if isinstance(status.get("operator_lock"), dict) else {}
    if lock.get("kind") != "realtime":
        return None
    if not _playback_is_live(status) and action not in (
        "start-realtime-playback",
        "join-realtime-field",
    ):
        # Stale lock after the lab already stopped — do not block the next operator.
        if action in ("stop-realtime", "pause-realtime"):
            return None
    if lock_owned_by(lock, actor, device_id):
        return None
    if not _playback_is_live(status) and action in (
        "start-realtime-playback",
        "join-realtime-field",
        "stop-realtime",
    ):
        return None
    who = _norm(lock.get("actor")) or _norm(lock.get("client")) or "another device"
    return (
        f"Realtime Play is controlled by {who}. "
        "Only that app can change the test until it presses Stop."
    )


def manual_lock_blocks(actor: str, action: str, device_id: str = "") -> Optional[str]:
    """Return an error message when another operator owns Manual."""
    actor = _norm(actor)
    device_id = _norm(device_id)
    action = str(action or "").strip().lstrip("/")
    status = get_status()
    lock = status.get("operator_lock") if isinstance(status.get("operator_lock"), dict) else {}
    if lock.get("kind") != "manual":
        return None
    if lock_owned_by(lock, actor, device_id):
        return None
    owned = {
        "manual-coach/start",
        "manual-coach/cue",
        "manual-coach/clear",
        "manual-coach/stop",
        "set-visualization",
        "start-realtime-playback",
        "join-realtime-field",
        # pause/stop-realtime stay available so a stuck Manual lock cannot
        # freeze emergency Stop/Pause while Realtime Play is live.
        "cabinet-controls",
    }
    if action not in owned:
        return None
    who = _norm(lock.get("actor")) or "another device"
    return (
        f"Manual coach is controlled by {who}. "
        "Wait until they press Stop Manual before changing the lab."
    )


def get_status() -> Dict[str, Any]:
    with _LOCK:
        state = _load()
        status = dict(state.get("status") or {})
    if status.get("lab_online") is False or _status_is_stale(status):
        if status.get("lab_online") is not False or _playback_looks_live(status.get("playback-status")):
            mark_offline()
            with _LOCK:
                status = dict((_load().get("status") or {}))
        status["lab_online"] = False
        if _playback_looks_live(status.get("playback-status")):
            status["playback-status"] = _idle_playback()
        status.pop("operator_lock", None)
        return status
    # Ghost ownership after Stop / closed app: if nothing is live, free the next phone.
    lock = status.get("operator_lock") if isinstance(status.get("operator_lock"), dict) else {}
    if lock.get("kind") == "realtime" and not _playback_is_live(status):
        with _LOCK:
            state = _load()
            cur = dict(state.get("status") or {})
            cur_lock = cur.get("operator_lock") if isinstance(cur.get("operator_lock"), dict) else {}
            if cur_lock.get("kind") == "realtime" and not _playback_is_live(cur):
                cur.pop("operator_lock", None)
                cur["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                state["status"] = cur
                _save(state)
                status = cur
            else:
                status = cur
    return status
