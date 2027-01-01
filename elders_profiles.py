"""Elders (DO) profiles, search, and session trends."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

_LOCK = threading.Lock()
ELDER_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def data_dir() -> str:
    override = os.environ.get("SIMUST_ELDERS_DATA_DIR", "").strip()
    if override:
        root = override
    elif os.name == "nt":
        root = r"C:\Users\siama\Documents\elders_profiles"
    else:
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "elders_profiles")
    os.makedirs(root, exist_ok=True)
    return root


def _index_path() -> str:
    return os.path.join(data_dir(), "elders.json")


def _sessions_path(elder_id: str) -> str:
    folder = os.path.join(data_dir(), elder_id)
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, "sessions.json")


def _read_json(path: str, fallback):
    if not os.path.isfile(path):
        return fallback
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data
    except (OSError, json.JSONDecodeError):
        return fallback


def _write_json(path: str, payload) -> None:
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
    os.replace(tmp, path)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_elders() -> Dict[str, dict]:
    data = _read_json(_index_path(), {})
    return data if isinstance(data, dict) else {}


def save_elders(elders: Dict[str, dict]) -> None:
    _write_json(_index_path(), elders)


def public_elder(rec: dict) -> dict:
    return {
        "id": rec.get("id"),
        "name": rec.get("name"),
        "surname": rec.get("surname"),
        "age": rec.get("age"),
        "notes": rec.get("notes") or "",
        "created": rec.get("created"),
        "sessions": int(rec.get("sessions") or 0),
        "last_activity": rec.get("last_activity") or "",
        "last_session": rec.get("last_session") or "",
    }


def register_elder(payload: dict) -> dict:
    elder_id = str(payload.get("id") or "").strip()
    name = str(payload.get("name") or "").strip()
    surname = str(payload.get("surname") or "").strip()
    age = str(payload.get("age") or "").strip()
    notes = str(payload.get("notes") or "").strip()
    if not ELDER_ID_RE.match(elder_id):
        raise ValueError("Elder id may only contain letters, numbers, dot, underscore, or hyphen")
    if not name or not surname:
        raise ValueError("Name and surname are required")
    try:
        years = int(float(age))
    except (TypeError, ValueError):
        raise ValueError("A valid age is required")
    if years < 50 or years > 120:
        raise ValueError("Elder age must be between 50 and 120")
    with _LOCK:
        elders = load_elders()
        if elder_id in elders:
            raise ValueError("This elder id is already registered")
        rec = {
            "id": elder_id,
            "name": name,
            "surname": surname,
            "age": years,
            "notes": notes,
            "created": _now(),
            "sessions": 0,
            "last_activity": "",
            "last_session": "",
        }
        elders[elder_id] = rec
        save_elders(elders)
    return public_elder(rec)


def search_elders(query: str = "") -> List[dict]:
    needle = str(query or "").strip().lower()
    rows = []
    for rec in load_elders().values():
        blob = " ".join(
            str(rec.get(key) or "") for key in ("id", "name", "surname", "notes")
        ).lower()
        if needle and needle not in blob:
            continue
        rows.append(public_elder(rec))
    rows.sort(key=lambda item: (str(item.get("surname") or ""), str(item.get("name") or "")))
    return rows


def get_elder(elder_id: str) -> Optional[dict]:
    rec = load_elders().get(str(elder_id or "").strip())
    return public_elder(rec) if rec else None


def load_sessions(elder_id: str) -> List[dict]:
    rows = _read_json(_sessions_path(elder_id), [])
    return rows if isinstance(rows, list) else []


def _activity_bucket(label: str) -> str:
    text = str(label or "").upper()
    if "SIT" in text:
        return "sit"
    if "BEND" in text:
        return "bend"
    if "STAND" in text:
        return "stand"
    return "other"


def record_sample(elder_id: str, screens: dict, direction: bool = False) -> dict:
    elder_id = str(elder_id or "").strip()
    if not get_elder(elder_id):
        raise ValueError("Elder not found")
    labels = []
    for sid, rec in (screens or {}).items():
        pose = str((rec or {}).get("pose") or (rec or {}).get("activity") or "").strip()
        if pose:
            labels.append(pose.upper())
    activity = labels[0] if labels else ""
    sample = {
        "at": _now(),
        "ts": time.time(),
        "activity": activity,
        "screens": {
            str(sid): {
                "pose": str((rec or {}).get("pose") or ""),
                "person": bool((rec or {}).get("person")),
            }
            for sid, rec in (screens or {}).items()
        },
        "direction": bool(direction),
    }
    with _LOCK:
        sessions = load_sessions(elder_id)
        open_session = sessions[-1] if sessions and not sessions[-1].get("ended") else None
        if open_session is None:
            open_session = {
                "id": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
                "started": sample["at"],
                "ended": "",
                "samples": [],
                "stand": 0,
                "sit": 0,
                "bend": 0,
                "direction": bool(direction),
            }
            sessions.append(open_session)
        last = (open_session.get("samples") or [])[-1] if open_session.get("samples") else None
        if last and last.get("activity") == activity and activity:
            return session_summary(elder_id, open_session)
        if activity:
            open_session.setdefault("samples", []).append(sample)
            bucket = _activity_bucket(activity)
            if bucket in ("stand", "sit", "bend"):
                open_session[bucket] = int(open_session.get(bucket) or 0) + 1
            open_session["direction"] = bool(direction) or bool(open_session.get("direction"))
        _write_json(_sessions_path(elder_id), sessions)
        elders = load_elders()
        rec = elders.get(elder_id) or {}
        rec["sessions"] = len(sessions)
        rec["last_activity"] = activity or rec.get("last_activity") or ""
        rec["last_session"] = open_session.get("started") or ""
        elders[elder_id] = rec
        save_elders(elders)
    return session_summary(elder_id, open_session)


def end_session(elder_id: str) -> Optional[dict]:
    elder_id = str(elder_id or "").strip()
    with _LOCK:
        sessions = load_sessions(elder_id)
        if not sessions or sessions[-1].get("ended"):
            return None
        sessions[-1]["ended"] = _now()
        _write_json(_sessions_path(elder_id), sessions)
        return session_summary(elder_id, sessions[-1])


def session_summary(elder_id: str, session: dict) -> dict:
    samples = session.get("samples") or []
    return {
        "elder_id": elder_id,
        "id": session.get("id"),
        "started": session.get("started"),
        "ended": session.get("ended") or "",
        "samples": len(samples),
        "stand": int(session.get("stand") or 0),
        "sit": int(session.get("sit") or 0),
        "bend": int(session.get("bend") or 0),
        "direction": bool(session.get("direction")),
        "last_activity": (samples[-1].get("activity") if samples else "") or "",
    }


def elder_profile(elder_id: str) -> Optional[dict]:
    elder = get_elder(elder_id)
    if not elder:
        return None
    sessions = [session_summary(elder_id, row) for row in load_sessions(elder_id)]
    trend = [
        {
            "label": str(row.get("started") or "")[:16].replace("T", " "),
            "stand": row["stand"],
            "sit": row["sit"],
            "bend": row["bend"],
            "samples": row["samples"],
        }
        for row in sessions
    ]
    totals = {
        "sessions": len(sessions),
        "stand": sum(row["stand"] for row in sessions),
        "sit": sum(row["sit"] for row in sessions),
        "bend": sum(row["bend"] for row in sessions),
    }
    return {"elder": elder, "sessions": sessions, "trend": trend, "totals": totals}
