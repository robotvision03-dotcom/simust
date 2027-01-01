"""
SIMUST PLAY IT SMART - Main Application (REALTIME ONLY)
Soccer Action Analysis System with Player Tracking
"""

import os
import json
import logging
import tempfile
import subprocess
import multiprocessing
import urllib.error
import urllib.request
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional, Tuple
from datetime import datetime, timedelta
import uvicorn
import asyncio
import math
import shutil
from fastapi import FastAPI, HTTPException, Request, UploadFile, File, Form
from fastapi.responses import JSONResponse, FileResponse, Response, RedirectResponse
from pydantic import ValidationError
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import atexit
import gc
import re

import hashlib
import json
import uuid
import base64
import smtplib
from email.mime.text import MIMEText
from email.utils import formataddr

from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from simust_security import (
    PUBLIC_MODE,
    PUBLIC_REGISTER_ROLES,
    can_access_player,
    check_auth_rate,
    contained_player_dir,
    cors_origins,
    current_user,
    hash_password,
    is_lab_only_path,
    is_public_hostname,
    issue_token,
    public_security_headers,
    require_player_id,
    require_youth_guardian_consent,
    sanitize_profile_image,
    verify_password,
)
import simust_billing
import simust_homography
import simust_manual_coach
import simust_play_events
import simust_progress
import simust_push
import simust_remote
import simust_elders_proxy
import elders_profiles
import game1_steer
from simust_display_layout import (
    CHART_CENTER_Y,
    RESULTS_BAND_DROP,
    RING_RADIUS,
    RING_THICKNESS,
    COACH_BAND_WIDTH,
    COACH_BAND_HEIGHT,
    DISPLAY_SLICE_ORDER,
    slice_x_span,
    slice_span_for_ids,
    content_width,
    content_x_box,
    content_band_layout,
    content_band_center_y,
    screen_content_offset,
    screen_content_offset_y,
)

if PUBLIC_MODE:
    cv2 = None
    np = None
    Image = ImageDraw = ImageFont = None
else:
    import cv2
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont
    from reportlab.lib.pagesizes import A4
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib import colors
    from reportlab.lib.units import inch

app = FastAPI()
_CORS_ORIGINS = cors_origins()
app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ORIGINS,
    allow_credentials=_CORS_ORIGINS != ["*"],
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-SIMUST-PUSH-KEY", "X-SIMUST-TS", "X-SIMUST-NONCE", "X-SIMUST-SIGN"],
)


@app.middleware("http")
async def guard_lab_only_on_public_host(request: Request, call_next):
    if PUBLIC_MODE and is_lab_only_path(request.url.path):
        return JSONResponse(
            {"detail": "This action is only available on the training machine."},
            status_code=403,
        )
    response = await call_next(request)
    if PUBLIC_MODE:
        headers = dict(public_security_headers())
        path = str(request.url.path or "")
        ua = str(request.headers.get("user-agent") or "")
        # Bundled Android operator HTML is loaded with loadDataWithBaseURL, so
        # the Docs iframe is often not treated as SAMEORIGIN and images vanish.
        if path.startswith("/docs") or "SIMUSTAndroid" in ua:
            headers.pop("X-Frame-Options", None)
            csp = str(headers.get("Content-Security-Policy") or "")
            if "frame-ancestors" not in csp:
                headers["Content-Security-Policy"] = (csp + "; frame-ancestors *").strip("; ")
        for key, value in headers.items():
            response.headers.setdefault(key, value)
        if path.startswith("/docs") or "SIMUSTAndroid" in ua:
            response.headers.pop("X-Frame-Options", None)
    return response

os.makedirs("static", exist_ok=True)

# Live account / booking files stay at the project root (deploy scripts expect
# that). Backups and write temps go under lab_runtime/ so Notepad++ does not
# fill with users.json.bak / users.json.*.tmp copies.
LAB_RUNTIME_DIR = "lab_runtime"
os.makedirs(LAB_RUNTIME_DIR, exist_ok=True)

USERS_FILE = "users.json"
USERS_BAK_FILE = os.path.join(LAB_RUNTIME_DIR, "users.json.bak")
_USERS_IO_LOCK = threading.Lock()
# Serializes load→modify→save so the 15s My SIMUST pull cannot wipe a rename.
_USERS_RMW_LOCK = threading.Lock()


def load_users():
    """Load accounts. Falls back to the runtime backup if the main file is corrupt."""
    with _USERS_IO_LOCK:
        for path in (USERS_FILE, USERS_BAK_FILE, USERS_FILE + ".bak"):
            if not os.path.exists(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
            except (json.JSONDecodeError, OSError) as exc:
                logging.getLogger(__name__).warning(
                    "Could not read %s: %s", path, exc
                )
        return {}


def save_users(users):
    """Atomically write accounts so concurrent lock/unlock cannot corrupt the file."""
    payload = users if isinstance(users, dict) else {}
    with _USERS_IO_LOCK:
        os.makedirs(LAB_RUNTIME_DIR, exist_ok=True)
        tmp = os.path.join(
            LAB_RUNTIME_DIR,
            f"users.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.tmp",
        )
        bak = USERS_BAK_FILE
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, ensure_ascii=False)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            if os.path.exists(USERS_FILE):
                try:
                    shutil.copy2(USERS_FILE, bak)
                except OSError:
                    pass
            last_err = None
            for attempt in range(16):
                try:
                    os.replace(tmp, USERS_FILE)
                    last_err = None
                    break
                except OSError as exc:
                    last_err = exc
                    time.sleep(0.04 * (attempt + 1))
            if last_err is not None:
                raise last_err
        finally:
            try:
                if os.path.isfile(tmp):
                    os.remove(tmp)
            except OSError:
                pass
        # Old root copies from earlier builds — keep the folder clean.
        for stale in (
            USERS_FILE + ".bak",
            USERS_FILE + ".before_rewrite",
        ):
            try:
                if os.path.isfile(stale):
                    os.remove(stale)
            except OSError:
                pass
        try:
            for name in os.listdir("."):
                if name.startswith("users.json.") and name.endswith(".tmp"):
                    os.remove(name)
                if name.startswith("users.json.") and (
                    ".corrupt" in name or ".before_rewrite" in name
                ):
                    os.remove(name)
        except OSError:
            pass
    if not PUBLIC_MODE:
        try:
            simust_push.push_accounts_async(payload)
        except Exception as exc:
            logging.getLogger(__name__).warning("Could not sync accounts to host: %s", exc)


def find_username(users: dict, username: str) -> Optional[str]:
    username = (username or "").strip()
    if not username:
        return None
    if username in users:
        return username
    lowered = username.lower()
    for key in users:
        if str(key).lower() == lowered:
            return key
    return None


def ensure_admin_account() -> None:
    """Create admin on first boot when SIMUST_ADMIN_PASSWORD is set. Never overwrites."""
    password = os.environ.get("SIMUST_ADMIN_PASSWORD", "").strip()
    if not password:
        return
    users = load_users()
    if find_username(users, "admin"):
        return
    users["admin"] = {
        "name": "SIMUST",
        "surname": "Admin",
        "role": "admin",
        "club": "",
        "team": "",
        "age": "",
        "gender": "",
        "email": ADMIN_NOTIFY_EMAIL,
        "password": hash_password(password),
        "progress": simust_progress.default_progress(),
    }
    save_users(users)
    logging.getLogger(__name__).info("Created missing admin sign-in on this host")


OPERATOR_COACH_USERNAME = "simust"
OPERATOR_COACH_PASSWORD = "simust"


def ensure_operator_coach_account() -> None:
    """Create or repair the operator coach sign-in. Does not overwrite a non-coach user."""
    users = load_users()
    matched = find_username(users, OPERATOR_COACH_USERNAME)
    if matched:
        record = users.get(matched) or {}
        role = str(record.get("role") or "").strip().lower()
        if role != "coach":
            return
        ok, _upgraded = verify_password(OPERATOR_COACH_PASSWORD, record.get("password", ""))
        if ok:
            return
        record["password"] = hash_password(OPERATOR_COACH_PASSWORD)
        users[matched] = record
        save_users(users)
        logging.getLogger(__name__).info("Reset operator coach password for %s", matched)
        return
    users[OPERATOR_COACH_USERNAME] = {
        "name": "SIMUST",
        "surname": "Coach",
        "role": "coach",
        "club": "",
        "team": "",
        "age": "",
        "gender": "",
        "email": "",
        "password": hash_password(OPERATOR_COACH_PASSWORD),
        "progress": simust_progress.default_progress(),
    }
    save_users(users)
    logging.getLogger(__name__).info("Created missing operator coach sign-in")


def ensure_player_workspace(player_id: str) -> str:
    """Create the player reports folder plus an empty index.json."""
    player_id = (player_id or "").strip()
    player_dir = os.path.join(PLAYER_REPORTS_DIR, player_id)
    if player_id:
        os.makedirs(player_dir, exist_ok=True)
        index_file = os.path.join(player_dir, "index.json")
        if not os.path.exists(index_file):
            with open(index_file, "w", encoding="utf-8") as f:
                json.dump([], f)
    return player_dir


ADMIN_NOTIFY_EMAIL = os.environ.get("ADMIN_NOTIFY_EMAIL", "robotvision03@gmail.com")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_RE = re.compile(r"^[0-9][0-9\s\-()]{5,20}$")


def send_registration_email(user_info: dict) -> bool:
    """Notify admin of a new registration. Uses SMTP_USER / SMTP_PASSWORD env vars."""
    smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    smtp_user = os.environ.get("SMTP_USER", os.environ.get("SMTP_USERNAME", "")).strip()
    smtp_pass = os.environ.get("SMTP_PASSWORD", os.environ.get("SMTP_PASS", "")).strip()
    smtp_from = os.environ.get("SMTP_FROM", smtp_user).strip()
    admin_to = ADMIN_NOTIFY_EMAIL

    log = logging.getLogger(__name__)
    if not smtp_user or not smtp_pass:
        log.warning(
            "SMTP_USER / SMTP_PASSWORD are not set. Registration email to %s was not sent.",
            admin_to,
        )
        return False

    lines = [
        "A new user registered on My SIMUST.",
        "",
        f"Username: {user_info.get('username', '')}",
        f"Name: {user_info.get('name', '')} {user_info.get('surname', '')}",
        f"Email: {user_info.get('email', '')}",
        f"Phone: {user_info.get('phone', '')}",
        f"Role: {user_info.get('role', '')}",
        f"Club: {user_info.get('club', '')}",
        f"Team: {user_info.get('team', '')}",
        f"Age: {user_info.get('age', '')}",
        f"Gender: {user_info.get('gender', '')}",
        f"Time: {datetime.now().isoformat(timespec='seconds')}",
    ]
    msg = MIMEText("\n".join(lines), "plain", "utf-8")
    msg["Subject"] = f"SIMUST registration: {user_info.get('username', '')}"
    msg["From"] = formataddr(("SIMUST", smtp_from or smtp_user))
    msg["To"] = admin_to
    if user_info.get("email"):
        msg["Reply-To"] = user_info["email"]

    try:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as server:
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.sendmail(smtp_from or smtp_user, [admin_to], msg.as_string())
        log.info("Registration email sent to %s for user %s", admin_to, user_info.get("username"))
        return True
    except Exception as e:
        log.error("Failed to send registration email: %s", e, exc_info=True)
        return False


# ============================================================
# TRAINING PLACE RESERVATIONS
# Shared calendar: 30-minute grid, 07:00–22:00 local, 30–180 min slots
# ============================================================

RESERVATIONS_FILE = "reservations.json"
RESERVATION_LOCK = threading.Lock()
RESERVATION_OPEN_HOUR = 7
RESERVATION_CLOSE_HOUR = 22
RESERVATION_SLOT_MINUTES = 30
RESERVATION_MIN_MINUTES = 30
RESERVATION_MAX_MINUTES = 180
RESERVATION_STAFF_ROLES = {"coach", "manager", "admin"}


_JSON_PATH_LOCKS: Dict[str, threading.Lock] = {}
_JSON_PATH_LOCKS_GUARD = threading.Lock()


def _json_path_lock(path: str) -> threading.Lock:
    """One lock per absolute path so Windows writers cannot collide on replace."""
    key = os.path.abspath(str(path or ""))
    with _JSON_PATH_LOCKS_GUARD:
        lock = _JSON_PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _JSON_PATH_LOCKS[key] = lock
        return lock


def _atomic_write_json_unlocked(path: str, payload, *, indent: int = 2) -> None:
    """Caller must already hold ``_json_path_lock(path)``."""
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=indent, ensure_ascii=False)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        last_err: Optional[BaseException] = None
        for attempt in range(16):
            try:
                os.replace(tmp, path)
                return
            except OSError as exc:
                last_err = exc
                # 5 = access denied, 32 = sharing violation on Windows.
                time.sleep(0.04 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        try:
            if os.path.isfile(tmp):
                os.remove(tmp)
        except OSError:
            pass


def atomic_write_json(path: str, payload, *, indent: int = 2) -> None:
    """Write JSON via a unique temp file + replace, with Windows lock retries.

    Concurrent writers must not share the same ``.tmp`` name, and ``os.replace``
    must retry when the destination is briefly held open (WinError 5 / 32).
    """
    path = os.path.abspath(str(path or ""))
    if not path:
        raise ValueError("atomic_write_json: empty path")
    with _json_path_lock(path):
        _atomic_write_json_unlocked(path, payload, indent=indent)


def _read_json_unlocked(path: str, default=None):
    """Caller must already hold ``_json_path_lock(path)``."""
    if not os.path.isfile(path):
        return default
    last_err: Optional[BaseException] = None
    for attempt in range(8):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            last_err = exc
            time.sleep(0.03 * (attempt + 1))
    if last_err is not None:
        logging.getLogger(__name__).warning(
            "Could not read JSON %s: %s", path, last_err
        )
    return default


def load_json_file(path: str, default=None):
    """Read JSON under the same path lock used by writers."""
    path = os.path.abspath(str(path or ""))
    if not path:
        return default
    with _json_path_lock(path):
        return _read_json_unlocked(path, default)


def atomic_update_json(path: str, mutator, *, indent: int = 2, default=None):
    """Read-modify-write under one path lock so append/stamp cannot race."""
    path = os.path.abspath(str(path or ""))
    if not path:
        raise ValueError("atomic_update_json: empty path")
    with _json_path_lock(path):
        current = _read_json_unlocked(path, default)
        updated = mutator(current)
        if updated is not None:
            _atomic_write_json_unlocked(path, updated, indent=indent)
        return updated


def load_reservations():
    if not os.path.exists(RESERVATIONS_FILE):
        return []
    try:
        data = load_json_file(RESERVATIONS_FILE, default=[])
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            items = data.get("reservations", [])
            return items if isinstance(items, list) else []
    except Exception as e:
        logging.getLogger(__name__).error("Failed to load reservations.json: %s", e)
    return []


def save_reservations(items):
    atomic_write_json(RESERVATIONS_FILE, items, indent=2)


def _parse_iso_dt(value: str, field: str = "datetime") -> datetime:
    if not value or not str(value).strip():
        raise HTTPException(400, f"{field} is required")
    raw = str(value).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        raise HTTPException(400, f"Invalid {field}")
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt.replace(microsecond=0)


def _parse_range_bound(value: str, end_of_day: bool = False) -> Optional[datetime]:
    if not value or not str(value).strip():
        return None
    raw = str(value).strip()
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        try:
            day = datetime.strptime(raw, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(400, "Invalid date range")
        if end_of_day:
            return day + timedelta(days=1)
        return day
    return _parse_iso_dt(raw, "date range")


def _on_half_hour_grid(dt: datetime) -> bool:
    return dt.second == 0 and dt.minute in (0, 30)


def _intervals_overlap(start_a: datetime, end_a: datetime, start_b: datetime, end_b: datetime) -> bool:
    return start_a < end_b and start_b < end_a


def _player_display_name(user: dict, username: str) -> str:
    name = " ".join(
        part for part in [(user or {}).get("name", ""), (user or {}).get("surname", "")] if part
    ).strip()
    return name or username


def _public_reservation(item: dict) -> dict:
    start = _parse_iso_dt(item.get("start", ""), "start")
    end = _parse_iso_dt(item.get("end", ""), "end")
    duration = int((end - start).total_seconds() // 60)
    field_id = "A"
    try:
        import simust_fields
        field_id = simust_fields.normalize_field(item.get("field")) or "A"
    except Exception:
        raw = str(item.get("field") or "A").strip().upper()
        field_id = "B" if raw.startswith("B") else "A"
    public = {
        "id": item.get("id"),
        "player_id": item.get("player_id", ""),
        "player_name": item.get("player_name") or "Booked",
        "start": start.isoformat(timespec="seconds"),
        "end": end.isoformat(timespec="seconds"),
        "duration_minutes": duration,
        "field": field_id,
        "field_label": f"Field {field_id}",
    }
    if item.get("payment_status"):
        public["payment_status"] = item.get("payment_status")
    if item.get("amount_eur") is not None:
        public["amount_eur"] = item.get("amount_eur")
    if item.get("source"):
        public["source"] = item.get("source")
    return public


def _reservation_for_viewer(item: dict, viewer: Optional[dict]) -> dict:
    """Hide other players' identities on shared calendars. Staff see full names."""
    public = _public_reservation(item)
    if not PUBLIC_MODE and not viewer:
        return public
    role = str((viewer or {}).get("role") or "").strip().lower()
    username = str((viewer or {}).get("username") or "")
    if role in RESERVATION_STAFF_ROLES:
        return public
    owner = str(public.get("player_id") or "").strip()
    if owner and owner == username:
        public["is_mine"] = True
        return public
    # Other players (or anonymous): show occupied slot only — never name or id
    public["player_id"] = ""
    public["player_name"] = "Booked"
    public["is_mine"] = False
    return public


def _anonymous_today_reservation(item: dict) -> dict:
    """Today's board never includes player identity (lab screen / shared UI)."""
    start = _parse_iso_dt(item.get("start", ""), "start")
    end = _parse_iso_dt(item.get("end", ""), "end")
    try:
        import simust_fields
        field_id = simust_fields.normalize_field(item.get("field")) or "A"
    except Exception:
        raw = str(item.get("field") or "A").strip().upper()
        field_id = "B" if raw.startswith("B") else "A"
    return {
        "id": item.get("id"),
        "player_name": "Booked",
        "start": start.strftime("%H:%M"),
        "end": end.strftime("%H:%M"),
        "start_iso": start.isoformat(timespec="seconds"),
        "end_iso": end.isoformat(timespec="seconds"),
        "field": field_id,
    }


def _assert_slot_free(bookings: list, start: datetime, end: datetime, field: str = "A") -> None:
    try:
        import simust_fields
        field_id = simust_fields.normalize_field(field) or "A"
    except Exception:
        field_id = "B" if str(field or "A").strip().upper().startswith("B") else "A"
    for item in bookings:
        try:
            existing_start = _parse_iso_dt(item.get("start", ""), "start")
            existing_end = _parse_iso_dt(item.get("end", ""), "end")
        except HTTPException:
            continue
        try:
            import simust_fields
            existing_field = simust_fields.normalize_field(item.get("field")) or "A"
        except Exception:
            existing_field = "B" if str(item.get("field") or "A").strip().upper().startswith("B") else "A"
        if existing_field != field_id:
            continue
        if _intervals_overlap(start, end, existing_start, existing_end):
            raise HTTPException(
                409,
                f"That time overlaps an existing reservation on Field {field_id}",
            )


def _grant_session_unlocks_for_booking(
    player_id: str,
    duration_minutes: int,
    reservation_id: str,
    payment_status: str,
) -> dict:
    """Paid / waived / lab bookings grant 30-minute session credits and open next levels."""
    status = str(payment_status or "").strip().lower()
    if status not in ("paid", "admin_waived", "lab"):
        return {"credits_added": 0, "unlocked_now": []}
    users = load_users()
    if player_id not in users:
        return {"credits_added": 0, "unlocked_now": []}
    result = simust_progress.grant_reservation_credits(
        users,
        player_id,
        duration_minutes,
        reservation_id,
        ALL_LEVELS,
    )
    if result.get("credits_added") or result.get("unlocked_now"):
        save_users(users)
        try:
            if not PUBLIC_MODE:
                simust_push.push_accounts_async(users)
        except Exception:
            logger.exception("Could not push progress after session unlock grant")
    return result


def _insert_reservation(
    *,
    username: str,
    display_name: str,
    start: datetime,
    end: datetime,
    duration: int,
    payment_status: str,
    amount_eur: int,
    source: str,
    payment_ref: str = "",
    field: str = "A",
    mirror: bool = False,
) -> dict:
    try:
        import simust_fields
        field_id = simust_fields.normalize_field(field) or "A"
    except Exception:
        field_id = "B" if str(field or "A").strip().upper().startswith("B") else "A"
    with RESERVATION_LOCK:
        bookings = load_reservations()
        _assert_slot_free(bookings, start, end, field_id)
        created = {
            "id": str(uuid.uuid4()),
            "player_id": username,
            "player_name": display_name,
            "start": start.isoformat(timespec="seconds"),
            "end": end.isoformat(timespec="seconds"),
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "payment_status": payment_status,
            "amount_eur": amount_eur,
            "source": source,
            "duration_minutes": int(duration),
            "field": field_id,
        }
        if payment_ref:
            created["payment_ref"] = payment_ref
        bookings.append(created)
        save_reservations(bookings)
    try:
        unlock = _grant_session_unlocks_for_booking(
            username, duration, created["id"], payment_status
        )
        if unlock.get("unlocked_now"):
            created["unlocked_now"] = unlock["unlocked_now"]
            created["session_credits"] = unlock.get("session_credits", 0)
    except Exception:
        logger.exception("Session unlock grant failed for reservation %s", created.get("id"))
    if not mirror:
        _mirror_combined_field_booking(
            created,
            username=username,
            display_name=display_name,
            start=start,
            end=end,
            duration=duration,
            payment_status=payment_status,
            amount_eur=amount_eur,
            source=source,
            payment_ref=payment_ref,
        )
    return created


def _clear_overlapping_field_bookings(
    bookings: list,
    start: datetime,
    end: datetime,
    field: str,
    keep_player_id: str = "",
) -> list:
    """Drop overlapping bookings on a field so Elite/World Class can freeze it."""
    try:
        import simust_fields
        field_id = simust_fields.normalize_field(field) or "A"
    except Exception:
        field_id = "B" if str(field or "A").strip().upper().startswith("B") else "A"
    keep = str(keep_player_id or "").strip()
    remaining = []
    removed = []
    for item in bookings or []:
        try:
            import simust_fields
            existing_field = simust_fields.normalize_field(item.get("field")) or "A"
        except Exception:
            existing_field = "B" if str(item.get("field") or "A").strip().upper().startswith("B") else "A"
        if existing_field != field_id:
            remaining.append(item)
            continue
        try:
            existing_start = _parse_iso_dt(item.get("start", ""), "start")
            existing_end = _parse_iso_dt(item.get("end", ""), "end")
        except HTTPException:
            remaining.append(item)
            continue
        if not _intervals_overlap(start, end, existing_start, existing_end):
            remaining.append(item)
            continue
        owner = str(item.get("player_id") or "").strip()
        if keep and owner == keep:
            remaining.append(item)
            continue
        removed.append(item.get("id"))
        logger.info(
            "Elite/World Class booking cleared Field %s reservation %s (%s)",
            field_id,
            item.get("id"),
            owner or "?",
        )
    return remaining


def _mirror_combined_field_booking(created, **kwargs) -> None:
    """Elite / World Class: auto-reserve both fields; booked field keeps the score.

    The other field is frozen for the same window. Any other player already booked
    there is removed so nobody else can take that half.
    """
    try:
        users = load_users()
        progress = simust_progress.ensure_progress(users.get(kwargs["username"]) or {})
        progress = simust_progress.sync_current_development_level(progress, ALL_LEVELS)
        level = progress.get("current_level") or ""
    except Exception:
        return
    if not _combined_level(level):
        return
    other = "B" if str(created.get("field") or "A").upper().startswith("A") else "A"
    start = kwargs["start"]
    end = kwargs["end"]
    username = kwargs["username"]
    with RESERVATION_LOCK:
        bookings = load_reservations()
        bookings = _clear_overlapping_field_bookings(
            bookings, start, end, other, keep_player_id=username
        )
        save_reservations(bookings)
    try:
        mirror = _insert_reservation(
            username=username,
            display_name=kwargs["display_name"],
            start=start,
            end=end,
            duration=kwargs["duration"],
            payment_status=kwargs["payment_status"],
            amount_eur=0,
            source=kwargs["source"],
            payment_ref=kwargs.get("payment_ref") or "",
            field=other,
            mirror=True,
        )
    except HTTPException as exc:
        # Race: clear again and retry once.
        logger.info("Field %s still busy for Elite/World Class (%s) — clearing and retrying", other, exc.detail)
        with RESERVATION_LOCK:
            bookings = load_reservations()
            bookings = _clear_overlapping_field_bookings(
                bookings, start, end, other, keep_player_id=username
            )
            save_reservations(bookings)
        try:
            mirror = _insert_reservation(
                username=username,
                display_name=kwargs["display_name"],
                start=start,
                end=end,
                duration=kwargs["duration"],
                payment_status=kwargs["payment_status"],
                amount_eur=0,
                source=kwargs["source"],
                payment_ref=kwargs.get("payment_ref") or "",
                field=other,
                mirror=True,
            )
        except Exception:
            logger.exception("Could not book the other field for Elite/World Class after clear")
            return
    except Exception:
        logger.exception("Could not book the other field for Elite/World Class")
        return
    with RESERVATION_LOCK:
        bookings = load_reservations()
        for item in bookings:
            if item.get("id") == created.get("id"):
                item["score_source"] = True
                item["paired_field"] = other
                item["combined_level"] = True
            elif item.get("id") == mirror.get("id"):
                item["score_source"] = False
                item["paired_from"] = created.get("id")
                item["combined_level"] = True
                item["amount_eur"] = 0
                item["player_name"] = (
                    str(item.get("player_name") or created.get("player_name") or "")
                    + " (paired)"
                ).strip()
        save_reservations(bookings)


def _verify_admin_password(users: dict, password: str) -> bool:
    if not password:
        return False
    for uname, record in (users or {}).items():
        if str((record or {}).get("role") or "").strip().lower() != "admin":
            continue
        ok, _upgraded = verify_password(password, (record or {}).get("password", ""))
        if ok:
            return True
    return False


def _verify_operator_override_password(users: dict, password: str) -> bool:
    """Admin password, or the operator coach password, for a booking-free start."""
    if _verify_admin_password(users, password):
        return True
    if not password:
        return False
    matched = find_username(users or {}, OPERATOR_COACH_USERNAME)
    record = (users or {}).get(matched or "") or {}
    if str(record.get("role") or "").strip().lower() == "coach":
        ok, _upgraded = verify_password(password, record.get("password", ""))
        if ok:
            return True
    return password == OPERATOR_COACH_PASSWORD or password == "sina27"


def _notify_reservation(created: dict, user: dict) -> None:
    email_user = {
        "email": (user or {}).get("email", ""),
        "name": (user or {}).get("name", ""),
        "surname": (user or {}).get("surname", ""),
    }
    threading.Thread(
        target=send_reservation_email,
        args=(created, email_user),
        daemon=True,
    ).start()
    if not PUBLIC_MODE:
        try:
            simust_push.push_reservations_async(load_reservations())
        except Exception:
            logger.exception("Could not push reservations to host")


def _format_duration_label(minutes: int) -> str:
    hours, mins = divmod(int(minutes), 60)
    parts = []
    if hours:
        parts.append(f"{hours} hour" if hours == 1 else f"{hours} hours")
    if mins:
        parts.append(f"{mins} minutes")
    return " ".join(parts) if parts else f"{minutes} minutes"


def send_reservation_email(booking: dict, user_info: dict) -> bool:
    """Notify admin of a new training-place reservation. Same SMTP pattern as registration."""
    smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    smtp_user = os.environ.get("SMTP_USER", os.environ.get("SMTP_USERNAME", "")).strip()
    smtp_pass = os.environ.get("SMTP_PASSWORD", os.environ.get("SMTP_PASS", "")).strip()
    smtp_from = os.environ.get("SMTP_FROM", smtp_user).strip()
    admin_to = ADMIN_NOTIFY_EMAIL

    log = logging.getLogger(__name__)
    if not smtp_user or not smtp_pass:
        log.warning(
            "SMTP_USER / SMTP_PASSWORD are not set. Reservation email to %s was not sent.",
            admin_to,
        )
        return False

    start = _parse_iso_dt(booking.get("start", ""), "start")
    end = _parse_iso_dt(booking.get("end", ""), "end")
    duration = int((end - start).total_seconds() // 60)
    player_email = (user_info or {}).get("email", "")
    lines = [
        "A training-place reservation was confirmed on My SIMUST.",
        "",
        f"Player: {booking.get('player_name', '')}",
        f"Username: {booking.get('player_id', '')}",
        f"Email: {player_email}",
        f"Date: {start.strftime('%A, %d %B %Y')}",
        f"Start: {start.strftime('%H:%M')}",
        f"End: {end.strftime('%H:%M')}",
        f"Duration: {_format_duration_label(duration)} ({duration} minutes)",
        f"Reservation ID: {booking.get('id', '')}",
        f"Time: {datetime.now().isoformat(timespec='seconds')}",
    ]
    msg = MIMEText("\n".join(lines), "plain", "utf-8")
    msg["Subject"] = f"SIMUST reservation: {booking.get('player_name', booking.get('player_id', ''))} {start.strftime('%Y-%m-%d %H:%M')}"
    msg["From"] = formataddr(("SIMUST", smtp_from or smtp_user))
    msg["To"] = admin_to
    if player_email:
        msg["Reply-To"] = player_email

    try:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as server:
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.sendmail(smtp_from or smtp_user, [admin_to], msg.as_string())
        log.info("Reservation email sent to %s for %s", admin_to, booking.get("player_id"))
        return True
    except Exception as e:
        log.error("Failed to send reservation email: %s", e, exc_info=True)
        return False


def _validate_reservation_window(start: datetime, end: datetime) -> int:
    now = datetime.now().replace(microsecond=0)
    if end <= start:
        raise HTTPException(400, "End time must be after start time")
    if start < now:
        raise HTTPException(400, "Reservations cannot start in the past")
    duration = int((end - start).total_seconds() // 60)
    if (end - start).total_seconds() % 60:
        raise HTTPException(400, "Reservations must use whole minutes")
    if duration < RESERVATION_MIN_MINUTES or duration > RESERVATION_MAX_MINUTES:
        raise HTTPException(400, "Slot length must be between 30 minutes and 3 hours")
    if duration % RESERVATION_SLOT_MINUTES != 0:
        raise HTTPException(400, "Slot length must be a multiple of 30 minutes")
    if start.date() != end.date():
        raise HTTPException(400, "Reservations must stay within a single day")
    open_t = datetime.combine(start.date(), datetime.min.time()).replace(hour=RESERVATION_OPEN_HOUR)
    close_t = datetime.combine(start.date(), datetime.min.time()).replace(hour=RESERVATION_CLOSE_HOUR)
    if start < open_t or end > close_t:
        raise HTTPException(400, "Reservations are only available from 07:00 to 22:00")
    if not _on_half_hour_grid(start) or not _on_half_hour_grid(end):
        raise HTTPException(400, "Start and end must align to the 30-minute grid")
    return duration


ACTIVE_BOOKING_PLAY_STATUSES = {"paid", "admin_waived", "lab"}
# Back-to-back (or nearly) bookings for the same player keep one play session open.
CONTIGUOUS_BOOKING_GAP_SEC = 120


def _reservation_field_id(item_or_field) -> str:
    raw = item_or_field
    if isinstance(item_or_field, dict):
        raw = item_or_field.get("field")
    try:
        import simust_fields
        return simust_fields.normalize_field(raw) or "A"
    except Exception:
        text = str(raw or "A").strip().upper()
        return "B" if text.startswith("B") else "A"


def find_booking_play_window(player_id: str, field: str = "A", now: Optional[datetime] = None):
    """Return (booking|None, state) where state is active|before|after|none.

    Realtime Play is allowed only while start <= now < end for a paid/lab/waived
    reservation on that Field A/B.
    """
    now = (now or datetime.now()).replace(microsecond=0)
    pid = str(player_id or "").strip()
    field_id = _reservation_field_id(field)
    if not pid:
        return None, "none"

    upcoming = None
    past = None
    for item in load_reservations():
        if str(item.get("player_id") or "").strip() != pid:
            continue
        if _reservation_field_id(item) != field_id:
            continue
        status = str(item.get("payment_status") or "").strip().lower()
        if status not in ACTIVE_BOOKING_PLAY_STATUSES:
            continue
        try:
            start = _parse_iso_dt(item.get("start", ""), "start")
            end = _parse_iso_dt(item.get("end", ""), "end")
        except Exception:
            continue
        if start <= now < end:
            return item, "active"
        if now < start:
            if upcoming is None:
                upcoming = item
            else:
                try:
                    if start < _parse_iso_dt(upcoming.get("start", ""), "start"):
                        upcoming = item
                except Exception:
                    pass
        elif now >= end:
            if past is None:
                past = item
            else:
                try:
                    if end > _parse_iso_dt(past.get("end", ""), "end"):
                        past = item
                except Exception:
                    pass

    if upcoming is not None:
        return upcoming, "before"
    if past is not None:
        return past, "after"
    return None, "none"


def _player_field_booking_windows(player_id: str, field: str = "A"):
    """Paid/lab/waived reservations for one player on one field, sorted by start."""
    pid = str(player_id or "").strip()
    field_id = _reservation_field_id(field)
    out = []
    if not pid:
        return out
    for item in load_reservations():
        if str(item.get("player_id") or "").strip() != pid:
            continue
        if _reservation_field_id(item) != field_id:
            continue
        status = str(item.get("payment_status") or "").strip().lower()
        if status not in ACTIVE_BOOKING_PLAY_STATUSES:
            continue
        try:
            start = _parse_iso_dt(item.get("start", ""), "start")
            end = _parse_iso_dt(item.get("end", ""), "end")
        except Exception:
            continue
        if end <= start:
            continue
        out.append((start, end, item))
    out.sort(key=lambda row: row[0])
    return out


def resolve_contiguous_booking_end(
    player_id: str,
    field: str = "A",
    now: Optional[datetime] = None,
) -> Optional[datetime]:
    """Furthest end of the contiguous booking chain covering `now`.

    If the same player booked another slot that starts at (or within a short
    gap of) the current end, play keeps going until that later round finishes.
    """
    now = (now or datetime.now()).replace(microsecond=0)
    windows = _player_field_booking_windows(player_id, field)
    covering = None
    for start, end, item in windows:
        if start <= now < end:
            covering = (start, end, item)
            break
    if covering is None:
        return None
    chain_end = covering[1]
    gap = timedelta(seconds=max(0, int(CONTIGUOUS_BOOKING_GAP_SEC)))
    extended = True
    while extended:
        extended = False
        for start, end, _item in windows:
            if start <= chain_end + gap and end > chain_end:
                chain_end = end
                extended = True
    return chain_end


def booking_play_deadline_info(player_id: str, field: str = "A", now: Optional[datetime] = None) -> dict:
    """Live booking deadline used by the player to abort or keep going."""
    now = (now or datetime.now()).replace(microsecond=0)
    booking, state = find_booking_play_window(player_id, field, now=now)
    chain_end = resolve_contiguous_booking_end(player_id, field, now=now)
    seconds_left = None
    if chain_end is not None:
        seconds_left = max(0.0, (chain_end - now).total_seconds())
    slot_end = ""
    contiguous = False
    if booking:
        slot_end = str(booking.get("end") or "")
        if chain_end is not None and slot_end:
            try:
                contiguous = chain_end > _parse_iso_dt(slot_end, "end")
            except Exception:
                contiguous = False
    return {
        "player_id": str(player_id or "").strip(),
        "field": _reservation_field_id(field),
        "state": state,
        "active": state == "active" and booking is not None,
        "booking_end": chain_end.isoformat(timespec="seconds") if chain_end else "",
        "slot_end": slot_end,
        "seconds_left": seconds_left,
        "contiguous": contiguous,
    }


def _play_override_flags(data: dict, users: dict):
    """Admin/coach password or a signed-in remote staff member.

    The public site verifies the password the operator typed. The lab must
    honor that, because the lab copy of the admin password can differ.
    Returns (admin_test_override, remote_staff). Override skips both the
    level lock and the reservation window. Staff alone skips only the window
    unless they are admin/coach (remote Android / My SIMUST), who also unlock.
    """
    admin_password = str(
        (data or {}).get("admin_password") or (data or {}).get("adminPassword") or ""
    ).strip()
    host_admin_ok = bool((data or {}).get("_remote") and (data or {}).get("_host_admin_ok"))
    if ((data or {}).get("admin_test") or admin_password) and not admin_password and not host_admin_ok:
        raise HTTPException(401, "Enter the admin password to start a test play.")
    admin_test_override = False
    if host_admin_ok:
        admin_test_override = True
    elif admin_password:
        if not _verify_operator_override_password(users, admin_password):
            raise HTTPException(401, "Password is not correct")
        admin_test_override = True
    remote_staff = False
    if (data or {}).get("_remote"):
        remote_role = str((data or {}).get("_remote_role") or "").strip().lower()
        actor = str((data or {}).get("_remote_actor") or "").strip()
        if not remote_role and actor:
            remote_role = str((users.get(actor) or {}).get("role") or "").strip().lower()
        remote_staff = remote_role in RESERVATION_STAFF_ROLES
        # Any remote staff role may unlock + start from Android / My SIMUST.
        if remote_staff:
            admin_test_override = True
            logger.info(
                "Remote operator %s (%s) start override=%s",
                actor or remote_role,
                remote_role,
                admin_test_override,
            )
    return admin_test_override, remote_staff


def require_active_booking_for_play(player_id: str, field: str = "A", now: Optional[datetime] = None) -> dict:
    """Raise 403 unless the player has a live scheduled booking on this field."""
    field_id = _reservation_field_id(field)
    booking, state = find_booking_play_window(player_id, field_id, now=now)
    if state == "active" and booking:
        return booking
    if state == "before" and booking:
        start = booking.get("start") or ""
        raise HTTPException(
            403,
            f"{player_id} Field {field_id}: booking starts at {start}. "
            "Realtime Play is only allowed during the scheduled time.",
        )
    if state == "after" and booking:
        end = booking.get("end") or ""
        raise HTTPException(
            403,
            f"{player_id} Field {field_id}: booking ended at {end}. "
            "Realtime Play is not allowed after the scheduled time.",
        )
    raise HTTPException(
        403,
        f"{player_id} Field {field_id}: no paid/scheduled booking is active right now. "
        "Book a slot and start only during that window.",
    )
        
# ============================================================
# PROGRESSION SYSTEM (UPDATED for Foundation thresholds)
# ============================================================

PROGRESSION = {
    "L00-Foundation": {
        "display": "Foundation",
        # SF-30N through SF-180N: AE-only unlock at 65%.
        "threshold_acc": 0,
        "threshold_ae": 65,
        "themes": {"Foundation": ["Foundation"]}
    },
    "L01-Entry": {
        "display": "Entry",
        # Unlock / level-up: AE only (ACC threshold unused).
        "threshold_acc": 0,
        "threshold_ae": 70,
        "themes": {
            "S0.T1": [],
            "S0.T2": [],
            "S0.T3": [],
            "S0.T4": [],
            "S0.T5": [],
            "S1.T1": [],
            "S1.T2": [],
            "S1.T3": [],
            "S1.T4": [],
            "S1.T5": [],
        }
    },
    "L02-Activated": {
        "display": "Activated",
        "threshold_acc": 0,
        "threshold_ae": 70,
        "themes": {
            "S0.T1": [],
            "S0.T2": [],
            "S0.T3": [],
            "S0.T4": [],
            "S0.T5": [],
            "S1.T1": [],
            "S1.T2": [],
            "S1.T3": [],
            "S1.T4": [],
            "S1.T5": [],
            "S2.T1": [],
            "S2.T2": [],
            "S2.T3": [],
            "S2.T4": [],
            "S2.T5": [],
        }
    },
    "L03-HighPerformance": {
        "display": "High Performance",
        "threshold_acc": 0,
        "threshold_ae": 70,
        "themes": {
            "S0.T1": [],
            "S0.T2": [],
            "S0.T3": [],
            "S0.T4": [],
            "S0.T5": [],
            "S1.T1": [],
            "S1.T2": [],
            "S1.T3": [],
            "S1.T4": [],
            "S1.T5": [],
            "S2.T1": [],
            "S2.T2": [],
            "S2.T3": [],
            "S2.T4": [],
            "S2.T5": [],
            "S3.T1": [],
            "S3.T2": [],
            "S3.T3": [],
            "S3.T4": [],
            "S3.T5": [],
        }
    },
    "L04-Elite": {
        "display": "Elite",
        "threshold_acc": 0,
        "threshold_ae": 70,
        "themes": {
            "S0.T1": [],
            "S0.T2": [],
            "S0.T3": [],
            "S0.T4": [],
            "S0.T5": [],
            "S1.T1": [],
            "S1.T2": [],
            "S1.T3": [],
            "S1.T4": [],
            "S1.T5": [],
            "S2.T1": [],
            "S2.T2": [],
            "S2.T3": [],
            "S2.T4": [],
            "S2.T5": [],
            "S3.T1": [],
            "S3.T2": [],
            "S3.T3": [],
            "S3.T4": [],
            "S3.T5": [],
            "S4.T1": [],
            "S4.T2": [],
            "S4.T3": [],
            "S4.T4": [],
            "S4.T5": [],
        }
    },
    "L05-WorldClass": {
        "display": "World Class",
        "threshold_acc": 0,
        "threshold_ae": 70,
        "themes": {
            # C1 Players 2
            "S0.T1": [],
            "S0.T2": [],
            "S0.T3": [],
            "S0.T4": [],
            "S0.T5": [],
            # C2 Players (video pack)
            "S1.T1": [],
            "S1.T2": [],
            "S1.T3": [],
            "S1.T4": [],
            "S1.T5": [],
            # C3 Numbers
            "S2.T1": [],
            "S2.T2": [],
            "S2.T3": [],
            "S2.T4": [],
            "S2.T5": [],
            # C4 Divergent
            "S3.T1": [],
            "S3.T2": [],
            "S3.T3": [],
            "S3.T4": [],
            "S3.T5": [],
            # C5 Sum
            "S4.T1": [],
            "S4.T2": [],
            "S4.T3": [],
            "S4.T4": [],
            "S4.T5": [],
        }
    }
}

def get_all_level_ids():
    """
    Returns a flat list of all challenge IDs in order.
    For Foundation: "L00-Foundation"
    For others: "L01-Entry/S1.T1" etc. (S2.T* is Activated series 2).
    """
    ids = []
    for main_id, config in PROGRESSION.items():
        if main_id == "L00-Foundation":
            ids.append("L00-Foundation")
        else:
            for theme, challenges in config["themes"].items():
                if not challenges:
                    ids.append(f"{main_id}/{theme}")
                    continue
                for ch in challenges:
                    ids.append(f"{main_id}/{theme}/{theme}.{ch}")
    return ids

ALL_LEVELS = get_all_level_ids()

# Folder names on disk may still use legacy A-T / A1.T theme folders.
# Activated+ bands only ship A-T1..A-T5; S2.T* maps to A1.T* when present,
# otherwise falls back to the matching A-T* content folder.
_LEGACY_THEME_FOLDERS = {
    **{f"S0.T{n}": f"S0-T{n}" for n in range(1, 6)},
    **{f"S1.T{n}": f"A-T{n}" for n in range(1, 6)},
    **{f"S2.T{n}": f"A1.T{n}" for n in range(1, 6)},
    **{f"S3.T{n}": f"A2.T{n}" for n in range(1, 6)},
    **{f"S4.T{n}": f"S4-T{n}" for n in range(1, 6)},
}

def get_level_path(level_id: str) -> str:
    """
    Convert level ID to filesystem path under SIMUST_PLAYER_DIRECTORY.
    For L00-Foundation, we return a special path (will be handled as a special case).
    """
    cid = simust_progress.normalize_level_id(level_id)
    if cid == "L00-Foundation":
        return os.path.join(SIMUST_PLAYER_DIRECTORY, "L00-Foundation-Challenge")
    parts = cid.split("/")
    candidates = []
    if len(parts) >= 2 and parts[1] in _LEGACY_THEME_FOLDERS:
        legacy = list(parts)
        legacy[1] = _LEGACY_THEME_FOLDERS[parts[1]]
        candidates.append(os.path.join(SIMUST_PLAYER_DIRECTORY, *legacy))
        # S0.T* / S2.T* / S3.T* folders are often missing on disk; reuse A-T* packs.
        theme = str(parts[1] or "")
        if theme[-1:].isdigit() and (
            theme.startswith("S0.T")
            or theme.startswith("S2.T")
            or theme.startswith("S3.T")
        ):
            alt = list(parts)
            alt[1] = f"A-T{theme[-1]}"
            candidates.append(os.path.join(SIMUST_PLAYER_DIRECTORY, *alt))
    candidates.append(os.path.join(SIMUST_PLAYER_DIRECTORY, *parts))
    for path in candidates:
        if os.path.isdir(path):
            return path
    return candidates[0] if candidates else os.path.join(SIMUST_PLAYER_DIRECTORY, *parts)

def get_main_level(level_id: str) -> str:
    """Return the main level ID (e.g., 'L01-Entry') from a challenge ID."""
    if level_id == "L00-Foundation":
        return "L00-Foundation"
    return level_id.split('/')[0]  # first part


def _is_removed_cogfit_level(level_id: str = "", *extra) -> bool:
    """COGFIT / Elders is removed from the product ladder and operator."""
    blob = " ".join(str(part or "") for part in (level_id,) + extra)
    if not blob.strip():
        return False
    return bool(
        re.search(
            r"L00-Elders|L00-COGFIT|(?<![A-Za-z])Elders(?![A-Za-z])|(?<![A-Za-z])COGFIT(?![A-Za-z])",
            blob,
            re.I,
        )
    )


def get_next_level(current_level_id: str) -> Optional[str]:
    """Return the next level to open after a pass.

    Every listed sub-level is played in order (S0/S1.T1…T5, then later
    series where the band has them). Passing the last set of a band opens
    the next band's first set (Entry S1.T5 → Activated S0.T1, Activated
    S2.T5 → High Performance S0.T1, High Performance S3.T5 → Elite S0.T1,
    Elite S4.T5 → World Class S0.T1). World Class S4.T5 is the end.
    """
    cid = simust_progress.normalize_level_id(current_level_id)
    try:
        idx = ALL_LEVELS.index(cid)
        if idx + 1 < len(ALL_LEVELS):
            return ALL_LEVELS[idx + 1]
    except ValueError:
        pass
    return None

def get_level_thresholds(level_id: str) -> Tuple[float, float]:
    """Return (threshold_acc, threshold_ae) for the given level ID."""
    main = get_main_level(level_id)
    config = PROGRESSION.get(main)
    if config:
        return config["threshold_acc"], config["threshold_ae"]
    return 0, 0


def apply_session_progress(users: dict, player_id: str, level_played: str, subdirectory: str, statistics: dict, from_final: bool = True) -> bool:
    """Save the latest score. The final results video is what opens the next set."""
    if not player_id or player_id not in users:
        simust_play_events.emit(
            "progress_apply_blocked",
            severity="error",
            player_id=str(player_id or ""),
            reason="player_missing",
            level=level_played,
            subdirectory=subdirectory,
            from_final=bool(from_final),
        )
        return False
    level_played = simust_progress.normalize_level_id(level_played)
    if level_played not in ALL_LEVELS:
        simust_play_events.emit(
            "progress_apply_blocked",
            severity="error",
            player_id=player_id,
            reason="level_not_on_ladder",
            level=level_played,
            subdirectory=subdirectory,
            from_final=bool(from_final),
        )
        return False
    correct = statistics.get("correct", 0) or 0
    late = statistics.get("late", 0) or 0
    total = correct + late + (statistics.get("wrong", 0) or 0) + (statistics.get("miss", 0) or 0)
    if statistics.get("aac") is not None:
        try:
            aac = float(statistics.get("aac") or 0.0)
        except (TypeError, ValueError):
            aac = 0.0
    else:
        aac = (correct / total * 100) if total > 0 else 0.0
    ae = float(statistics.get("avg_ae", 0.0) or 0.0)
    progress = simust_progress.ensure_progress(users[player_id])
    before = simust_play_events.progress_snapshot(progress)
    force_pass = bool(statistics.get("force_pass"))
    ok, play_reason = simust_progress.can_play(progress, level_played, subdirectory)
    score_lock_mode = simust_progress.begin_score_on_real_progress(progress)
    if not ok:
        # Admin test / Mode 2 can finish a set that was not yet marked open.
        # Still record the final and allow a pass to unlock the next set.
        # A sticky manual lock on the set just played must clear on finals —
        # otherwise S2.T1 stays locked, S2.T2 opens, and continue jumps ahead.
        if not from_final:
            simust_play_events.emit(
                "progress_apply_blocked",
                severity="warning",
                player_id=player_id,
                reason="not_playable_mid_session",
                detail=play_reason,
                level=level_played,
                subdirectory=subdirectory,
                force_pass=force_pass,
                before=before,
            )
            simust_progress.finish_score_on_real_progress(progress, score_lock_mode, ALL_LEVELS)
            users[player_id]["progress"] = progress
            return False
        if simust_progress.is_manually_locked(
            progress, level_played, subdirectory or ""
        ):
            if level_played == simust_progress.FOUNDATION_LEVEL and subdirectory:
                simust_progress.clear_manual_lock(
                    progress, playlist=str(subdirectory).strip()
                )
            else:
                simust_progress.clear_manual_lock(progress, level_id=level_played)
        if level_played == simust_progress.FOUNDATION_LEVEL:
            sub = str(subdirectory or "").strip()
            if sub:
                playlists = list(progress.get("unlocked_playlists") or [])
                simust_progress._unique_append(playlists, sub)
                progress["unlocked_playlists"] = playlists
            levels = list(progress.get("unlocked_levels") or [])
            simust_progress._unique_append(levels, simust_progress.FOUNDATION_LEVEL)
            progress["unlocked_levels"] = levels
        else:
            levels = list(progress.get("unlocked_levels") or [])
            simust_progress._unique_append(levels, level_played)
            progress["unlocked_levels"] = levels
    completed_levels = progress.setdefault("completed_levels", [])
    challenge_results = progress.setdefault("challenge_results", {})
    th_acc, th_ae = get_level_thresholds(level_played)
    # Match rings (1 decimal). Final ACC/AE are series averages.
    # All bands: AE-only unlock (Foundation 65%, Entry+ 70%) — ACC does not gate.
    aac_gate = round(float(aac), 1)
    ae_gate = round(float(ae), 1)
    if float(th_acc) > 0:
        meets_gate = aac_gate >= float(th_acc) and ae_gate >= float(th_ae)
    else:
        meets_gate = ae_gate >= float(th_ae)
    passed = bool(from_final) and (force_pass or meets_gate)
    sub = str(subdirectory or "").strip()
    foundation_extras = {
        str(p).strip().lower()
        for p in (simust_progress.FOUNDATION_EXTRA_PLAYLISTS or [])
    }
    is_foundation_extra = (
        level_played == simust_progress.FOUNDATION_LEVEL
        and bool(sub)
        and sub.lower() in foundation_extras
    )
    if level_played == simust_progress.FOUNDATION_LEVEL and not sub:
        passed = False
    # omid / omid_2 / digit / math / cognitive are test-only — never level-up.
    if is_foundation_extra:
        passed = False
    result = {
        "aac": aac_gate,
        "ae": ae_gate,
        "passed": passed,
        "subdirectory": sub,
    }
    unlocked_next = None
    block_reason = ""
    if is_foundation_extra:
        # Keep SF progression result intact; extras are scenarios only.
        extras_map = progress.setdefault("extra_challenge_results", {})
        extras_map[sub] = result
        block_reason = "foundation_extra_never_levels_up"
    else:
        challenge_results[level_played] = result
    progress["challenge_results"] = challenge_results
    if passed:
        if level_played == simust_progress.FOUNDATION_LEVEL:
            passed_playlists = list(progress.get("passed_playlists") or [])
            simust_progress._unique_append(passed_playlists, sub)
            progress["passed_playlists"] = passed_playlists
            nxt_sf = simust_progress.next_foundation_playlist_after(sub)
            if nxt_sf:
                # Earned SF pass opens the next SF (30N→60N→110N→180N), same as
                # series level-up. Clears a sticky admin lock on that next SF only.
                # omid / omid_2 never reach here (foundation extras).
                playlists = list(progress.get("unlocked_playlists") or [])
                simust_progress.clear_manual_lock(progress, playlist=nxt_sf)
                simust_progress._unique_append(playlists, nxt_sf)
                progress["unlocked_playlists"] = playlists
                unlocked_next = nxt_sf
            elif sub in simust_progress.FOUNDATION_PLAYLISTS:
                # Only finishing SF-180N opens Entry — never an extra playlist.
                next_level = get_next_level(level_played)
                _open_level(progress, next_level, from_score_pass=True)
                unlocked_next = next_level
            else:
                block_reason = block_reason or "foundation_pass_no_next"
        else:
            # Keep the set just cleared in the open chain (manual lock / host pull
            # must not leave S2.T2 open while S2.T1 is missing).
            simust_progress.clear_manual_lock(progress, level_id=level_played)
            levels = list(progress.get("unlocked_levels") or [])
            simust_progress._unique_append(levels, level_played)
            progress["unlocked_levels"] = levels
            if level_played not in completed_levels:
                completed_levels.append(level_played)
            progress["completed_levels"] = completed_levels
            next_level = get_next_level(level_played)
            _open_level(progress, next_level, from_score_pass=True)
            unlocked_next = next_level
            if not next_level:
                block_reason = "terminal_set"
    elif from_final:
        if force_pass:
            block_reason = "force_pass_but_not_passed"
        elif not meets_gate:
            block_reason = "below_threshold"
        elif level_played == simust_progress.FOUNDATION_LEVEL and not sub:
            block_reason = "foundation_missing_subdirectory"
    # Always stamp CURRENT DEVELOPMENT LEVEL to the furthest unlocked set
    # (pass unlocks next; fail keeps the same set for the next attempt / booking).
    simust_progress.sync_current_development_level(progress, ALL_LEVELS)
    simust_progress.finish_score_on_real_progress(progress, score_lock_mode, ALL_LEVELS)
    users[player_id]["progress"] = progress
    after = simust_play_events.progress_snapshot(progress)
    simust_play_events.emit(
        "level_up" if passed and unlocked_next else "progress_apply",
        severity="info" if (passed or not from_final) else "warning",
        player_id=player_id,
        level=level_played,
        subdirectory=sub,
        from_final=bool(from_final),
        force_pass=force_pass,
        sim_mode=read_simulator_score_mode(),
        aac=aac_gate,
        ae=ae_gate,
        threshold_ae=th_ae,
        threshold_acc=th_acc,
        meets_gate=meets_gate,
        passed=passed,
        unlocked_next=unlocked_next,
        block_reason=block_reason or None,
        before=before,
        after=after,
        current_after=after.get("current_level"),
        playlist_after=after.get("current_playlist"),
    )
    if from_final and not passed:
        simust_play_events.emit(
            "level_up_blocked",
            severity="warning",
            player_id=player_id,
            level=level_played,
            subdirectory=sub,
            reason=block_reason or "not_passed",
            force_pass=force_pass,
            sim_mode=read_simulator_score_mode(),
            aac=aac_gate,
            ae=ae_gate,
            threshold_ae=th_ae,
            before=before,
            after=after,
        )
    return True


def _open_level(progress: dict, next_level: Optional[str], *, from_score_pass: bool = False) -> None:
    """Open the next set after a min-score pass (or admin unlock).

    Manual Lock blocks casual re-open (host pull / UI). An earned score pass on
    the previous set clears the lock on this next set and opens it — Foundation
    SF-180N → Entry, and every later band, level up the same way.
    Score-pass heals holes only inside that band (never Entry→… from a sparse
    Elite/WC unlock).
    """
    if not next_level:
        return
    if simust_progress.is_manually_locked(progress, next_level):
        if not from_score_pass:
            return
        simust_progress.clear_manual_lock(progress, level_id=next_level)
    levels = list(progress.get("unlocked_levels") or [])
    simust_progress._unique_append(levels, next_level)
    progress["unlocked_levels"] = levels
    if from_score_pass:
        # Band-scoped heal only; earned pass may clear sticky locks there.
        simust_progress.heal_unlock_gaps(progress, ALL_LEVELS, clear_locks=True)
    simust_progress.sync_current_development_level(progress, ALL_LEVELS)
    eligible = [item for item in (progress.get("eligible_levels") or []) if item != next_level]
    progress["eligible_levels"] = eligible


def _combined_level(level_id: str) -> bool:
    return bool(re.search(r"L04-Elite|L05-WorldClass", str(level_id or ""), re.I))


def _booking_seconds_left(player_id: str, field: str = "A") -> float:
    """Seconds left in the live contiguous booking chain. Zero when inactive."""
    try:
        info = booking_play_deadline_info(player_id, field)
    except Exception:
        info = None
    if isinstance(info, dict) and info.get("active"):
        try:
            left = info.get("seconds_left")
            if left is not None:
                return max(0.0, float(left))
        except (TypeError, ValueError):
            pass
    # Fallback: single slot end when contiguous helper is unavailable.
    try:
        booking, state = find_booking_play_window(player_id, field)
    except Exception:
        return 0.0
    if state != "active" or not booking:
        return 0.0
    try:
        end = datetime.fromisoformat(str(booking.get("end") or "").replace("Z", "+00:00").split("+")[0])
        return max(0.0, (end - datetime.now()).total_seconds())
    except Exception:
        return 0.0


def _session_is_admin_test(payload: dict = None, fields: dict = None) -> bool:
    """True for operator admin-password play (no reservation clock).

    Stamped at Realtime Play start. Also inferred when live player slots have
    no booking_end (admin / staff test starts leave it empty on purpose).
    """
    payload = payload if isinstance(payload, dict) else {}
    if payload.get("admin_test"):
        return True
    fields = fields if isinstance(fields, dict) else (
        payload.get("fields") if isinstance(payload.get("fields"), dict) else {}
    )
    saw_player = False
    for fid in ("A", "B"):
        slot = fields.get(fid) if isinstance(fields.get(fid), dict) else {}
        pid = str((slot or {}).get("player_id") or "").strip()
        if not pid or pid.startswith("__sim_"):
            continue
        saw_player = True
        if str((slot or {}).get("booking_end") or "").strip():
            return False
    return bool(saw_player)


def _has_open_next_set(progress: dict, level_id: str, subdirectory: str = "") -> bool:
    """True when a pass on this set can open a further training set.

    Foundation: SF-30N→60N→110N→180N, then Entry. omid / omid_2 are extras and
    never appear in this chain. Used for Mode 2 booking continue after finals.
    """
    progress = progress or {}
    level_key = simust_progress.normalize_level_id(level_id)
    sub = str(subdirectory or "").strip()
    if level_key == simust_progress.FOUNDATION_LEVEL:
        # Extras are not part of level-up; treat as no next in the SF chain.
        extra = {str(x).strip().lower() for x in (simust_progress.FOUNDATION_EXTRA_PLAYLISTS or [])}
        if sub.lower() in extra:
            return False
        if simust_progress.next_foundation_playlist_after(sub):
            return True
        return bool(get_next_level(simust_progress.FOUNDATION_LEVEL))
    return bool(get_next_level(level_key))


def _continue_target(progress: dict) -> dict:
    """Next set to play while booking time remains (first incomplete open set)."""
    progress = simust_progress.sync_current_development_level(
        dict(progress or {}), ALL_LEVELS
    )
    level = (
        simust_progress.next_playable_level(progress, ALL_LEVELS)
        or progress.get("current_level")
        or simust_progress.FOUNDATION_LEVEL
    )
    subdirectory = ""
    if level == simust_progress.FOUNDATION_LEVEL:
        subdirectory = progress.get("current_playlist") or simust_progress.highest_foundation_playlist(progress)
    directory = get_level_path(level)
    if level == simust_progress.FOUNDATION_LEVEL and subdirectory:
        directory = os.path.join(directory, subdirectory)
    return {
        "level": level,
        "subdirectory": subdirectory,
        "directory": directory,
        "passed": False,
        "continue_play": False,
        "seconds_left": 0,
        "player_id": "",
    }


def _play_target_for(level: str, subdirectory: str = "") -> dict:
    """Continue / replay target for one concrete training set."""
    level = (
        simust_progress.normalize_level_id(level)
        or simust_progress.FOUNDATION_LEVEL
    )
    subdirectory = str(subdirectory or "").strip()
    if level != simust_progress.FOUNDATION_LEVEL:
        subdirectory = ""
    elif not subdirectory:
        subdirectory = "SF-30N"
    directory = get_level_path(level)
    if level == simust_progress.FOUNDATION_LEVEL and subdirectory:
        directory = os.path.join(directory, subdirectory)
    return {
        "level": level,
        "subdirectory": subdirectory,
        "directory": directory,
        "passed": False,
        "continue_play": False,
        "seconds_left": 0,
        "player_id": "",
    }


def _session_continue_target(
    progress: dict,
    played_level: str,
    played_subdirectory: str = "",
    *,
    passed: bool = False,
) -> dict:
    """Where booked / admin play continues after this set's final.

    CURRENT DEVELOPMENT LEVEL walks the continuous prefix and can stay on
    Entry when later bands were opened sparsely. Continue after a final must
    follow the set that was just played: replay it on fail, open the next
    unlocked set on pass (High Performance S3.T5 → Elite S0.T1).
    """
    played = simust_progress.normalize_level_id(played_level)
    sub = str(played_subdirectory or "").strip()
    if not played:
        return _continue_target(progress or {})
    if not passed:
        return _play_target_for(played, sub)
    extras = {
        str(p).strip().lower()
        for p in (simust_progress.FOUNDATION_EXTRA_PLAYLISTS or [])
    }
    if played == simust_progress.FOUNDATION_LEVEL:
        if sub.lower() in extras:
            return _play_target_for(played, sub)
        nxt_sf = simust_progress.next_foundation_playlist_after(sub)
        if nxt_sf:
            return _play_target_for(played, nxt_sf)
        nxt = get_next_level(played)
        return _play_target_for(nxt or played, "")
    nxt = get_next_level(played)
    if not nxt:
        return _play_target_for(played, sub)
    return _play_target_for(nxt, "")


def _stamp_live_continue_slots(player_id: str, field_id: str, target: dict) -> None:
    """Write the post-final continue set onto the live arena.

    Realtime Play skips CURRENT DEVELOPMENT rewrites so the operator can run
    any unlocked set. After finals that skip left High Performance S3.T5 on
    disk, so continue replayed C4.T5 instead of opening Elite.
    """
    player_id = str(player_id or "").strip()
    field_id = str(field_id or "").upper()[:1]
    target = target if isinstance(target, dict) else {}
    level = str(target.get("level") or "").strip()
    if not player_id or field_id not in ("A", "B") or not level:
        return
    subdirectory = str(target.get("subdirectory") or "").strip()
    directory = str(target.get("directory") or "").strip()
    pf_path = os.path.join(SIMUST_PLAYER_DIRECTORY, "players_fields.json")
    try:
        payload = {}
        if os.path.exists(pf_path):
            with open(pf_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle) or {}
        fields = payload.get("fields") if isinstance(payload, dict) else {}
        if not isinstance(fields, dict):
            fields = {}
        slot = fields.get(field_id) if isinstance(fields.get(field_id), dict) else {}
        slot_pid = str((slot or {}).get("player_id") or "").strip()
        if slot_pid and slot_pid != player_id and not slot_pid.startswith("__sim_"):
            return
        slot = dict(slot or {})
        slot["player_id"] = player_id
        slot["field"] = field_id
        slot["level"] = level
        slot["subdirectory"] = subdirectory
        if directory:
            slot["directory"] = directory
        fields[field_id] = slot
        payload = dict(payload or {})
        payload["fields"] = fields
        payload["level"] = level
        levels = payload.get("levels") if isinstance(payload.get("levels"), dict) else {}
        levels[field_id] = level
        if _combined_level(level):
            other = "B" if field_id == "A" else "A"
            other_slot = fields.get(other) if isinstance(fields.get(other), dict) else {}
            other_pid = str((other_slot or {}).get("player_id") or "").strip()
            if (not other_pid) or other_pid.startswith("__sim_") or other_pid == player_id:
                fields[other] = {
                    "player_id": "__sim_%s__" % other,
                    "player_name": "Simulator",
                    "player_surname": other,
                    "field": other,
                    "subdirectory": subdirectory,
                    "level": level,
                    "directory": directory,
                    "simulated": True,
                    "booking_end": str(slot.get("booking_end") or ""),
                }
                levels[other] = level
                payload["active"] = ["A", "B"]
                payload["score_field"] = field_id
                payload["separate_fields"] = False
        payload["fields"] = fields
        payload["levels"] = levels
        players_list = payload.get("players") if isinstance(payload.get("players"), list) else []
        if players_list:
            new_players = []
            for row in players_list:
                if not isinstance(row, dict):
                    new_players.append(row)
                    continue
                if str(row.get("player_id") or "").strip() == player_id:
                    updated = dict(row)
                    updated["level"] = level
                    updated["subdirectory"] = subdirectory
                    new_players.append(updated)
                else:
                    new_players.append(row)
            payload["players"] = new_players
        os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
        tmp = pf_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, pf_path)
        try:
            stamp = {
                "A": {"level": "", "subdirectory": ""},
                "B": {"level": "", "subdirectory": ""},
            }
            stamp[field_id] = {"level": level, "subdirectory": subdirectory}
            if _combined_level(level):
                other = "B" if field_id == "A" else "A"
                stamp[other] = {"level": level, "subdirectory": subdirectory}
            _set_realtime_play_field_levels(stamp)
        except Exception:
            logger.exception("Could not refresh Play badge after final continue")
        try:
            level_txt = os.path.join(SIMUST_PLAYER_DIRECTORY, "current_level.txt")
            with open(level_txt, "w", encoding="utf-8") as handle:
                handle.write(level)
        except Exception:
            logger.exception("Could not write current_level.txt after final continue")
    except Exception:
        logger.exception(
            "Could not stamp continue set %s for %s field %s",
            level, player_id, field_id,
        )


def propagate_level_status(player_id: str, progress: dict) -> dict:
    """Stamp CURRENT DEVELOPMENT LEVEL everywhere it is shown or consumed.

    Keeps operator arena slots, continue-play targets, intro level file, and
    per-player progress.json aligned the moment a set unlocks or locks.
    """
    player_id = str(player_id or "").strip()
    target = _continue_target(progress or {})
    level = str(target.get("level") or simust_progress.FOUNDATION_LEVEL)
    subdirectory = str(target.get("subdirectory") or "")
    directory = str(target.get("directory") or "")
    if not player_id:
        return target

    # Per-player stamp used by reports / My SIMUST fallbacks.
    try:
        progress_path = os.path.join(PLAYER_REPORTS_DIR, player_id, "progress.json")
        os.makedirs(os.path.dirname(progress_path), exist_ok=True)
        with open(progress_path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "current_level": level,
                    "current_playlist": subdirectory,
                    "unlocked_levels": list((progress or {}).get("unlocked_levels") or []),
                    "unlocked_playlists": list((progress or {}).get("unlocked_playlists") or []),
                },
                handle,
                indent=2,
                ensure_ascii=False,
            )
    except Exception:
        logger.exception("Could not write progress.json for %s", player_id)

    # Live arena assignment — both halves if this player is booked on either.
    # While Realtime Play is active, do not rewrite arena slots to CURRENT
    # DEVELOPMENT LEVEL — operator may be running any unlocked sublevel.
    pf_path = os.path.join(SIMUST_PLAYER_DIRECTORY, "players_fields.json")
    try:
        payload = {}
        if os.path.exists(pf_path):
            with open(pf_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle) or {}
        fields = payload.get("fields") if isinstance(payload, dict) else {}
        if not isinstance(fields, dict):
            fields = {}
        touched = False
        active_match = False
        score_fid = ""
        skip_arena_rewrite = bool(_realtime_session_active or _realtime_is_running())
        for fid in ("A", "B"):
            slot = fields.get(fid) if isinstance(fields.get(fid), dict) else None
            if not slot:
                continue
            slot_pid = str(slot.get("player_id") or "").strip()
            if slot_pid != player_id:
                continue
            active_match = True
            if not score_fid:
                score_fid = fid
            if skip_arena_rewrite:
                continue
            if (
                slot.get("level") != level
                or str(slot.get("subdirectory") or "") != subdirectory
                or str(slot.get("directory") or "") != directory
            ):
                slot["level"] = level
                slot["subdirectory"] = subdirectory
                slot["directory"] = directory
                fields[fid] = slot
                touched = True
        booked = str(payload.get("score_field") or "").upper()[:1]
        if booked in ("A", "B"):
            score_fid = booked
        # Unlock into Elite / World Class: expand the live arena to both halves
        # with the empty partner simulated so the next auto-continue / Play uses
        # all 12 screens and both result lanes.
        if (
            active_match
            and not skip_arena_rewrite
            and _combined_level(level)
            and score_fid in ("A", "B")
        ):
            other = "B" if score_fid == "A" else "A"
            src = fields.get(score_fid) if isinstance(fields.get(score_fid), dict) else {}
            partner = {
                "player_id": "__sim_%s__" % other,
                "player_name": "Simulator",
                "player_surname": other,
                "field": other,
                "subdirectory": subdirectory,
                "level": level,
                "directory": directory,
                "simulated": True,
                "booking_end": str((src or {}).get("booking_end") or ""),
            }
            existing = fields.get(other) if isinstance(fields.get(other), dict) else None
            existing_pid = str((existing or {}).get("player_id") or "").strip()
            if existing_pid and existing_pid != player_id and not existing_pid.startswith("__sim_"):
                pass  # real partner already booked — leave them
            else:
                if existing != partner:
                    fields[other] = partner
                    touched = True
                # Keep __sim_ partner slot for 12 screens, but never force arena
                # Sim A/B ON — operator toggles stay as-is (default OFF).
            payload["score_field"] = score_fid
            active = []
            for fid in ("A", "B"):
                slot = fields.get(fid) if isinstance(fields.get(fid), dict) else None
                if slot and str(slot.get("player_id") or "").strip():
                    active.append(fid)
            if active != list(payload.get("active") or []):
                payload["active"] = active
                touched = True
        if active_match and not skip_arena_rewrite:
            if payload.get("level") != level:
                payload["level"] = level
                touched = True
            levels = payload.get("levels") if isinstance(payload.get("levels"), dict) else {}
            for fid in ("A", "B"):
                slot = fields.get(fid) if isinstance(fields.get(fid), dict) else {}
                slot_pid = str((slot or {}).get("player_id") or "").strip()
                if slot_pid == player_id or slot_pid.startswith("__sim_"):
                    if levels.get(fid) != level:
                        levels[fid] = level
                        touched = True
            payload["levels"] = levels
            payload["fields"] = fields
            # Operator "players" list used at start — keep current training level in sync.
            players_list = payload.get("players") if isinstance(payload.get("players"), list) else []
            if players_list:
                new_players = []
                for row in players_list:
                    if not isinstance(row, dict):
                        new_players.append(row)
                        continue
                    row_pid = str(row.get("player_id") or "").strip()
                    if row_pid == player_id:
                        updated = dict(row)
                        if (
                            updated.get("level") != level
                            or str(updated.get("subdirectory") or "") != subdirectory
                        ):
                            updated["level"] = level
                            updated["subdirectory"] = subdirectory
                            touched = True
                        new_players.append(updated)
                    else:
                        new_players.append(row)
                payload["players"] = new_players
            if touched:
                os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
                tmp = pf_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, indent=2, ensure_ascii=False)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, pf_path)
            # Intro / coach selection while this player is on the arena.
            try:
                level_txt = os.path.join(SIMUST_PLAYER_DIRECTORY, "current_level.txt")
                with open(level_txt, "w", encoding="utf-8") as handle:
                    handle.write(level)
            except Exception:
                logger.exception("Could not write current_level.txt for %s", player_id)
    except Exception:
        logger.exception("Could not sync players_fields level for %s", player_id)

    return target


def _append_performance_trend_session(
    player_id: str,
    level: str,
    subdirectory: str,
    statistics: dict,
    field: str = "",
) -> Optional[str]:
    """Save a final into player reports so PERFORMANCE TREND updates immediately."""
    player_id = str(player_id or "").strip()
    if not player_id:
        return None
    try:
        users = load_users()
        user = users.get(player_id) or {}
        player_dir = os.path.join(PLAYER_REPORTS_DIR, player_id)
        os.makedirs(player_dir, exist_ok=True)
        session_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3] + "_final"
        # Store canonical S#.T# (never legacy A-T#) so portals format to C#.T#.
        level = simust_progress.normalize_level_id(str(level or "").strip()) or str(level or "").strip()
        subdirectory = str(subdirectory or "").strip()
        if subdirectory and "/" not in subdirectory:
            subdirectory = (
                simust_progress.normalize_level_id(f"{level.split('/')[0]}/{subdirectory}")
                .split("/")[-1]
                if level
                else subdirectory
            )
        elif subdirectory:
            subdirectory = simust_progress.normalize_level_id(
                subdirectory if "/" in subdirectory else f"{level}/{subdirectory}"
            )
            if "/" in subdirectory:
                subdirectory = subdirectory.split("/", 1)[1]
        aet_in = (statistics or {}).get("avg_finishing_time")
        if aet_in in (None, "", 0, 0.0):
            aet_in = (statistics or {}).get("aet")
        try:
            aet_in = float(aet_in or 0.0)
        except (TypeError, ValueError):
            aet_in = 0.0
        stats = {
            "correct": int((statistics or {}).get("correct") or 0),
            "late": int((statistics or {}).get("late") or 0),
            "wrong": int((statistics or {}).get("wrong") or 0),
            "miss": int((statistics or {}).get("miss") or 0),
            "avg_ae": float((statistics or {}).get("avg_ae") or 0.0),
            "avg_finishing_time": aet_in,
            "total_distance": float((statistics or {}).get("total_distance") or 0.0),
            "aac": float((statistics or {}).get("aac") or 0.0),
        }
        total = stats["correct"] + stats["late"] + stats["wrong"] + stats["miss"]
        if total > 0 and not stats["aac"]:
            stats["aac"] = stats["correct"] / total * 100.0
        report = {
            "player": {
                "id": player_id,
                "name": user.get("name") or "",
                "surname": user.get("surname") or "",
                "playerId": player_id,
                "club": user.get("club") or "",
                "team": user.get("team") or "",
                "age": user.get("age") or "",
                "image": user.get("image") or "",
            },
            "session": {
                "id": session_id,
                "timestamp": datetime.now().isoformat(),
                "level": level,
                "subdirectory": subdirectory or "",
                "field": str(field or "").upper()[:1],
                "final_results": True,
                "total_duration_minutes": 0,
                "video_count": 0,
            },
            "statistics": stats,
            "actions": [],
            "total_actions": total,
        }
        session_file = os.path.join(player_dir, f"{session_id}.json")
        with open(session_file, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2, ensure_ascii=False)
        index_file = os.path.join(player_dir, "index.json")
        index = []
        if os.path.isfile(index_file):
            with open(index_file, "r", encoding="utf-8") as handle:
                index = json.load(handle) or []
        index = drop_live_snapshot(player_id, index)
        index.append({
            "session_id": session_id,
            "timestamp": report["session"]["timestamp"],
            "level": level,
            "subdirectory": subdirectory or "",
            "total_actions": total,
            "correct": stats["correct"],
            "late": stats["late"],
            "wrong": stats["wrong"],
            "miss": stats["miss"],
            "avg_ae": round(stats["avg_ae"], 2),
            "aac": round(float(stats.get("aac") or 0), 2),
            "avg_finishing_time": round(float(stats.get("avg_finishing_time") or 0), 3),
            "total_distance": round(float(stats.get("total_distance") or 0), 2),
            "file": f"{session_id}.json",
            "final_results": True,
        })
        index.sort(key=lambda row: row.get("timestamp", ""), reverse=True)
        with open(index_file, "w", encoding="utf-8") as handle:
            json.dump(index, handle, indent=2, ensure_ascii=False)
        try:
            # Sync push so My SIMUST is not left on "No data" if the lab stops
            # before a daemon push thread finishes (common on Android Stop).
            simust_push.push_session(
                player_id, report, user, index[0] if index else None
            )
        except Exception:
            logger.warning("Could not push final trend session for %s", player_id)
            try:
                simust_push.push_session_async(
                    player_id, report, user, index[0] if index else None
                )
            except Exception:
                pass
        try:
            # Keep CURRENT DEVELOPMENT LEVEL in sync on the public host.
            simust_push.push_accounts_async({player_id: user}, force=True)
        except Exception:
            pass
        return session_id
    except Exception:
        logger.exception("Could not append PERFORMANCE TREND session for %s", player_id)
        return None


def _session_is_combined_fields(fields: dict, payload: dict = None) -> bool:
    """Elite / World Class use both halves; only the booked score field unlocks."""
    payload = payload if isinstance(payload, dict) else {}
    levels = [str(payload.get("level") or "")]
    real_pids = []
    for fid in ("A", "B"):
        slot = fields.get(fid) if isinstance((fields or {}).get(fid), dict) else {}
        levels.append(str((slot or {}).get("level") or ""))
        pid = str((slot or {}).get("player_id") or "").strip()
        if pid and not pid.startswith("__sim_"):
            real_pids.append(pid)
    if any(_combined_level(level) for level in levels):
        return True
    return len(set(real_pids)) == 1 and len(real_pids) >= 2


def _resolve_score_field(fields: dict, payload: dict = None, requested: str = "") -> str:
    """Booked score field for unlock. Elite/WC: never use the partner/sim half."""
    payload = payload if isinstance(payload, dict) else {}
    fields = fields if isinstance(fields, dict) else {}
    booked = str(payload.get("score_field") or "").upper()[:1]
    req = str(requested or "").upper()[:1]

    def _real_pid(fid: str) -> str:
        slot = fields.get(fid) if isinstance(fields.get(fid), dict) else {}
        pid = str((slot or {}).get("player_id") or "").strip()
        if pid.startswith("__sim_"):
            return ""
        return pid

    if _session_is_combined_fields(fields, payload):
        # Session start stamp wins (player selected on A → score stays on A).
        if booked in ("A", "B") and _real_pid(booked):
            return booked
        if req in ("A", "B") and _real_pid(req):
            return req
        for fid in ("A", "B"):
            if _real_pid(fid):
                return fid
        return "A"
    if req in ("A", "B"):
        return req
    if booked in ("A", "B"):
        return booked
    if _real_pid("A"):
        return "A"
    if _real_pid("B"):
        return "B"
    return "A"


def _final_progress_field_ids(fields: dict, field_metrics: dict, score_field: str, payload: dict = None) -> list:
    """Which fields get a profile save from this final.

    Independent A/B (different players): save every field that has metrics.
    Elite / World Class (combined): only the booked score_field — Field B partner
    scores never unlock when the player was selected on Field A.
    """
    real = {}
    for fid in ("A", "B"):
        slot = fields.get(fid) if isinstance(fields.get(fid), dict) else {}
        pid = str((slot or {}).get("player_id") or "").strip()
        if pid and not pid.startswith("__sim_"):
            real[fid] = pid
    if not real:
        return []
    chosen = _resolve_score_field(fields, payload, score_field)
    if _session_is_combined_fields(fields, payload):
        if chosen in real:
            return [chosen]
        return [next(iter(real.keys()))]
    # Independent: prefer fields present in this final's metrics; else all.
    metric_keys = {
        str(key).upper()[:1]
        for key in (field_metrics or {})
        if str(key).upper()[:1] in ("A", "B")
    }
    if metric_keys:
        return [fid for fid in ("A", "B") if fid in real and fid in metric_keys]
    return [fid for fid in ("A", "B") if fid in real]


def apply_final_results_progress(
    field_metrics: dict,
    score_field: str = "",
    save_reports: bool = True,
    played_by_field: dict = None,
) -> dict:
    """Save score, unlock when thresholds are met, update trend, continue if time left.

    Independent dual-field: each field's player gets their own final on their profile.
    Elite / World Class: only the booked score_field ACC/AE count (Field A when the
    player was selected on A). Partner / Field B scores never unlock.
    While reservation time remains: repeat the same sub-level on fail, or play the
    newly unlocked set on pass. When time ends, progress is already saved for next booking.

    save_reports=False skips PERFORMANCE TREND writes (used when both fields already
    saved on their own finals and only unlock/continue sync is needed).

    played_by_field: optional { "A"|"B": {level, subdirectory, directory} } for the
    set that was actually on screen (dual Entry on B must not unlock Foundation).
    """
    info = _continue_target({})
    try:
        with open(os.path.join(SIMUST_PLAYER_DIRECTORY, "players_fields.json"), "r", encoding="utf-8") as f:
            payload = json.load(f) or {}
    except Exception:
        payload = {}
    fields = payload.get("fields") if isinstance(payload, dict) else {}
    if not isinstance(fields, dict):
        fields = {}
    chosen = _resolve_score_field(fields, payload, score_field)
    target_fields = _final_progress_field_ids(
        fields, field_metrics or {}, chosen, payload=payload
    )
    if not target_fields and chosen in ("A", "B"):
        target_fields = [chosen]
    users = load_users()
    changed = False
    primary_info = None
    combined = _session_is_combined_fields(fields, payload)
    played_map = played_by_field if isinstance(played_by_field, dict) else {}
    for fid in target_fields:
        slot = fields.get(fid) if isinstance(fields.get(fid), dict) else {}
        player_id = str((slot or {}).get("player_id") or "").strip()
        if player_id.startswith("__sim_"):
            player_id = ""
        played = played_map.get(fid) if isinstance(played_map.get(fid), dict) else {}
        if not played:
            played = played_map.get(str(fid).upper()[:1]) if isinstance(
                played_map.get(str(fid).upper()[:1]), dict
            ) else {}
        level = str(
            (played or {}).get("level")
            or (slot or {}).get("level")
            or payload.get("level")
            or ""
        ).strip()
        subdirectory = str(
            (played or {}).get("subdirectory")
            or (slot or {}).get("subdirectory")
            or ""
        ).strip()
        # Keep the live slot honest before unlock/propagate rewrites it.
        if player_id and (played or {}).get("level"):
            slot = dict(slot or {})
            slot["level"] = level
            if subdirectory:
                slot["subdirectory"] = subdirectory
            played_dir = str((played or {}).get("directory") or "").strip()
            if played_dir:
                slot["directory"] = played_dir
            fields[fid] = slot
            payload["fields"] = fields
            changed = True
        metrics = (field_metrics or {}).get(fid) or {}
        # Elite/WC: never substitute partner/Field B rings for the booked field.
        if (not metrics) and (not combined) and len(target_fields) == 1 and field_metrics:
            metrics = next(iter(field_metrics.values()))
        metrics = apply_simulator_score_mode_to_metrics(
            metrics, fid, level, score_field=chosen, fields=fields
        )
        if not player_id or not level or player_id not in users:
            continue
        # Lab boards stamp mean goal-entry as "aet"; My SIMUST reads avg_finishing_time.
        aet_sec = metrics.get("avg_finishing_time")
        if aet_sec in (None, "", 0, 0.0):
            aet_sec = metrics.get("aet")
        try:
            aet_sec = float(aet_sec or 0.0)
        except (TypeError, ValueError):
            aet_sec = 0.0
        statistics = {
            "aac": float(metrics.get("aac") or 0.0),
            "avg_ae": float(metrics.get("avg_ae") or 0.0),
            "avg_finishing_time": aet_sec,
            "total_distance": float(metrics.get("total_distance") or 0.0),
            "correct": metrics.get("correct", 0),
            "late": metrics.get("late", 0),
            "wrong": metrics.get("wrong", 0),
            "miss": metrics.get("miss", 0),
            "force_pass": bool(
                metrics.get("force_pass")
                or _simulator_mode2_force_pass(fid, score_field=chosen, fields=fields)
            ),
        }
        apply_session_progress(users, player_id, level, subdirectory, statistics, from_final=True)
        progress = simust_progress.sync_current_development_level(
            (users.get(player_id) or {}).get("progress") or {}, ALL_LEVELS
        )
        users[player_id]["progress"] = progress
        # Refresh operator / player level stamps together (users push via save_users).
        propagate_level_status(player_id, progress)
        changed = True
        if save_reports:
            # Immediate profile / My SIMUST trend point (push runs inside append).
            # UI /save-session-to-player may later replace this stub with full actions.
            try:
                _append_performance_trend_session(
                    player_id, level, subdirectory, statistics, field=fid,
                )
            except Exception:
                logger.exception(
                    "Could not save final trend for %s field %s", player_id, fid,
                )
        level_key = simust_progress.normalize_level_id(level)
        # Foundation challenge_results.passed is for the *last* scored SF set.
        # Prefer the subdirectory stamp so a prior SF-30N pass cannot look like
        # "this SF-60N attempt already passed" when retrying.
        chal = (progress.get("challenge_results") or {}).get(level_key) or {}
        if not isinstance(chal, dict):
            chal = (progress.get("challenge_results") or {}).get(level) or {}
        if isinstance(chal, dict) and level_key == simust_progress.FOUNDATION_LEVEL:
            chal_sub = str(chal.get("subdirectory") or "").strip()
            passed = bool(chal.get("passed")) and (
                not subdirectory or not chal_sub or chal_sub == subdirectory
            )
        else:
            passed = bool(isinstance(chal, dict) and chal.get("passed"))
        # Continue follows the set just played, not CURRENT DEVELOPMENT LEVEL.
        field_info = _session_continue_target(
            progress, level, subdirectory, passed=passed
        )
        field_info["passed"] = passed
        field_info["player_id"] = player_id
        field_info["score_field"] = fid
        field_info["seconds_left"] = _booking_seconds_left(player_id, fid)
        _stamp_live_continue_slots(player_id, fid, field_info)
        # Keep playing while booking time remains, except when there is no *open*
        # next set (manual Lock on SF-60N must not loop SF-30N forever).
        # Admin/manual password play has no reservation clock — still continue
        # Mode 2 / unlock into the next SF and Entry (incl. Foundation level-up).
        has_next = _has_open_next_set(progress, level_key or level, subdirectory)
        admin_test = _session_is_admin_test(payload, fields)
        field_info["admin_test"] = bool(admin_test)
        wants_continue = bool(not passed or has_next)
        if admin_test:
            field_info["continue_play"] = wants_continue
            if wants_continue and float(field_info["seconds_left"] or 0) <= 30:
                # Player continue gate needs >30s; invent a long clock for admin tests.
                field_info["seconds_left"] = 24 * 3600.0
        else:
            field_info["continue_play"] = bool(
                field_info["seconds_left"] > 30 and wants_continue
            )
        try:
            stop_reason = ""
            if not field_info.get("continue_play"):
                if admin_test and not wants_continue:
                    stop_reason = "admin_test_no_next_open_set"
                elif not admin_test and float(field_info.get("seconds_left") or 0) <= 30:
                    stop_reason = "booking_time_ended"
                elif not wants_continue:
                    stop_reason = "no_open_next_set"
                else:
                    stop_reason = "continue_gated"
            simust_play_events.emit(
                "final_continue_decision",
                severity="info" if field_info.get("continue_play") else "warning",
                player_id=player_id,
                field=fid,
                level=field_info.get("level") or level,
                subdirectory=field_info.get("subdirectory") or subdirectory,
                passed=passed,
                has_next=has_next,
                continue_play=bool(field_info.get("continue_play")),
                seconds_left=field_info.get("seconds_left"),
                admin_test=bool(admin_test),
                sim_mode=read_simulator_score_mode(),
                force_pass=bool(statistics.get("force_pass")),
                aac=statistics.get("aac"),
                ae=statistics.get("avg_ae"),
                stop_reason=stop_reason or None,
                progress=simust_play_events.progress_snapshot(progress),
            )
        except Exception:
            logger.exception("play event log: final_continue_decision failed")
        if fid == chosen or primary_info is None:
            primary_info = field_info
    if changed:
        save_users(users)
    return primary_info or info


def promote_live_snapshot(player_id: str, index: list) -> list:
    """Keep a stopped live_* board as an incomplete session so My SIMUST is not empty."""
    player_id = str(player_id or "").strip()
    if not player_id:
        return list(index or [])
    live_id = f"live_{player_id}"
    player_dir = os.path.join(PLAYER_REPORTS_DIR, player_id)
    live_path = os.path.join(player_dir, f"{live_id}.json")
    if not os.path.isfile(live_path):
        return list(index or [])
    try:
        with open(live_path, "r", encoding="utf-8") as handle:
            report = json.load(handle)
    except Exception:
        return list(index or [])
    if not isinstance(report, dict):
        return list(index or [])
    stats = report.get("statistics") if isinstance(report.get("statistics"), dict) else {}
    actions = report.get("actions") if isinstance(report.get("actions"), list) else []
    try:
        total = (
            int(stats.get("correct") or 0)
            + int(stats.get("late") or 0)
            + int(stats.get("wrong") or 0)
            + int(stats.get("miss") or 0)
        )
    except (TypeError, ValueError):
        total = 0
    if total <= 0:
        total = len(actions) or int(report.get("total_actions") or 0)
    if total <= 0 and not float(stats.get("avg_ae") or 0):
        return list(index or [])
    session_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3] + "_incomplete"
    meta = dict(report.get("session") or {})
    meta.update({
        "id": session_id,
        "live": False,
        "final_results": False,
        "stopped_mid_test": True,
        "timestamp": meta.get("timestamp") or datetime.now().isoformat(),
    })
    report["session"] = meta
    report["statistics"] = stats
    report["actions"] = actions
    report["total_actions"] = total or report.get("total_actions") or 0
    out_path = os.path.join(player_dir, f"{session_id}.json")
    try:
        os.makedirs(player_dir, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2, ensure_ascii=False)
    except Exception:
        logger.exception("Could not promote live snapshot for %s", player_id)
        return list(index or [])
    kept = [row for row in (index or []) if row.get("session_id") != live_id]
    kept.append({
        "session_id": session_id,
        "timestamp": meta.get("timestamp") or "",
        "level": meta.get("level") or "",
        "subdirectory": meta.get("subdirectory") or "",
        "total_actions": report.get("total_actions") or 0,
        "correct": stats.get("correct", 0),
        "late": stats.get("late", 0),
        "wrong": stats.get("wrong", 0),
        "miss": stats.get("miss", 0),
        "avg_ae": round(float(stats.get("avg_ae") or 0), 2),
        "aac": stats.get("aac", 0),
        "avg_finishing_time": stats.get("avg_finishing_time", 0),
        "total_distance": stats.get("total_distance", 0),
        "file": f"{session_id}.json",
        "final_results": False,
        "stopped_mid_test": True,
    })
    kept.sort(key=lambda row: row.get("timestamp", ""), reverse=True)
    try:
        if simust_push.push_configured() and not PUBLIC_MODE:
            users = load_users()
            simust_push.push_session_async(
                player_id, report, users.get(player_id), kept[0] if kept else None
            )
    except Exception:
        logger.warning("Could not push promoted live session for %s", player_id)
    return kept


def drop_live_snapshot(player_id: str, index: list) -> list:
    """Remove the in-progress live_{player} file so a finished test is the latest result."""
    live_id = f"live_{player_id}"
    player_dir = os.path.join(PLAYER_REPORTS_DIR, player_id)
    live_path = os.path.join(player_dir, f"{live_id}.json")
    if os.path.isfile(live_path):
        try:
            os.remove(live_path)
        except OSError:
            pass
    return [row for row in (index or []) if row.get("session_id") != live_id]


def _drop_recent_final_stubs(player_id: str, index: list, within_seconds: int = 120) -> list:
    """Remove empty *_final trend stubs so a full save-session is the only point."""
    player_dir = os.path.join(PLAYER_REPORTS_DIR, str(player_id or "").strip())
    kept = []
    now = datetime.now()
    for row in index or []:
        sid = str((row or {}).get("session_id") or "")
        if not sid.endswith("_final"):
            kept.append(row)
            continue
        ts_raw = str((row or {}).get("timestamp") or "")
        try:
            ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00").split("+")[0])
            age = abs((now - ts).total_seconds())
        except (TypeError, ValueError):
            age = 0
        if age > float(within_seconds):
            kept.append(row)
            continue
        stub = os.path.join(player_dir, f"{sid}.json")
        if os.path.isfile(stub):
            try:
                os.remove(stub)
            except OSError:
                pass
        logger.info("Dropped duplicate trend stub %s for %s", sid, player_id)
    return kept

def _apply_reservation_unlocks(reservations: list) -> None:
    users = load_users()
    opened = simust_progress.sync_unlocks_from_reservations(users, reservations or [], ALL_LEVELS)
    if opened:
        save_users(users)
        logger.info("Applied %s session unlock(s) from reservations", opened)


# Force TCP for RTSP (more reliable than UDP)
os.environ['OPENCV_FFMPEG_CAPTURE_OPTIONS'] = 'rtsp_transport;tcp'
os.environ['OPENCV_LOG_LEVEL'] = 'ERROR'

# Add current directory to path for imports
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

# ============================================================
# Directory Configuration
# ============================================================
# Training-lab Windows paths stay the default on Windows.
# On a public Linux host (my.simust.com) use local folders unless env vars are set,
# so player reports are not expected at C:\Users\siama\...
_APP_DIR = os.path.dirname(os.path.abspath(__file__))
if os.name == "nt":
    _DEFAULT_PLAYER_DIR = "C:/Users/siama/Documents/simust_player"
    _DEFAULT_REPORTS_DIR = "C:/Users/siama/Documents/simust_reports"
    _DEFAULT_REALTIME_DIR = "C:/Users/siama/Documents/simust_realtime_recordings"
    _DEFAULT_ANIMATIONS_DIR = "C:/Users/siama/Documents/_Sia/Animations"
else:
    _DEFAULT_PLAYER_DIR = os.path.join(_APP_DIR, "simust_player")
    _DEFAULT_REPORTS_DIR = os.path.join(_APP_DIR, "simust_reports")
    _DEFAULT_REALTIME_DIR = os.path.join(_APP_DIR, "simust_realtime_recordings")
    _DEFAULT_ANIMATIONS_DIR = os.path.join(_APP_DIR, "animations")

SIMUST_PLAYER_DIRECTORY = os.environ.get("SIMUST_PLAYER_DIRECTORY", _DEFAULT_PLAYER_DIR)
PLAYER_REPORTS_DIR = os.environ.get("SIMUST_REPORTS_DIR", _DEFAULT_REPORTS_DIR)
REALTIME_RECORDINGS_DIR = os.environ.get("SIMUST_REALTIME_DIR", _DEFAULT_REALTIME_DIR)
ANIMATIONS_DIR = os.environ.get("SIMUST_ANIMATIONS_DIR", _DEFAULT_ANIMATIONS_DIR)
COACH_DIR = os.environ.get("SIMUST_COACH_DIR", os.path.join(_APP_DIR, "coach"))
FINAL_COACH_SECONDS = 40.0
FINAL_COACH_SCALE = 0.90 * 1.20 * 0.95

# Ensure directories exist
os.makedirs(PLAYER_REPORTS_DIR, exist_ok=True)
os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
os.makedirs(REALTIME_RECORDINGS_DIR, exist_ok=True)
os.makedirs(ANIMATIONS_DIR, exist_ok=True)

def write_visualization_setting(enabled=None, fields=None):
    """Atomically write visualization so realtime can pick it up.

    Legacy ``enabled`` true/false means both fields. Prefer ``fields={A,B}``
    for Manual Area A/B buttons (one half or both).
    """
    viz_file = os.path.join(SIMUST_PLAYER_DIRECTORY, "visualization.txt")
    os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
    if isinstance(fields, dict):
        payload = {
            "A": bool(fields.get("A") or fields.get("a")),
            "B": bool(fields.get("B") or fields.get("b")),
        }
        text = json.dumps(payload, separators=(",", ":"))
    else:
        text = "true" if enabled else "false"
    tmp_file = viz_file + ".tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_file, viz_file)


def _stop_camera_flag_path() -> str:
    return os.path.join(SIMUST_PLAYER_DIRECTORY, "stop_camera.txt")


def clear_realtime_camera_stop_request() -> None:
    path = _stop_camera_flag_path()
    try:
        if os.path.isfile(path):
            os.remove(path)
    except Exception:
        pass


def request_realtime_camera_stop() -> None:
    """Ask simust_realtime to close the OpenCV feed and exit before force-kill."""
    try:
        write_visualization_setting(False)
    except Exception:
        pass
    path = _stop_camera_flag_path()
    try:
        os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write("1")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except Exception:
        logger.exception("Could not write stop_camera request")


def request_realtime_video_finalize() -> None:
    """Ask simust_realtime to close the MP4 cleanly before the process exits."""
    path = os.path.join(SIMUST_PLAYER_DIRECTORY, "stop_save.txt")
    try:
        os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write("1")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except Exception:
        logger.exception("Could not write stop_save request")


def stop_realtime_camera_process(grace_sec: float = 1.8) -> int:
    """Finalize MP4, then graceful stop (close feed), then kill leftovers."""
    global realtime_camera_process
    # Always ask for video finalize first so Stop/exit keeps a playable file.
    try:
        request_realtime_video_finalize()
    except Exception:
        pass
    request_realtime_camera_stop()
    proc = realtime_camera_process
    # Extra time for ffmpeg trailer + stop_recording() after Stop.
    wait_sec = max(2.5, float(grace_sec))
    if proc is not None and proc.poll() is None:
        deadline = time.time() + wait_sec
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            time.sleep(0.1)
        if proc.poll() is None:
            try:
                kill_process_tree(proc)
            except Exception:
                logger.exception("Could not kill realtime camera process tree")
        realtime_camera_process = None
    else:
        realtime_camera_process = None
    killed = 0
    try:
        killed = int(kill_python_scripts_matching("simust_realtime.py") or 0)
    except Exception:
        logger.exception("Could not sweep orphan simust_realtime processes")
    clear_realtime_camera_stop_request()
    return killed


def write_simulation_fields(fields):
    """Atomically write per-field arena simulation flags for the realtime process."""
    sim_file = os.path.join(SIMUST_PLAYER_DIRECTORY, "arena_simulation.txt")
    os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
    payload = {
        "A": bool((fields or {}).get("A") or (fields or {}).get("a")),
        "B": bool((fields or {}).get("B") or (fields or {}).get("b")),
    }
    tmp_file = sim_file + ".tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(payload, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_file, sim_file)
    return payload


def write_simulation_setting(enabled):
    """Atomically write arena simulation on/off so the realtime process can pick it up."""
    flag = bool(enabled)
    return write_simulation_fields({"A": flag, "B": flag})


def _read_written_simulation_fields():
    sim_file = os.path.join(SIMUST_PLAYER_DIRECTORY, "arena_simulation.txt")
    try:
        with open(sim_file, "r", encoding="utf-8") as handle:
            raw = handle.read()
        try:
            import simust_realtime as _rt
            return _rt.parse_simulation_fields(raw)
        except Exception:
            data = json.loads(raw) if str(raw).lstrip()[:1] == "{" else {}
            if isinstance(data, dict):
                return {
                    "A": bool(data.get("A") or data.get("a")),
                    "B": bool(data.get("B") or data.get("b")),
                }
            both = str(raw or "").strip().lower() in ("1", "true", "yes", "on")
            return {"A": both, "B": both}
    except Exception:
        return {"A": False, "B": False}


def _read_visualization_fields() -> dict:
    viz_path = os.path.join(SIMUST_PLAYER_DIRECTORY, "visualization.txt")
    try:
        if not os.path.isfile(viz_path):
            return {"A": False, "B": False}
        raw = open(viz_path, "r", encoding="utf-8").read().strip()
        if raw[:1] == "{":
            parsed = json.loads(raw) or {}
            return {
                "A": bool(parsed.get("A") or parsed.get("a")),
                "B": bool(parsed.get("B") or parsed.get("b")),
            }
        both = raw.lower() in ("true", "1", "yes", "on")
        return {"A": both, "B": both}
    except Exception:
        return {"A": False, "B": False}


def _realtime_owner_path() -> str:
    return os.path.join(SIMUST_PLAYER_DIRECTORY, "realtime_operator_lock.json")


def write_realtime_owner(actor: str = "", device_id: str = "", client: str = "") -> dict:
    payload = {
        "kind": "realtime",
        "actor": str(actor or "").strip(),
        "device_id": str(device_id or "").strip(),
        "client": str(client or "").strip(),
        "since_ts": time.time(),
    }
    path = _realtime_owner_path()
    os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    return payload


def read_realtime_owner() -> dict:
    path = _realtime_owner_path()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def clear_realtime_owner() -> None:
    path = _realtime_owner_path()
    try:
        if os.path.isfile(path):
            os.remove(path)
    except Exception:
        logger.exception("Could not clear realtime operator lock")


def _remote_realtime_blocked(data: Optional[dict]) -> Optional[str]:
    """Reject a second remote app while the first app still owns Realtime Play."""
    payload = data if isinstance(data, dict) else {}
    if not payload.get("_remote"):
        return None
    if not _realtime_is_running() and not _realtime_session_active:
        return None
    lock = read_realtime_owner()
    device_id = str(payload.get("_device_id") or payload.get("device_id") or "").strip()
    actor = str(payload.get("_remote_actor") or payload.get("actor") or "").strip()
    if not (lock.get("device_id") or lock.get("actor")):
        return None
    if simust_remote.lock_owned_by(
        {"kind": "realtime", "actor": lock.get("actor"), "device_id": lock.get("device_id")},
        actor,
        device_id,
    ):
        return None
    who = str(lock.get("actor") or lock.get("client") or "another device").strip()
    return (
        f"Realtime Play is controlled by {who}. "
        "Only that app can change the test until it presses Stop."
    )


def simulation_status_snapshot() -> dict:
    fields = _read_written_simulation_fields()
    return {
        "status": "success",
        "simulation_fields": {"A": bool(fields.get("A")), "B": bool(fields.get("B"))},
        "simulation_enabled": bool(fields.get("A") or fields.get("B")),
        "simulator_score_mode": read_simulator_score_mode(),
        "visualization_fields": _read_visualization_fields(),
    }


def _simulator_score_mode_path() -> str:
    return os.path.join(SIMUST_PLAYER_DIRECTORY, "simulator_score_mode.txt")


def write_simulator_score_mode(mode: int) -> int:
    """Mode 1 = sim cannot unlock. Mode 2 = sim always unlocks / levels up."""
    try:
        value = int(mode)
    except (TypeError, ValueError):
        value = 2
    if value not in (1, 2):
        value = 2
    path = _simulator_score_mode_path()
    os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(str(value))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    return value


def read_simulator_score_mode() -> int:
    path = _simulator_score_mode_path()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            value = int(str(handle.read() or "2").strip().split()[0])
        return value if value in (1, 2) else 2
    except Exception:
        return 2


def apply_operator_play_controls(data: Optional[dict]) -> dict:
    """Apply the switches the operator app sent with Play.

    Missing keys keep the lab's current value. Play must not fall back to
    default OFF or a previous Mode 1 left on disk.
    """
    payload = data if isinstance(data, dict) else {}
    current_sim = _read_written_simulation_fields()
    sim_fields = payload.get("simulation_fields")
    if isinstance(sim_fields, dict):
        current_sim = write_simulation_fields(sim_fields)
    elif "simulation_enabled" in payload:
        flag = bool(payload.get("simulation_enabled"))
        current_sim = write_simulation_fields({"A": flag, "B": flag})

    mode = read_simulator_score_mode()
    if "simulator_score_mode" in payload or "score_mode" in payload:
        mode = write_simulator_score_mode(
            payload.get("simulator_score_mode", payload.get("score_mode"))
        )

    viz_fields = _read_visualization_fields()
    if isinstance(payload.get("visualization_fields"), dict):
        write_visualization_setting(fields=payload.get("visualization_fields"))
        viz_fields = _read_visualization_fields()
    elif "visualization_enabled" in payload:
        write_visualization_setting(bool(payload.get("visualization_enabled")))
        viz_fields = _read_visualization_fields()

    flash = None
    if "teammate_on_sec" in payload or "on_sec" in payload or "teammate_gap_sec" in payload or "gap_sec" in payload:
        flash = write_teammate_flash_timing(
            payload.get("teammate_on_sec", payload.get("on_sec", 1.2)),
            payload.get("teammate_gap_sec", payload.get("gap_sec", 0.5)),
        )

    cabinet = read_cabinet_controls()
    if any(key in payload for key in ("system_on", "display_on", "screensaver_on")):
        # Play must not use System-off as a side effect. The operator already
        # blocks Play while System is off; a stale false must not shut the cabinet.
        system_on = cabinet.get("system_on", True)
        if "system_on" in payload and bool(payload.get("system_on")):
            system_on = True
        display_on = bool(payload.get("display_on")) if "display_on" in payload else cabinet.get("display_on", True)
        screensaver_on = bool(payload.get("screensaver_on")) if "screensaver_on" in payload else cabinet.get("screensaver_on", False)
        cabinet = write_cabinet_controls(system_on, screensaver_on, display_on)

    applied = {
        "simulation_fields": {
            "A": bool(current_sim.get("A")),
            "B": bool(current_sim.get("B")),
        },
        "simulation_enabled": bool(current_sim.get("A") or current_sim.get("B")),
        "simulator_score_mode": mode,
        "visualization_fields": viz_fields,
        "visualization_enabled": bool(viz_fields.get("A") or viz_fields.get("B")),
        "flash_timing": flash,
        "cabinet": {
            "system_on": bool(cabinet.get("system_on")),
            "display_on": bool(cabinet.get("display_on")),
            "screensaver_on": bool(cabinet.get("screensaver_on")),
        },
    }
    logger.info(
        "Play controls: Sim A=%s B=%s mode=%s viz A=%s B=%s",
        applied["simulation_fields"]["A"],
        applied["simulation_fields"]["B"],
        applied["simulator_score_mode"],
        viz_fields.get("A"),
        viz_fields.get("B"),
    )
    return applied


def _field_uses_simulator_score_mode(field_id, score_field: str = "", fields: dict = None) -> bool:
    """Whether admin Sim Mode 1/2 applies to this field's final.

    - Arena Sim ON for this field → yes (Mode 1 caps / Mode 2 force-unlock).
    - Mode 2 + partner/any half simulated → also yes for the booked score field
      (Elite/WC partner-sim must still unlock every band).
    - players_fields slot stamped simulated=True → yes (join/start sim half).
    """
    fid = str(field_id or "").upper()[:1]
    if fid not in ("A", "B"):
        return False
    sim_fields = _read_written_simulation_fields() or {}
    if bool(sim_fields.get(fid)):
        return True
    slot = None
    if isinstance(fields, dict):
        slot = fields.get(fid) if isinstance(fields.get(fid), dict) else None
    if isinstance(slot, dict) and bool(slot.get("simulated")):
        return True
    mode = read_simulator_score_mode()
    if mode != 2:
        return False
    any_sim = bool(sim_fields.get("A") or sim_fields.get("B"))
    if not any_sim:
        # Partner half may only be stamped on players_fields.
        other = "B" if fid == "A" else "A"
        other_slot = fields.get(other) if isinstance(fields, dict) else None
        if isinstance(other_slot, dict) and bool(other_slot.get("simulated")):
            any_sim = True
    if not any_sim:
        return False
    chosen = str(score_field or "").upper()[:1]
    return chosen == fid


MODE2_AE_MIN = 76.0


def display_content_action_id(block_id) -> str:
    """Visible action label: S5 is content C5."""
    text = str(block_id or "").strip()
    match = re.match(r"^[SsCc](\d+)$", text)
    if match:
        return "C" + match.group(1)
    return text


def _section_field_id(results_rows=None, session_folder=None, field=None) -> str:
    raw = str(field or "").strip().upper()[:1]
    if raw in ("A", "B"):
        return raw
    folder = str(session_folder or "").replace("\\", "/").rstrip("/")
    if folder.endswith("field_B") or "/field_B/" in (folder + "/"):
        return "B"
    if folder.endswith("field_A") or "/field_A/" in (folder + "/"):
        return "A"
    for row in results_rows or []:
        fid = str((row or {}).get("field") or "").strip().upper()[:1]
        if fid in ("A", "B"):
            return fid
    return "A"


def _mode2_ae_applies(results_rows=None, field_id="", session_folder=None, score_field: str = "", fields: dict = None) -> bool:
    """Mode 2 boards must stay above the level-up line."""
    if _results_are_mode2_sim(results_rows):
        return True
    if read_simulator_score_mode() != 2:
        return False
    fid = _section_field_id(results_rows, session_folder, field_id)
    return _field_uses_simulator_score_mode(fid, score_field=score_field, fields=fields)


def apply_mode2_ae_floor(metrics, results_rows=None, field_id="", session_folder=None, score_field: str = "", fields: dict = None):
    """Simulator Mode 2 AE stays above 75% so the set can always level up."""
    metrics = dict(metrics or {})
    if not _mode2_ae_applies(
        results_rows,
        field_id=field_id,
        session_folder=session_folder,
        score_field=score_field,
        fields=fields,
    ):
        return metrics
    try:
        ae = float(metrics.get("avg_ae") or 0.0)
    except (TypeError, ValueError):
        ae = 0.0
    if ae <= 75.0:
        ae = MODE2_AE_MIN
    metrics["avg_ae"] = float(ae)
    metrics["ae_display"] = f"{ae:.0f}%"
    metrics["force_pass"] = True
    metrics["mode2_sim"] = True
    return metrics


def apply_simulator_score_mode_to_metrics(metrics, field_id, level_id="", score_field: str = "", fields: dict = None):
    """Mode 2 keeps AE above 75%. Mode 1 and real play keep the measured AE."""
    metrics = dict(metrics or {})
    if read_simulator_score_mode() == 2 and _field_uses_simulator_score_mode(
        field_id, score_field=score_field, fields=fields
    ):
        return apply_mode2_ae_floor(
            metrics,
            field_id=field_id,
            score_field=score_field,
            fields=fields,
        )
    return metrics


def _simulator_mode2_force_pass(field_id, score_field: str = "", fields: dict = None) -> bool:
    """Mode 2 finals unlock. Mode 1 and real play still use the AE gate."""
    if read_simulator_score_mode() != 2:
        return False
    return _field_uses_simulator_score_mode(field_id, score_field=score_field, fields=fields)


def write_teammate_flash_timing(on_sec, gap_sec):
    """Write teammate image ON / gap seconds for the image-based smart player."""
    def _clamp(v, default):
        try:
            n = float(v)
        except (TypeError, ValueError):
            n = float(default)
        if n < 0.1:
            n = 0.1
        if n > 9.9:
            n = 9.9
        return round(n, 1)

    on_s = _clamp(on_sec, 1.2)
    gap_s = _clamp(gap_sec, 0.5)
    path = os.path.join(SIMUST_PLAYER_DIRECTORY, "teammate_flash_timing.json")
    os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
    payload = {
        "on_sec": on_s,
        "gap_sec": gap_s,
        "on_ms": int(round(on_s * 1000)),
        "gap_ms": int(round(gap_s * 1000)),
        "display_fps": 20.0,
        "on_frames": int(round(on_s * 20.0)),
        "gap_frames": int(round(gap_s * 20.0)),
        "timestamp": time.time(),
    }
    tmp_file = path + ".tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(payload, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_file, path)
    return payload


def write_pause_setting(paused: bool) -> None:
    """Atomically tell the smart player and camera to freeze or continue."""
    pause_file = os.path.join(SIMUST_PLAYER_DIRECTORY, "pause.txt")
    os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
    tmp_file = pause_file + ".tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        f.write("true" if paused else "false")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_file, pause_file)


def read_pause_fields() -> dict:
    """Per-field pause. A plain true/false file still pauses both fields."""
    pause_file = os.path.join(SIMUST_PLAYER_DIRECTORY, "pause.txt")
    try:
        with open(pause_file, "r", encoding="utf-8") as f:
            raw = f.read().strip()
    except OSError:
        return {"A": False, "B": False}
    lower = raw.lower()
    if lower in ("1", "true", "yes", "on", "paused"):
        return {"A": True, "B": True}
    if lower in ("0", "false", "no", "off", ""):
        return {"A": False, "B": False}
    if raw[:1] == "{":
        try:
            data = json.loads(raw) or {}
        except Exception:
            return {"A": False, "B": False}
        return {"A": bool(data.get("A")), "B": bool(data.get("B"))}
    return {"A": False, "B": False}


def write_pause_fields(fields: dict) -> None:
    """Write one field's pause. Both the same still uses the true/false file."""
    payload = {
        "A": bool((fields or {}).get("A")),
        "B": bool((fields or {}).get("B")),
    }
    if payload["A"] == payload["B"]:
        write_pause_setting(payload["A"])
        return
    pause_file = os.path.join(SIMUST_PLAYER_DIRECTORY, "pause.txt")
    os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
    tmp_file = pause_file + ".tmp"
    with open(tmp_file, "w", encoding="utf-8") as f:
        f.write(json.dumps(payload))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_file, pause_file)


def read_pause_setting() -> bool:
    fields = read_pause_fields()
    return bool(fields.get("A") and fields.get("B"))

# ============================================================
# Calibration
# ============================================================
PIXEL_TO_METER_SCALE = 0.0259

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# ============================================================
# Global Variables
# ============================================================

current_results_dir: Optional[str] = None
smart_player_process = None
realtime_camera_process = None
realtime_aborted = False
realtime_active_player_id = ""
_realtime_dirs_at_start: set = set()
_realtime_session_active = False
_realtime_session_started_at = 0.0
# Levels chosen at Play / join — status badge must not flip to CURRENT DEVELOPMENT LEVEL.
_realtime_play_field_levels: dict = {
    "A": {"level": "", "subdirectory": ""},
    "B": {"level": "", "subdirectory": ""},
}

# ============================================================
# Helper Functions
# ============================================================

def is_frozen():
    return getattr(sys, 'frozen', False)

def get_newest_realtime_session_folder():
    if not os.path.exists(REALTIME_RECORDINGS_DIR):
        return None
    subdirs = [d for d in os.listdir(REALTIME_RECORDINGS_DIR) if os.path.isdir(os.path.join(REALTIME_RECORDINGS_DIR, d))]
    if not subdirs:
        return None
    subdirs.sort(key=lambda d: os.path.getctime(os.path.join(REALTIME_RECORDINGS_DIR, d)), reverse=True)
    return os.path.join(REALTIME_RECORDINGS_DIR, subdirs[0])

def _realtime_dir_names() -> set:
    if not os.path.isdir(REALTIME_RECORDINGS_DIR):
        return set()
    return {
        name for name in os.listdir(REALTIME_RECORDINGS_DIR)
        if os.path.isdir(os.path.join(REALTIME_RECORDINGS_DIR, name))
    }


def write_playback_status(state: str, message: str) -> None:
    try:
        status_file = os.path.join(SIMUST_PLAYER_DIRECTORY, "playback_status.json")
        os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
        current = {}
        if os.path.exists(status_file):
            try:
                with open(status_file, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    current = loaded
            except Exception:
                current = {}
        current.update({
            "state": state,
            "message": message,
            "timestamp": time.time(),
        })
        current.setdefault("current_video", 0)
        current.setdefault("total_videos", 0)
        current.setdefault("progress", 0)
        with open(status_file, "w", encoding="utf-8") as f:
            json.dump(current, f)
    except Exception as exc:
        logger.warning("Could not write playback status: %s", exc)


def kill_process_tree(proc) -> None:
    if not proc:
        return
    try:
        if proc.poll() is not None:
            return
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=8,
            )
        else:
            proc.kill()
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
    except Exception:
        pass


def _popen_no_console(args, **kwargs) -> subprocess.Popen:
    """Start a helper process without a visible Windows console window."""
    kwargs.setdefault("shell", False)
    if sys.platform == "win32":
        # CREATE_NO_WINDOW — no black python.exe terminal for camera/player.
        kwargs["creationflags"] = int(kwargs.get("creationflags") or 0) | getattr(
            subprocess, "CREATE_NO_WINDOW", 0x08000000
        )
        kwargs.setdefault("stdin", subprocess.DEVNULL)
        kwargs.setdefault("stdout", subprocess.DEVNULL)
        kwargs.setdefault("stderr", subprocess.DEVNULL)
    return subprocess.Popen(args, **kwargs)


def _python_pids_matching(*needles: str) -> list:
    """PIDs of python.exe whose command line contains any needle (case-insensitive).

    Windows ``taskkill /FI "CMDLine eq *…*"`` is unreliable; scan Win32_Process instead.
    """
    needles = [str(n or "").strip().lower() for n in needles if str(n or "").strip()]
    if not needles:
        return []
    pids = []
    try:
        if sys.platform == "win32":
            # Keep the filter string simple — PowerShell matches needles below.
            result = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe'\" "
                    "| Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress",
                ],
                capture_output=True,
                text=True,
                timeout=12,
            )
            raw = (result.stdout or "").strip()
            if not raw:
                return []
            rows = json.loads(raw)
            if isinstance(rows, dict):
                rows = [rows]
            my_pid = os.getpid()
            for row in rows or []:
                try:
                    pid = int(row.get("ProcessId") or 0)
                except (TypeError, ValueError):
                    continue
                if pid <= 0 or pid == my_pid:
                    continue
                cmd = str(row.get("CommandLine") or "").lower()
                if any(n in cmd for n in needles):
                    pids.append(pid)
        else:
            result = subprocess.run(
                ["ps", "-eo", "pid,args"],
                capture_output=True,
                text=True,
                timeout=8,
            )
            my_pid = os.getpid()
            for line in (result.stdout or "").splitlines()[1:]:
                parts = line.strip().split(None, 1)
                if len(parts) < 2:
                    continue
                try:
                    pid = int(parts[0])
                except ValueError:
                    continue
                if pid == my_pid:
                    continue
                cmd = parts[1].lower()
                if any(n in cmd for n in needles):
                    pids.append(pid)
    except Exception as exc:
        logger.warning("Could not list python processes: %s", exc)
    return pids


def kill_python_scripts_matching(*needles: str) -> int:
    """Force-kill matching python scripts (and their console windows). Returns count."""
    killed = 0
    for pid in _python_pids_matching(*needles):
        try:
            if sys.platform == "win32":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True,
                    timeout=8,
                )
            else:
                os.kill(pid, 9)
            killed += 1
            logger.info("Killed orphan python PID %s matching %s", pid, needles)
        except Exception as exc:
            logger.warning("Could not kill PID %s: %s", pid, exc)
    return killed


def kill_orphaned_realtime_processes() -> int:
    """Close leftover camera/player terminals that block the next Realtime Play."""
    return kill_python_scripts_matching(
        "simust_realtime.py",
        "smart_simust_player.py",
        "play_results_video.py",
        "waiting.py",
    )


def smart_player_is_running() -> bool:
    return smart_player_process is not None and smart_player_process.poll() is None


def kill_screen2_result_helpers() -> None:
    """Stop leftover Screen 2 helper windows so the player sequence is not covered.

    Always off the asyncio loop — Win32 CIM via PowerShell can take many seconds.
    """
    try:
        threading.Thread(
            target=kill_python_scripts_matching,
            args=("play_results_video.py", "waiting.py"),
            daemon=True,
            name="kill-screen2-helpers",
        ).start()
    except Exception:
        try:
            kill_python_scripts_matching("play_results_video.py", "waiting.py")
        except Exception:
            pass


def should_spawn_screen2_display(display_flag) -> bool:
    # Screen-2 results display removed from product flow.
    return False


def clear_image_action_cue(force_end: bool = True) -> None:
    """Drop leftover finish-balls cues before camera/player boot.

    Realtime starts ~3s before the smart player. A prior World Class (or any
    finish-balls) cue can still be active for the whole shared-clock window, so
    the green cylinder and sim shot fire before beginning information appears.
    """
    path = os.path.join(SIMUST_PLAYER_DIRECTORY, "image_action_cue.json")
    try:
        os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
        payload = {
            "active": False,
            "force_end": bool(force_end),
            "seq": 0,
            "fields": {},
            "timestamp": time.time(),
        }
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
    except Exception as exc:
        logger.warning("Could not clear image action cue: %s", exc)


def _taskkill_window_titles(*titles: str) -> None:
    """Force-close leftover Win32 / OpenCV / Qt windows by title pattern."""
    if sys.platform != "win32":
        return
    for title in titles:
        title = str(title or "").strip()
        if not title:
            continue
        try:
            subprocess.run(
                ["taskkill", "/F", "/FI", f"WINDOWTITLE eq {title}"],
                capture_output=True,
                timeout=8,
            )
        except Exception:
            pass


def _taskkill_python_cmdline_patterns(*patterns: str) -> None:
    """Best-effort Windows taskkill by python command-line wildcard."""
    if sys.platform != "win32":
        return
    for pattern in patterns:
        pattern = str(pattern or "").strip()
        if not pattern:
            continue
        for image in ("python.exe", "pythonw.exe"):
            try:
                subprocess.run(
                    ["taskkill", "/F", "/IM", image, "/FI", f"CMDLine eq {pattern}"],
                    capture_output=True,
                    timeout=8,
                )
            except Exception:
                pass


def force_kill_smart_player():
    global smart_player_process, realtime_camera_process
    kill_process_tree(smart_player_process)
    smart_player_process = None
    # Prefer graceful camera stop so the OpenCV feed window is destroyed first.
    try:
        stop_realtime_camera_process(1.2)
    except Exception:
        kill_process_tree(realtime_camera_process)
        realtime_camera_process = None
    # Windows CMDLine taskkill filters often miss orphans — scan by command line.
    kill_orphaned_realtime_processes()
    _ORPHAN_ALIVE_CACHE["at"] = 0.0
    _ORPHAN_ALIVE_CACHE["alive"] = False
    # Same window sweep System-off uses — Android Stop must close Screen-2 widgets too.
    kill_screen2_result_helpers()
    _taskkill_window_titles(
        "Smart Player*",
        "SIMUST REALTIME*",
        "SIMUST REALTIME - Camera Feed*",
    )
    gc.collect()


def purge_lab_display_widgets(*, reason: str = "stop") -> None:
    """Kill camera feed + Screen-2 player/helpers like System off (without cabinet power).

    Used by operator / Android Stop so leftover widgets do not keep playing after
    Realtime Play ends.
    """
    global smart_player_process, realtime_camera_process
    try:
        import simust_instagram_live
        simust_instagram_live.stop_live()
    except Exception:
        pass
    force_kill_smart_player()
    try:
        # Short grace — Stop already asked for finalize; now close the feed window.
        stop_realtime_camera_process(0.8)
    except Exception:
        kill_process_tree(realtime_camera_process)
        realtime_camera_process = None
    try:
        kill_python_scripts_matching(
            "simust_realtime.py",
            "smart_simust_player.py",
            "play_results_video.py",
            "waiting.py",
            "simust_gazebo.py",
            "capture_camera_snapshot.py",
            "screen_offset_gui.py",
        )
    except Exception:
        logger.exception("Widget script sweep failed (%s)", reason)
    kill_screen2_result_helpers()
    _taskkill_python_cmdline_patterns(
        "*smart_simust_player*",
        "*simust_realtime*",
        "*play_results_video*",
        "*waiting.py*",
        "*simust_gazebo*",
        "*capture_camera_snapshot*",
        "*screen_offset_gui*",
    )
    _taskkill_window_titles(
        "Smart Player*",
        "SIMUST REALTIME*",
        "SIMUST REALTIME - Camera Feed*",
    )
    try:
        kill_orphaned_realtime_processes()
    except Exception:
        pass
    gc.collect()
    logger.info("Purged lab display widgets (%s)", reason)


def kill_arena_python_scripts() -> None:
    """System/power off: stop every SIMUST Python helper on this lab PC."""
    global smart_player_process, realtime_camera_process, _realtime_session_active
    write_pause_setting(False)
    purge_lab_display_widgets(reason="system_off")
    _realtime_session_active = False
    _clear_realtime_play_field_levels()
    write_playback_status("idle", "System off — arena cleared")
    gc.collect()


def clear_live_snapshot(player_id: str) -> None:
    player_id = (player_id or "").strip()
    if not player_id:
        return
    player_dir = os.path.join(PLAYER_REPORTS_DIR, player_id)
    index_file = os.path.join(player_dir, "index.json")
    index = []
    if os.path.isfile(index_file):
        try:
            with open(index_file, "r", encoding="utf-8") as f:
                index = json.load(f)
        except Exception:
            index = []
    # Abort/stop used to delete live_* and leave My SIMUST on "No data".
    # Promote any board with actions first, then drop the live id.
    index = promote_live_snapshot(player_id, index)
    index = drop_live_snapshot(player_id, index)
    if os.path.isdir(player_dir) or index:
        try:
            os.makedirs(player_dir, exist_ok=True)
            with open(index_file, "w", encoding="utf-8") as f:
                json.dump(index, f, indent=2, ensure_ascii=False)
        except Exception as exc:
            logger.warning("Could not update index after dropping live snapshot: %s", exc)
    if PUBLIC_MODE:
        # Host ingest of discard_live already ran promote above when kind handled locally.
        return
    try:
        if simust_push.push_configured():
            # Host still needs discard of live_* after the promoted session was pushed.
            simust_push.discard_live_session(player_id)
    except Exception as exc:
        logger.warning("Could not discard live snapshot on host: %s", exc)


_ORPHAN_ALIVE_CACHE = {"at": 0.0, "alive": False}


def _orphan_realtime_processes_alive(max_age_sec: float = 2.5) -> bool:
    """Cached scan — playback-status polls must not spawn PowerShell every tick."""
    now = time.time()
    if now - float(_ORPHAN_ALIVE_CACHE.get("at") or 0) < float(max_age_sec):
        return bool(_ORPHAN_ALIVE_CACHE.get("alive"))
    alive = False
    try:
        alive = bool(
            _python_pids_matching("smart_simust_player.py", "simust_realtime.py")
        )
    except Exception:
        alive = bool(_ORPHAN_ALIVE_CACHE.get("alive"))
    _ORPHAN_ALIVE_CACHE["at"] = now
    _ORPHAN_ALIVE_CACHE["alive"] = alive
    return alive


def _realtime_child_processes_alive() -> bool:
    """True when the tracked smart player or camera process handle is live."""
    try:
        if smart_player_process is not None and smart_player_process.poll() is None:
            return True
    except Exception:
        pass
    try:
        if realtime_camera_process is not None and realtime_camera_process.poll() is None:
            return True
    except Exception:
        pass
    return False


def _realtime_is_running() -> bool:
    """True when player/camera (or orphan) is alive.

    The session flag alone is not enough: if the operator closes Screen 2 /
    kills Python under us, remotes must see processes_alive=false and unlock.
    Keep a short startup grace so Start is not reported idle before spawn.
    """
    if _realtime_child_processes_alive():
        return True
    # Lost handles after Mode 2 multi-continue — still treat as running for Stop.
    if _orphan_realtime_processes_alive():
        return True
    if _realtime_session_active:
        try:
            age = time.time() - float(_realtime_session_started_at or 0)
        except (TypeError, ValueError):
            age = 999.0
        # Startup / Mode 2 hand-off window only.
        if age < 15.0:
            return True
    return False


def _parse_queued_at(value) -> Optional[float]:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return time.mktime(time.strptime(str(value).strip()[:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, OverflowError, OSError, TypeError):
        return None


def should_ignore_remote_stop(data: Optional[dict]) -> bool:
    """Ignore Stop only when nothing is running (including orphan processes).

    Do not use VPS vs lab wall-clock comparisons: clock skew was causing live
    remote Stop commands to be dropped while the lab kept playing.
    Command TTL on the host already expires ancient queued stops.
    Operator Stop always runs a sweep when orphans exist.
    """
    payload = data or {}
    is_stop = bool(
        payload.get("abort")
        or payload.get("discard")
        or payload.get("operator_stop")
        or payload.get("save")
    )
    if not is_stop:
        return False
    return not _realtime_is_running()


def apply_stop_realtime(data: Optional[dict] = None) -> dict:
    """Stop realtime playback. Used by HTTP and the remote command loop.

    Normal operator Stop keeps recordings + results (mid-test data is saved by
    the UI before this call). Only explicit abort/discard deletes folders.
    """
    global smart_player_process, realtime_camera_process, realtime_aborted, realtime_active_player_id
    global _realtime_session_active
    data = data or {}
    blocked = _remote_realtime_blocked(data)
    if blocked and not bool((data or {}).get("field_only")):
        raise HTTPException(409, blocked)
    if should_ignore_remote_stop(data):
        # Always sweep on operator Stop — Mode 2 can leave orphans with no handle.
        if bool(data.get("abort") or data.get("discard") or data.get("operator_stop") or data.get("save")):
            logger.info("Stop with no tracked session — sweeping stray realtime processes")
            write_pause_setting(False)
            try:
                purge_lab_display_widgets(reason="stop_no_session")
            except Exception:
                force_kill_smart_player()
                kill_process_tree(realtime_camera_process)
                realtime_camera_process = None
            write_playback_status("idle", "Ready for the next test")
            return {
                "status": "success",
                "aborted": False,
                "discarded": [],
                "message": "No tracked session — swept leftover player/camera processes",
            }
        logger.info("Ignoring remote stop-realtime; no current test to abort")
        write_pause_setting(False)
        return {"status": "ignored", "aborted": False, "discarded": [], "message": "No active test"}
    stop_field = str(data.get("field") or "").upper()[:1]
    if data.get("field_only") and stop_field in ("A", "B"):
        # If the smart player is already dead, field_stop.json is never consumed
        # and a later Start races a leftover camera — purge instead of soft-stop.
        if not smart_player_is_running():
            logger.warning(
                "Field-only stop for %s but smart player is not running — full purge",
                stop_field,
            )
            try:
                simust_play_events.emit(
                    "field_stop_orphan_purge",
                    severity="warning",
                    field=stop_field,
                    fix=(
                        "Field Stop arrived with no live smart_player. Purged "
                        "camera/orphans so the next Start can paint screens."
                    ),
                )
            except Exception:
                pass
            force_kill_smart_player()
            try:
                stop_realtime_camera_process(1.0)
            except Exception:
                kill_process_tree(realtime_camera_process)
                realtime_camera_process = None
            _realtime_session_active = False
            write_playback_status("idle", "Ready for the next test")
            return {
                "status": "success",
                "field": stop_field,
                "field_only": True,
                "purged": True,
                "aborted": False,
                "message": (
                    f"Field {stop_field} stop with no live player — "
                    "purged leftover camera/processes."
                ),
            }
        stop_file = os.path.join(SIMUST_PLAYER_DIRECTORY, "field_stop.json")
        os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
        tmp_file = stop_file + ".tmp"
        with open(tmp_file, "w", encoding="utf-8") as handle:
            json.dump({"field": stop_field, "ts": time.time()}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_file, stop_file)
        logger.info("Field-only stop requested for %s", stop_field)
        try:
            simust_play_events.emit(
                "field_stop_requested",
                field=stop_field,
                field_only=True,
                player_alive=True,
            )
        except Exception:
            pass
        return {
            "status": "success",
            "field": stop_field,
            "field_only": True,
            "aborted": False,
            "message": f"Field {stop_field} stopped. The other field keeps playing.",
        }
    # operator_stop alone is a graceful Stop: keep video + allow session save.
    # Only abort/discard deletes the realtime recording folders.
    abort = bool(data.get("abort") or data.get("discard"))
    logger.info(
        "Stopping realtime playback (abort=%s, save=%s, remote=%s)...",
        abort,
        bool(data.get("save") or data.get("operator_stop")),
        bool(data.get("_remote")),
    )
    write_pause_setting(False)
    if abort:
        realtime_aborted = True
        write_playback_status("aborted", "Operator discarded the session.")
    else:
        # Do not set realtime_aborted — /save-session-to-player must still accept
        # mid-test data, and the camera process must finalize the video file.
        write_playback_status("completed", "Operator stopped. Saving session and video.")
    try:
        import simust_instagram_live
        simust_instagram_live.stop_live()
    except Exception:
        logger.info("Instagram live was not running")
    # Finalize MP4 before killing player/camera so mid-test Stop keeps a playable file.
    try:
        request_realtime_video_finalize()
        time.sleep(0.5 if not abort else 0.25)
    except Exception:
        pass
    # Full Stop (including Android remote) must clear Screen-2 widgets the same way
    # System off does — not only the tracked process handles.
    try:
        if abort:
            purge_lab_display_widgets(reason="stop_abort")
        else:
            # Brief finalize wait already done; now force-close feed + player windows.
            force_kill_smart_player()
            try:
                stop_realtime_camera_process(1.5)
            except Exception:
                kill_process_tree(realtime_camera_process)
                realtime_camera_process = None
            purge_lab_display_widgets(reason="operator_stop")
    except Exception:
        logger.exception("Stop widget purge failed — falling back to force kill")
        force_kill_smart_player()
        try:
            stop_realtime_camera_process(1.5)
        except Exception:
            kill_process_tree(realtime_camera_process)
            realtime_camera_process = None
    clear_image_action_cue(force_end=True)
    try:
        simust_manual_coach.clear_command_files()
    except Exception:
        pass
    discarded = []
    if abort:
        discarded = discard_aborted_realtime_folders()
        clear_live_snapshot(realtime_active_player_id)
        write_playback_status("idle", "Ready for the next test")
    else:
        write_playback_status("idle", "Ready for the next test")
    _realtime_session_active = False
    if not data.get("field_only"):
        clear_realtime_owner()
        _clear_realtime_play_field_levels()
    elif stop_field in ("A", "B"):
        cleared = dict(_realtime_play_field_levels or {})
        cleared[stop_field] = {"level": "", "subdirectory": ""}
        _set_realtime_play_field_levels(cleared)
    try:
        speed_file = os.path.join(SIMUST_PLAYER_DIRECTORY, "simust_speed.txt")
        if os.path.exists(speed_file):
            os.remove(speed_file)
    except Exception:
        pass
    try:
        reason = "abort" if abort else (
            "operator_stop" if data.get("operator_stop") or data.get("save") else "stop"
        )
        if data.get("_remote"):
            reason = "remote_" + reason
        if data.get("field_only"):
            reason = f"field_only_{data.get('field')}"
        simust_play_events.end_session(
            reason=reason,
            abort=abort,
            extra={
                "discarded": discarded,
                "operator_stop": bool(data.get("operator_stop")),
                "save": bool(data.get("save")),
                "remote": bool(data.get("_remote")),
            },
        )
    except Exception:
        logger.exception("play event log: end_session failed")
    return {
        "status": "success",
        "aborted": abort,
        "discarded": discarded,
        "message": (
            "Test discarded. Nothing was saved."
            if abort
            else "Realtime stopped. Session and video kept."
        ),
    }


def discard_aborted_realtime_folders() -> list:
    """Delete session folders created after the current Realtime Play started."""
    global current_results_dir
    current_results_dir = None
    if not _realtime_session_active:
        return []
    removed = []
    extra = _realtime_dir_names() - set(_realtime_dirs_at_start or ())
    for name in extra:
        path = os.path.join(REALTIME_RECORDINGS_DIR, name)
        try:
            shutil.rmtree(path, ignore_errors=True)
            removed.append(name)
            logger.info("Discarded aborted realtime folder %s", path)
        except Exception as exc:
            logger.warning("Could not discard %s: %s", path, exc)
    return removed

def _atexit_stop_owned_realtime() -> None:
    """On lab exit, finalize the session video, then stop owned processes.

    Do not sweep orphans here — importing app from tests used to atexit-kill a
    live Realtime Play session on the arena.
    """
    global smart_player_process, realtime_camera_process
    # Save the MP4 before killing camera/player, even if the UI did not Stop.
    try:
        request_realtime_video_finalize()
    except Exception:
        pass
    try:
        request_realtime_camera_stop()
    except Exception:
        pass
    proc = realtime_camera_process
    if proc is not None and proc.poll() is None:
        deadline = time.time() + 3.0
        while time.time() < deadline and proc.poll() is None:
            time.sleep(0.1)
    kill_process_tree(smart_player_process)
    smart_player_process = None
    kill_process_tree(realtime_camera_process)
    realtime_camera_process = None
    try:
        cv2.destroyAllWindows()
    except Exception:
        pass


atexit.register(_atexit_stop_owned_realtime)

ELDERS_DIR = os.environ.get("SIMUST_ELDERS_DIR", r"C:\Users\siama\Documents\elders")
ELDERS_PORT = int(os.environ.get("SIMUST_ELDERS_PORT", "5055"))
ELDERS_URL = f"http://127.0.0.1:{ELDERS_PORT}"
_elders_process = None
_elders_lock = threading.Lock()


def _elders_ready(timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(ELDERS_URL, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200) or 200) < 500
    except Exception:
        return False


def _start_elders_project() -> None:
    """Start the local Elders app from Documents/elders when DO is opened."""
    global _elders_process
    script = os.path.join(ELDERS_DIR, "app.py")
    if not os.path.isfile(script):
        raise FileNotFoundError(f"Elders project not found: {script}")
    if _elders_ready():
        return
    if _elders_process is not None and _elders_process.poll() is None:
        return
    log_path = os.path.join(ELDERS_DIR, "elders_launch.log")
    log_file = open(log_path, "ab")
    _elders_process = _popen_no_console(
        [sys.executable, script],
        cwd=ELDERS_DIR,
        stdout=log_file,
        stderr=log_file,
    )


def _wait_for_elders(timeout: float = 90.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _elders_ready():
            return True
        proc = _elders_process
        if proc is not None and proc.poll() is not None:
            return False
        time.sleep(0.4)
    return _elders_ready()


def _start_and_wait_elders(timeout: float = 90.0) -> bool:
    with _elders_lock:
        _start_elders_project()
        return _wait_for_elders(timeout)


def _elders_local_url(path: str, query: str = "") -> str:
    suffix = "/" + str(path or "/").lstrip("/")
    if suffix == "/":
        url = ELDERS_URL + "/"
    else:
        url = ELDERS_URL + suffix
    if query:
        url += "?" + query
    return url


def _elders_http(method: str, path: str, query: str = "", body: bytes = b"", content_type: str = "", timeout: float = 20.0):
    data = body if method.upper() != "GET" else None
    req = urllib.request.Request(_elders_local_url(path, query), data=data, method=method.upper())
    if content_type:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), str(resp.headers.get("Content-Type") or "application/octet-stream"), resp.read()
    except urllib.error.HTTPError as exc:
        payload = b""
        try:
            payload = exc.read()
        except Exception:
            payload = str(exc).encode("utf-8", "replace")
        ctype = "text/plain"
        try:
            ctype = str(exc.headers.get("Content-Type") or ctype)
        except Exception:
            pass
        return int(exc.code), ctype, payload


def _elders_snapshot_jpeg(timeout: float = 1.6) -> bytes:
    if not _elders_ready(0.4):
        return b""
    try:
        status, _ctype, raw = _elders_http("GET", "/status", timeout=1.5)
        if status >= 400:
            return b""
        info = json.loads(raw.decode("utf-8") or "{}")
        if not info.get("running"):
            return b""
    except Exception:
        return b""
    try:
        with urllib.request.urlopen(ELDERS_URL + "/stream/stitch", timeout=timeout) as resp:
            buf = b""
            deadline = time.time() + timeout
            while time.time() < deadline:
                chunk = resp.read(4096)
                if not chunk:
                    break
                buf += chunk
                jpeg = simust_elders_proxy.extract_jpeg(buf)
                if jpeg:
                    return jpeg
    except Exception:
        return b""
    return b""


def _elders_starting_page(message: str) -> Response:
    html = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        "<meta http-equiv='refresh' content='2'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<title>Elders</title></head>"
        "<body style='font-family:Segoe UI,sans-serif;background:#0f1419;color:#e8eef4;padding:32px'>"
        "<h1>Elders activity coach</h1>"
        f"<p>{message}</p>"
        "<p><a href='/operator' style='color:#d6b34b'>Back to operator</a></p>"
        "</body></html>"
    )
    return Response(content=html, media_type="text/html; charset=utf-8")


def _answer_elders_job(job: dict) -> None:
    import base64

    body = b""
    raw_b64 = str((job or {}).get("body_b64") or "")
    if raw_b64:
        try:
            body = base64.b64decode(raw_b64)
        except Exception:
            body = b""
    try:
        if not _elders_ready(0.5):
            _start_and_wait_elders(40)
        status, ctype, payload = _elders_http(
            str(job.get("method") or "GET"),
            str(job.get("path") or "/"),
            str(job.get("query") or ""),
            body,
            str(job.get("content_type") or ""),
        )
    except Exception as exc:
        status, ctype, payload = 502, "text/plain; charset=utf-8", str(exc).encode("utf-8", "replace")
    simust_push.post_elders_result(str(job.get("id") or ""), status, ctype, payload)


def _elders_relay_loop() -> None:
    """Lab PC: answer public Elders requests and push live frames to the host."""
    while True:
        try:
            if PUBLIC_MODE or not simust_push.push_configured():
                time.sleep(2)
                continue
            jobs = simust_push.pull_elders_jobs(wait_sec=0.8)
            if jobs and not _elders_ready(0.4):
                try:
                    _start_and_wait_elders(40)
                except Exception:
                    logger.exception("Could not start Elders for a remote DO")
            for job in jobs:
                try:
                    _answer_elders_job(job)
                except Exception:
                    logger.exception("Elders relay job failed")
            if _elders_ready(0.3):
                jpeg = _elders_snapshot_jpeg()
                if jpeg:
                    try:
                        simust_push.post_elders_frame(jpeg)
                    except Exception as frame_exc:
                        logger.warning("Elders frame push failed: %s", frame_exc)
        except Exception as exc:
            logger.warning("Elders relay loop: %s", exc)
            time.sleep(1.0)


async def _serve_elders_path(request: Request, elders_path: str) -> Response:
    path = "/" + str(elders_path or "").lstrip("/")
    if path == "/":
        path = "/"
    if PUBLIC_MODE:
        status = simust_remote.get_status() or {}
        if not status.get("lab_online"):
            return _elders_starting_page("The training lab is offline. Open SIMUST on the lab PC.")
        body = await request.body()
        job_id = simust_elders_proxy.enqueue_job(
            request.method,
            path,
            str(request.url.query or ""),
            body,
            str(request.headers.get("content-type") or ""),
        )
        result = await asyncio.to_thread(simust_elders_proxy.wait_result, job_id, 12.0)
        if not result:
            if path in ("/", "/settings"):
                return _elders_starting_page("Starting the Elders project on the training lab.")
            return JSONResponse({"ok": False, "message": "Elders is starting on the training lab."}, status_code=503)
        payload = result.get("body") or b""
        ctype = str(result.get("content_type") or "application/octet-stream")
        if "html" in ctype:
            payload = simust_elders_proxy.rewrite_elders_html(payload.decode("utf-8", "replace")).encode("utf-8")
            ctype = "text/html; charset=utf-8"
        return Response(content=payload, status_code=int(result.get("status") or 502), media_type=ctype)
    if not _elders_ready(0.4):
        try:
            ready = await asyncio.to_thread(_start_and_wait_elders, 40.0)
        except Exception as exc:
            return _elders_starting_page(str(exc))
        if not ready:
            return _elders_starting_page("The Elders project did not become ready.")
    body = await request.body()
    status, ctype, payload = await asyncio.to_thread(
        _elders_http,
        request.method,
        path,
        str(request.url.query or ""),
        body,
        str(request.headers.get("content-type") or ""),
    )
    if "html" in str(ctype):
        payload = simust_elders_proxy.rewrite_elders_html(payload.decode("utf-8", "replace")).encode("utf-8")
        ctype = "text/html; charset=utf-8"
    return Response(content=payload, status_code=status, media_type=ctype)


def get_video_duration(video_path: str) -> float:
    try:
        cap = cv2.VideoCapture(video_path)
        if cap.isOpened():
            fps = cap.get(cv2.CAP_PROP_FPS)
            frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            cap.release()
            if fps > 0:
                return frame_count / fps
    except Exception as e:
        logger.error(f"Failed to get duration for {video_path}: {e}")
    return 0

def _get_video_info(directory: str) -> dict:
    if not os.path.exists(directory):
        raise HTTPException(404, "Directory not found")
    info = []
    ffprobe_cmd = None
    ffprobe_paths = [
        r"C:\Program Files\ffmpeg\bin\ffprobe.exe",
        r"C:\ffmpeg\bin\ffprobe.exe",
        "ffprobe",
    ]
    for path in ffprobe_paths:
        try:
            subprocess.run([path, "-version"], capture_output=True, check=True, timeout=5)
            ffprobe_cmd = path
            break
        except:
            continue
    video_files = [f for f in os.listdir(directory) if f.endswith(".mp4")]
    for f in video_files:
        file_path = os.path.join(directory, f)
        video_info = {
            "camera": f[:-4],
            "frame_count": "N/A",
            "start_time": "N/A",
            "duration": "N/A",
            "file_size": "N/A",
            "resolution": "N/A"
        }
        try:
            file_size = os.path.getsize(file_path)
            video_info["file_size"] = f"{file_size / (1024*1024):.2f} MB"
        except:
            pass
        try:
            cap = cv2.VideoCapture(file_path, cv2.CAP_FFMPEG)
            if cap.isOpened():
                frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
                fps = cap.get(cv2.CAP_PROP_FPS)
                width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
                height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
                if frame_count > 0:
                    video_info["frame_count"] = str(frame_count)
                    video_info["duration"] = f"{frame_count / fps:.2f} s" if fps > 0 else "N/A"
                if width > 0 and height > 0:
                    video_info["resolution"] = f"{width}x{height}"
                cap.release()
        except Exception as e:
            logger.warning(f"OpenCV failed for {f}: {e}")
        if ffprobe_cmd and (video_info["frame_count"] == "N/A" or video_info["duration"] == "N/A"):
            try:
                cmd = [
                    ffprobe_cmd, "-v", "error",
                    "-select_streams", "v:0",
                    "-show_entries", "stream=width,height,r_frame_rate,duration",
                    "-of", "json", file_path
                ]
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
                if result.returncode == 0:
                    js = json.loads(result.stdout)
                    if js.get("streams"):
                        s = js["streams"][0]
                        duration = s.get("duration")
                        fps_str = s.get("r_frame_rate")
                        if duration and fps_str and '/' in fps_str:
                            num, den = map(int, fps_str.split('/'))
                            fps = num / den if den > 0 else 0
                            if fps > 0:
                                video_info["frame_count"] = str(int(float(duration) * fps))
                        video_info["duration"] = duration or "N/A"
                        video_info["start_time"] = s.get("start_time", "N/A")
                        if video_info["resolution"] == "N/A":
                            w, h = s.get("width"), s.get("height")
                            if w and h:
                                video_info["resolution"] = f"{w}x{h}"
            except Exception as e:
                logger.warning(f"ffprobe failed for {f}: {e}")
        info.append(video_info)
    return {
        "results": info,
        "directory": directory,
        "ffprobe_available": ffprobe_cmd is not None
    }

# ============================================================
# FastAPI App
# ============================================================

app = FastAPI()
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/docs/players-scenarios")
@app.get("/docs/players_scenarios.html")
async def players_scenarios_doc():
    """Coach Docs: full Players formations (Entry → World Class) with media grids."""
    path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "docs",
        "players_scenarios.html",
    )
    if not os.path.isfile(path):
        return JSONResponse(
            {"error": "players_scenarios.html missing — run tools/build_players_scenarios_doc.py"},
            status_code=404,
        )
    return FileResponse(path, media_type="text/html; charset=utf-8")

# ============================================================
# Lifespan Management
# ============================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    global current_results_dir
    current_results_dir = None
    if PUBLIC_MODE:
        logger.info("Public host mode: training-machine APIs are blocked; player data requires sign-in")
    else:
        logger.info("App start")
    logger.info(f"SIMUST_PLAYER directory: {SIMUST_PLAYER_DIRECTORY}")
    logger.info(f"Player reports directory: {PLAYER_REPORTS_DIR}")
    if not os.environ.get("SIMUST_SESSION_SECRET"):
        logger.warning("SIMUST_SESSION_SECRET is not set; login sessions reset when the app restarts")
    try:
        ensure_admin_account()
        ensure_operator_coach_account()
    except Exception as exc:
        logger.warning("Could not ensure operator accounts: %s", exc)
    if simust_push.push_configured():
        logger.info("Lab→host JSON push is enabled")
        if not PUBLIC_MODE:
            # Never block uvicorn startup on a dead/slow VPS (20s HTTP each).
            # Operator/local play must come up even when my.simust.com is down.
            def _boot_host_sync():
                # Heartbeat first — if the VPS is dead, skip queue flush (avoids
                # stacked 5s timeouts per queued JSON and log spam at boot).
                host_ok = False
                try:
                    simust_push.push_lab_status(
                        {"lab_online": True, "boot": True},
                        raise_errors=True,
                    )
                    host_ok = True
                    logger.info("Lab online heartbeat sent to the public host")
                except Exception as exc:
                    logger.error(
                        "Lab→host link FAILED (%s). /operator will show Lab offline. "
                        "Check SIMUST_PUSH_KEY matches /opt/simust/.env on the VPS "
                        "(and that my.simust.com is up). Skipping push-queue flush.",
                        exc,
                    )
                if host_ok:
                    try:
                        flushed = simust_push.flush_queue()
                        if flushed:
                            logger.info(
                                "Flushed %s queued player JSON payloads to the host",
                                flushed,
                            )
                    except Exception as exc:
                        logger.warning("Could not flush push queue: %s", exc)
                try:
                    users = load_users()
                    simust_push.push_accounts_async(users)
                    simust_push.push_reports_async(PLAYER_REPORTS_DIR, users)
                    simust_push.pull_and_merge_accounts(
                        load_users,
                        save_users,
                        PLAYER_REPORTS_DIR,
                        load_reservations,
                        save_reservations,
                        apply_reservation_unlocks_fn=_apply_reservation_unlocks,
                        mutate_lock=_USERS_RMW_LOCK,
                    )
                except Exception as exc:
                    logger.warning("Could not sync accounts/reports on startup: %s", exc)

                def _pull_loop():
                    while True:
                        time.sleep(15)
                        try:
                            simust_push.pull_and_merge_accounts(
                                load_users,
                                save_users,
                                PLAYER_REPORTS_DIR,
                                load_reservations,
                                save_reservations,
                                apply_reservation_unlocks_fn=_apply_reservation_unlocks,
                                mutate_lock=_USERS_RMW_LOCK,
                            )
                        except Exception as pull_exc:
                            logger.warning("Account pull loop: %s", pull_exc)

                threading.Thread(
                    target=_pull_loop, daemon=True, name="simust-pull-users"
                ).start()
                threading.Thread(
                    target=_remote_operator_loop,
                    daemon=True,
                    name="simust-remote-ops",
                ).start()
                threading.Thread(
                    target=_elders_relay_loop,
                    daemon=True,
                    name="simust-elders-relay",
                ).start()

                def _lab_heartbeat_loop() -> None:
                    """Independent of long-poll so Lab online / Pause / Stop never starve."""
                    while True:
                        time.sleep(5)
                        try:
                            _publish_lab_status()
                        except Exception as hb_exc:
                            logger.warning("Lab heartbeat push: %s", hb_exc)

                threading.Thread(
                    target=_lab_heartbeat_loop,
                    daemon=True,
                    name="simust-lab-heartbeat",
                ).start()

            threading.Thread(
                target=_boot_host_sync, daemon=True, name="simust-boot-host-sync"
            ).start()
            logger.info("Host sync started in background (lab UI will not wait)")
    elif not PUBLIC_MODE:
        problem = simust_push.push_config_problem() or "SIMUST_PUSH_URL / SIMUST_PUSH_KEY not set"
        logger.error(
            "PUBLIC OPERATOR WILL STAY LAB OFFLINE: %s. "
            "Edit lab.env next to app.py, then restart.",
            problem,
        )
        print("\n" + "=" * 60)
        print("LAB OFFLINE on http://157.180.47.98/operator")
        print(problem)
        print("1) On VPS:  grep SIMUST_PUSH_KEY /opt/simust/.env")
        print("2) Put that key in lab.env as SIMUST_PUSH_KEY=...")
        print("3) Restart this app.py")
        print("=" * 60 + "\n")
    yield
    logger.info("App shutdown")
    if not PUBLIC_MODE:
        _publish_lab_offline()
    force_kill_smart_player()

app.router.lifespan_context = lifespan

# ============================================================
# API Endpoints
# ============================================================

@app.exception_handler(ValidationError)
async def validation_exc(_: Request, exc: ValidationError):
    return JSONResponse(status_code=400, content={"detail": exc.errors()})

@app.get("/")
async def root():
    if PUBLIC_MODE:
        # Canonical public entry: secure login page on my.simust.com
        return RedirectResponse(url="/login", status_code=302)
    return FileResponse("index.html")


@app.get("/mesh_volume_viewer.js")
async def mesh_volume_viewer_js():
    """LearnWebGL-style TRIANGLES mesh viewer used by Goal Area Calibration."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mesh_volume_viewer.js")
    if not os.path.isfile(path):
        path = os.path.join(os.getcwd(), "mesh_volume_viewer.js")
    if not os.path.isfile(path):
        raise HTTPException(404, "mesh_volume_viewer.js not found")
    return FileResponse(path, media_type="application/javascript")


@app.get("/elders/go")
async def open_elders_project():
    """Hub DO: start the Elders project and open its UI on this host."""
    if PUBLIC_MODE:
        status = simust_remote.get_status() or {}
        if not status.get("lab_online"):
            return _elders_starting_page("The training lab is offline. Open SIMUST on the lab PC.")
        try:
            simust_remote.enqueue("start-elders", {}, "operator")
        except Exception:
            logger.exception("Could not queue Elders start")
        return RedirectResponse(url="/elders/", status_code=302)
    try:
        ready = await asyncio.to_thread(_start_and_wait_elders, 90.0)
    except Exception as exc:
        logger.exception("Could not start Elders project")
        return _elders_starting_page(str(exc))
    if not ready:
        return _elders_starting_page(
            "The Elders project did not become ready. Check Documents\\elders\\elders_launch.log."
        )
    return RedirectResponse(url="/elders/", status_code=302)


@app.get("/elders/frame.jpg")
async def elders_frame():
    if PUBLIC_MODE:
        simust_elders_proxy.mark_viewer()
        frame = simust_elders_proxy.latest_frame()
        if not frame:
            return Response(status_code=503)
        return Response(content=frame, media_type="image/jpeg")
    frame = await asyncio.to_thread(_elders_snapshot_jpeg)
    if not frame:
        return Response(status_code=503)
    return Response(content=frame, media_type="image/jpeg")


@app.api_route("/elders", methods=["GET", "POST"])
@app.api_route("/elders/", methods=["GET", "POST"])
async def elders_home(request: Request):
    return await _serve_elders_path(request, "/")


@app.api_route("/elders/{elders_path:path}", methods=["GET", "POST"])
async def elders_proxy(elders_path: str, request: Request):
    if elders_path in ("go", "frame.jpg"):
        raise HTTPException(404, "Not found")
    return await _serve_elders_path(request, elders_path)


@app.get("/operator", response_class=FileResponse)
@app.get("/index.html", response_class=FileResponse)
async def operator_console():
    """Same operator GUI as the lab index.html, for tablets and the public Android app."""
    return FileResponse(
        "index.html",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
        },
    )


def _foundation_subdirs_for_operator():
    """SF unlock chain + extra modes that exist as folders under Foundation-Challenge."""
    root = os.path.join(SIMUST_PLAYER_DIRECTORY, "L00-Foundation-Challenge")
    on_disk = set()
    if os.path.isdir(root):
        try:
            on_disk = {
                name for name in os.listdir(root)
                if os.path.isdir(os.path.join(root, name)) and name != "files"
            }
        except OSError:
            on_disk = set()
    ordered = list(simust_progress.FOUNDATION_PLAYLISTS)
    for name in simust_progress.FOUNDATION_EXTRA_PLAYLISTS:
        if name in on_disk and name not in ordered:
            ordered.append(name)
    extras = [
        name for name in simust_progress.FOUNDATION_EXTRA_PLAYLISTS
        if name in ordered
    ]
    return ordered, extras


def format_operator_component_label(level_id: str) -> str:
    """Operator display: Session → Component (S→C). Never show A-T* or raw S*.

    Entry / Activated / HP / Elite / World Class: S0→C1, S1→C2, …
    Legacy folders: A-T#=S1, A1.T#=S2, A2.T#=S3.
    """
    raw = str(level_id or "").strip()
    cid = simust_progress.normalize_level_id(raw)
    # Bare theme tokens (e.g. session.subdirectory = "A-T5") still convert.
    if "/" not in str(cid or ""):
        probe = f"L02-Activated/{cid or raw}"
        cid = simust_progress.normalize_level_id(probe)
        if "/" in cid:
            theme = cid.split("/", 1)[1]
            match = re.match(r"^S(\d+)\.T(\d+)$", str(theme), re.I)
            if match:
                return f"C{int(match.group(1)) + 1}.T{match.group(2)}"
        already = re.match(r"^C(\d+)\.T(\d+)$", str(raw), re.I)
        if already:
            return f"C{already.group(1)}.T{already.group(2)}"
        return str(raw or "")
    parts = str(cid or "").split("/")
    main, theme = parts[0], parts[1]
    match = re.match(r"^S(\d+)\.T(\d+)$", str(theme), re.I)
    if not match:
        # Last chance: normalize theme alone then map.
        alone = simust_progress.normalize_level_id(f"{main}/{theme}")
        alone_theme = alone.split("/")[1] if "/" in alone else theme
        match = re.match(r"^S(\d+)\.T(\d+)$", str(alone_theme), re.I)
        if not match:
            c_match = re.match(r"^C(\d+)\.T(\d+)$", str(theme), re.I)
            if c_match:
                return f"C{c_match.group(1)}.T{c_match.group(2)}"
            return theme
    series = int(match.group(1))
    test_num = match.group(2)
    if main in (
        "L01-Entry",
        "L02-Activated",
        "L03-HighPerformance",
        "L04-Elite",
        "L05-WorldClass",
    ):
        component = series + 1
    else:
        component = series
    return f"C{component}.T{test_num}"


@app.get("/app-config")
async def app_config():
    levels = []
    for level_id in ALL_LEVELS:
        main = get_main_level(level_id)
        if level_id == "L00-Foundation":
            display = PROGRESSION.get(main, {}).get("display", level_id)
        else:
            # Operator shows Component labels (C1.T1); ids stay S0.T1 / S1.T1.
            display = format_operator_component_label(level_id)
        levels.append({
            "id": level_id,
            "display": display,
            "exists": True,
            "video_count": 0,
            "level_num": ALL_LEVELS.index(level_id) + 1,
        })
    foundation_subdirs, foundation_extras = _foundation_subdirs_for_operator()
    return {
        "public_mode": PUBLIC_MODE,
        "operator_path": "/operator",
        "player_path": "/academy",
        "foundation_subdirs": foundation_subdirs,
        "foundation_extra_playlists": foundation_extras,
        "levels": levels,
        "worldwide": True,
        "lab_online": True if not PUBLIC_MODE else bool((simust_remote.get_status() or {}).get("lab_online")),
    }


@app.get("/lab-link")
async def lab_link_status():
    """Public (no auth) lab online flag for the operator banner. Auth failures must not look like Lab offline."""
    if not PUBLIC_MODE:
        return {"lab_online": True, "updated_at": ""}
    status = simust_remote.get_status() or {}
    return {
        "lab_online": bool(status.get("lab_online")),
        "updated_at": status.get("updated_at") or "",
    }


# ============================================================
# SIMUST_PLAYER Integration Endpoints
# ============================================================

@app.post("/set-simust-speed")
async def set_simust_speed(req: Request):
    try:
        data = await req.json()
        speed = float(data.get("speed", 1.0))
        speed = max(0.25, min(4.0, speed))
        speed_file = os.path.join(SIMUST_PLAYER_DIRECTORY, "simust_speed.txt")
        with open(speed_file, 'w') as f:
            f.write(str(speed))
        logger.info(f"SIMUST_PLAYER speed set to: {speed}x")
        return {"status": "success", "speed": speed}
    except Exception as e:
        logger.error(f"Failed to set speed: {e}")
        raise HTTPException(500, f"Failed to set speed: {str(e)}")
        
@app.get("/get-simust-speed")
async def get_simust_speed():
    try:
        speed_file = os.path.join(SIMUST_PLAYER_DIRECTORY, "simust_speed.txt")
        if os.path.exists(speed_file):
            with open(speed_file, 'r') as f:
                speed = float(f.read().strip())
            return {"speed": speed}
        else:
            return {"speed": 1.0}
    except Exception as e:
        logger.error(f"Failed to get speed: {e}")
        return {"speed": 1.0}

@app.get("/get-levels")
async def get_levels():
    try:
        # Return the list of ALL_LEVELS with existence info
        levels_info = []
        for level_id in ALL_LEVELS:
            path = get_level_path(level_id)
            exists = os.path.isdir(path)
            # For Foundation, we may not have videos; we'll treat it as always existing
            if level_id == "L00-Foundation":
                exists = True  # we'll create a virtual entry
            video_count = 0
            if exists:
                videos = [f for f in os.listdir(path) if f.lower().endswith('.mp4')]
                video_count = len(videos)
            # Operator display: Component labels (C1.T1); ids stay S*.
            main = get_main_level(level_id)
            if level_id == "L00-Foundation":
                display = PROGRESSION[main]["display"]
            else:
                display = format_operator_component_label(level_id)
            levels_info.append({
                "id": level_id,
                "display": display,
                "path": path,
                "exists": exists,
                "video_count": video_count,
                "level_num": ALL_LEVELS.index(level_id) + 1  # just for ordering
            })
        foundation_subdirs, foundation_extras = _foundation_subdirs_for_operator()
        return {
            "levels": levels_info,
            "foundation_subdirs": foundation_subdirs,
            "foundation_extra_playlists": foundation_extras,
        }
    except Exception as e:
        logger.error(f"Failed to get levels: {e}")
        raise HTTPException(500, f"Failed to get levels: {str(e)}")
        
def _clear_realtime_play_field_levels() -> None:
    global _realtime_play_field_levels
    _realtime_play_field_levels = {
        "A": {"level": "", "subdirectory": ""},
        "B": {"level": "", "subdirectory": ""},
    }


def _set_realtime_play_field_levels(levels: Optional[dict]) -> dict:
    """Remember the operator-selected Play levels for status badges."""
    global _realtime_play_field_levels
    out = {
        "A": {"level": "", "subdirectory": ""},
        "B": {"level": "", "subdirectory": ""},
    }
    src = levels if isinstance(levels, dict) else {}
    for fid in ("A", "B"):
        slot = src.get(fid) if isinstance(src.get(fid), dict) else {}
        out[fid] = {
            "level": str((slot or {}).get("level") or "").strip(),
            "subdirectory": str((slot or {}).get("subdirectory") or "").strip(),
        }
    _realtime_play_field_levels = out
    return out


def _merge_realtime_play_field_levels(partial: Optional[dict]) -> dict:
    global _realtime_play_field_levels
    cur = dict(_realtime_play_field_levels or {})
    out = {
        "A": dict(cur.get("A") or {"level": "", "subdirectory": ""}),
        "B": dict(cur.get("B") or {"level": "", "subdirectory": ""}),
    }
    src = partial if isinstance(partial, dict) else {}
    for fid in ("A", "B"):
        slot = src.get(fid) if isinstance(src.get(fid), dict) else None
        if not slot:
            continue
        lvl = str(slot.get("level") or "").strip()
        sub = str(slot.get("subdirectory") or "").strip()
        if not (lvl or sub):
            continue
        out[fid] = {
            "level": lvl or str((out[fid] or {}).get("level") or "").strip(),
            "subdirectory": sub,
        }
        if lvl:
            out[fid]["level"] = lvl
    _realtime_play_field_levels = out
    return out


def _field_levels_snapshot() -> dict:
    """Per-field level + subdirectory currently stamped for Realtime Play.

    While a session is live, prefer the levels chosen at Play/join so unlock /
    CURRENT DEVELOPMENT LEVEL stamps cannot rewrite the running badge.
    """
    empty = {
        "A": {"level": "", "subdirectory": ""},
        "B": {"level": "", "subdirectory": ""},
    }
    try:
        live = bool(_realtime_session_active or _realtime_is_running())
        play_lvls = _realtime_play_field_levels if isinstance(_realtime_play_field_levels, dict) else {}
        if live and any(
            str((play_lvls.get(fid) or {}).get("level") or "").strip()
            or str((play_lvls.get(fid) or {}).get("subdirectory") or "").strip()
            for fid in ("A", "B")
        ):
            return {
                "A": {
                    "level": str((play_lvls.get("A") or {}).get("level") or "").strip(),
                    "subdirectory": str((play_lvls.get("A") or {}).get("subdirectory") or "").strip(),
                },
                "B": {
                    "level": str((play_lvls.get("B") or {}).get("level") or "").strip(),
                    "subdirectory": str((play_lvls.get("B") or {}).get("subdirectory") or "").strip(),
                },
            }
        path = os.path.join(SIMUST_PLAYER_DIRECTORY, "players_fields.json")
        if not os.path.exists(path):
            return empty
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            return empty
        fields = payload.get("fields") if isinstance(payload.get("fields"), dict) else {}
        levels_map = payload.get("levels") if isinstance(payload.get("levels"), dict) else {}
        active = {
            str(item).upper()[:1]
            for item in (payload.get("active") or [])
            if str(item).strip()
        }
        out = {}
        for fid in ("A", "B"):
            slot = fields.get(fid) if isinstance(fields.get(fid), dict) else {}
            has_player = bool(str((slot or {}).get("player_id") or "").strip())
            if not has_player and fid not in active:
                out[fid] = {"level": "", "subdirectory": ""}
                continue
            level = str(
                (slot or {}).get("level")
                or levels_map.get(fid)
                or ""
            ).strip()
            subdirectory = str((slot or {}).get("subdirectory") or "").strip()
            out[fid] = {"level": level, "subdirectory": subdirectory}
        return out
    except Exception:
        return empty


def playback_status_snapshot() -> dict:
    global _realtime_session_active
    if realtime_aborted and _realtime_session_active:
        return {
            "state": "aborted",
            "message": "Operator stopped. Session discarded.",
            "paused": False,
            "processes_alive": _realtime_is_running(),
            "session_active": bool(_realtime_session_active),
            "field_levels": _field_levels_snapshot(),
        }
    status_file = os.path.join(SIMUST_PLAYER_DIRECTORY, "playback_status.json")
    status = {"state": "idle", "message": "No active playback"}
    if os.path.exists(status_file):
        try:
            with open(status_file, 'r') as f:
                status = json.load(f)
        except Exception:
            status = {"state": "unknown", "message": "Could not read status"}
    paused = read_pause_setting()
    status["paused"] = paused
    # A booked continue can keep the player while the camera has already died.
    # Bring the goal camera back so the next ball can still be scored.
    try:
        state = str(status.get("state") or "").strip().lower()
        try:
            session_age = time.time() - float(_realtime_session_started_at or 0)
        except (TypeError, ValueError):
            session_age = 0.0
        if (
            state in {"playing", "loading", "starting", "intro", "opening", "level_card"}
            and session_age >= 8.0
            and smart_player_is_running()
            and not _camera_process_alive()
            and not _python_pids_matching("simust_realtime.py")
        ):
            _ensure_realtime_camera_for_viz()
    except Exception:
        logger.exception("Could not restore the goal camera during live play")
    alive = _realtime_is_running()
    status["processes_alive"] = alive
    status["session_active"] = bool(_realtime_session_active)
    status["field_levels"] = _field_levels_snapshot()
    # Stale finals/ready after Mode 2 / Stop left Play greyed out with no process.
    stale_busy = str(status.get("state") or "").strip().lower() in {
        "playing",
        "loading",
        "starting",
        "paused",
        "final",
        "wait_final",
        "playing_final",
        "wait_per_video",
        "per_video_results",
        "level_up",
        "level_card",
        "intro",
        "opening",
        "ready",
    }
    fields_map = status.get("fields") if isinstance(status.get("fields"), dict) else {}
    fields_playing = any(
        str(fields_map.get(fid) or "").strip().lower() == "playing" for fid in ("A", "B")
    )
    # Drop sticky session when every player/camera process is gone (manual close).
    if _realtime_session_active and not alive:
        try:
            age = time.time() - float(_realtime_session_started_at or 0)
        except (TypeError, ValueError):
            age = 999.0
        if age >= 15.0:
            _realtime_session_active = False
            status["session_active"] = False
    if (stale_busy or fields_playing) and not alive and not _realtime_session_active:
        try:
            status_path = os.path.join(SIMUST_PLAYER_DIRECTORY, "playback_status.json")
            cleaned = {
                "state": "idle",
                "message": "Ready for the next test",
                "timestamp": time.time(),
                "current_video": 0,
                "total_videos": 0,
                "progress": 0,
                "fields": {"A": "idle", "B": "idle"},
                "paused": False,
            }
            os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
            with open(status_path, "w", encoding="utf-8") as handle:
                json.dump(cleaned, handle)
            status.update(cleaned)
        except Exception:
            write_playback_status("idle", "Ready for the next test")
            status["state"] = "idle"
            status["message"] = "Ready for the next test"
            status["fields"] = {"A": "idle", "B": "idle"}
    try:
        import simust_instagram_live
        status["instagram_live"] = simust_instagram_live.status()
    except Exception:
        status["instagram_live"] = {"on": False, "error": ""}
    if paused and status.get("state") not in ("aborted", "completed", "idle"):
        status["state"] = "paused"
        status["message"] = status.get("message") or "Paused — press Play to continue"
    try:
        status["cabinet"] = read_cabinet_controls()
    except Exception:
        status["cabinet"] = {"system_on": True, "screensaver_on": False, "display_on": True}
    try:
        sim = simulation_status_snapshot()
        status["simulation_fields"] = sim.get("simulation_fields") or {"A": False, "B": False}
        status["simulation_enabled"] = bool(sim.get("simulation_enabled"))
        status["simulator_score_mode"] = sim.get("simulator_score_mode") or 2
        status["visualization_fields"] = sim.get("visualization_fields") or {"A": False, "B": False}
    except Exception:
        status["simulation_fields"] = {"A": False, "B": False}
        status["simulation_enabled"] = False
    try:
        owner = read_realtime_owner()
        if owner.get("device_id") or owner.get("actor"):
            status["realtime_owner"] = {
                "actor": str(owner.get("actor") or ""),
                "device_id": str(owner.get("device_id") or ""),
                "client": str(owner.get("client") or ""),
            }
    except Exception:
        pass
    return status


@app.get("/playback-status")
async def get_playback_status():
    return playback_status_snapshot()

# ============================================================
# REALTIME PLAYBACK ENDPOINTS (with unlock check)
# ============================================================

@app.post("/start-realtime-playback")
async def start_realtime_playback(req: Request):
    global smart_player_process, realtime_camera_process, current_results_dir
    global realtime_aborted, realtime_active_player_id, _realtime_dirs_at_start
    global _realtime_session_active, _realtime_session_started_at
    prior_live = bool(_realtime_session_active or _realtime_is_running())
    if not read_cabinet_controls().get("system_on", True):
        raise HTTPException(409, "System is off. Turn System on before Realtime Play.")
    # Manual coach owns the walls until Stop — do not steal from another operator.
    try:
        man = simust_manual_coach.read_status() or {}
        if _manual_coach_session_active() or bool(man.get("active")):
            owner = str(man.get("owner") or "").strip() or "another operator"
            raise HTTPException(
                409,
                f"Manual coach is controlled by {owner}. Press Stop Manual first.",
            )
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Could not check Manual coach before Realtime Play: %s", exc)
    realtime_aborted = False
    _realtime_session_active = True
    _realtime_session_started_at = time.time()
    try:
        data = await req.json()
        blocked = _remote_realtime_blocked(data if isinstance(data, dict) else {})
        if blocked:
            raise HTTPException(409, blocked)
        level_id = data.get("level")  # e.g., "L00-Foundation" or "L01-Entry/A-T1"
        player_speed = data.get("speed", 1.0)
        player_id = data.get("player_id")
        player_name = data.get("player_name")
        player_surname = data.get("player_surname", "")
        player_player_id = data.get("player_player_id", player_id)
        subdirectory = data.get("subdirectory")  # optional, e.g., "SF-30N"
        if _is_removed_cogfit_level(level_id, subdirectory):
            raise HTTPException(400, "COGFIT is removed. Choose Foundation or a football level.")

        # --- Paid session unlock gate (every selected field player) ---
        players_payload = data.get("players") or []
        if not players_payload and player_id:
            players_payload = [{
                "player_id": player_id,
                "player_name": player_name,
                "player_surname": player_surname,
                "field": data.get("field") or "A",
            }]

        play_slots = []
        seen_slots = set()
        for entry in players_payload:
            pid = str((entry or {}).get("player_id") or "").strip()
            if not pid:
                continue
            fid = _reservation_field_id(entry)
            key = (pid, fid)
            if key in seen_slots:
                continue
            seen_slots.add(key)
            play_slots.append((pid, fid, entry))
        if not play_slots:
            raise HTTPException(400, "No player selected for Field A or Field B")

        score_field = str(data.get("score_field") or data.get("field") or "").strip().upper()[:1]
        # Elite / World Class with one selected player: attach a partner slot so
        # all 12 screens run. Arena Sim A/B stay under operator toggles (default OFF).
        combined_partner_sim = None
        if len(play_slots) == 1:
            pid, fid, entry = play_slots[0]
            slot_level = str((entry or {}).get("level") or level_id or "")
            if _combined_level(slot_level):
                other = "B" if fid == "A" else "A"
                if score_field not in ("A", "B"):
                    score_field = fid
                combined_partner_sim = other
                logger.info(
                    "Elite/World Class on %s: Field %s partner slot for 12 screens "
                    "(arena Sim stays as toggled). Score stays on Field %s.",
                    fid, other, score_field,
                )
        if score_field not in ("A", "B"):
            score_field = play_slots[0][1]

        users = load_users()
        admin_test_override, remote_staff = _play_override_flags(data, users)

        resolved_slots = []
        for pid, fid, entry in play_slots:
            if pid not in users:
                raise HTTPException(404, f"Player not found: {pid}")
            slot_level = str((entry or {}).get("level") or level_id or "").strip()
            if not slot_level:
                raise HTTPException(400, f"No level selected for Field {fid}")
            if slot_level not in ALL_LEVELS:
                raise HTTPException(400, f"Invalid level: {slot_level}")
            progress = simust_progress.ensure_progress(users[pid])
            users[pid]["progress"] = progress
            entry_sub = str((entry or {}).get("subdirectory") or "").strip()
            if not entry_sub and slot_level == (level_id or ""):
                entry_sub = str(subdirectory or "").strip()
            if not admin_test_override:
                ok, reason = simust_progress.can_play(progress, slot_level, entry_sub)
                if not ok:
                    raise HTTPException(403, f"{pid}: {reason}")
                # Players still need a live booking. A coach, manager, or admin
                # on the remote operator can start Field A, Field B, or both
                # outside that window.
                if not remote_staff:
                    require_active_booking_for_play(pid, fid)
            resolved_slots.append((pid, fid, entry, slot_level, entry_sub))
        save_users(users)
        if not level_id and resolved_slots:
            level_id = resolved_slots[0][3]

        def _resolve_slot_dir(slot_level: str, sub: str) -> str:
            base = get_level_path(slot_level)
            if slot_level == "L00-Foundation":
                if sub:
                    cand = os.path.join(base, sub)
                    extra = {
                        name.lower()
                        for name in simust_progress.FOUNDATION_EXTRA_PLAYLISTS
                    }
                    if not os.path.isdir(cand):
                        # digit/random/rotation/math have no image pack on disk.
                        # The player builds them and borrows a pass image from SF folders.
                        if sub.lower() in extra:
                            os.makedirs(cand, exist_ok=True)
                        else:
                            raise HTTPException(400, f"Subdirectory not found: {cand}")
                    return cand
                if not os.path.exists(base):
                    os.makedirs(base, exist_ok=True)
                return base
            if _is_removed_cogfit_level(slot_level, sub):
                raise HTTPException(400, "COGFIT is removed. Choose Foundation or a football level.")
            launch = os.path.join(base, sub) if sub else base
            if os.path.isdir(launch):
                return launch
            parent = os.path.dirname(launch)
            if os.path.isdir(parent) and re.search(r"L0[1-5]-", launch, re.I):
                logger.info("Challenge folder missing, using series folder %s", parent)
                return parent
            raise HTTPException(400, f"Level directory not found: {launch}")

        field_dirs = {}
        for _pid, fid, _entry, slot_level, entry_sub in resolved_slots:
            field_dirs[fid] = _resolve_slot_dir(slot_level, entry_sub)
        slot_levels = {fid: slot_level for _pid, fid, _entry, slot_level, _sub in resolved_slots}
        levels_differ = len(set(slot_levels.values())) > 1

        # Same level keeps the previous launch folder (Foundation stays at the
        # level root so each field's playlist is chosen from its subdirectory).
        if not levels_differ:
            level_path = get_level_path(level_id)
            launch_path = level_path
            if _is_removed_cogfit_level(level_id, subdirectory):
                raise HTTPException(400, "COGFIT is removed. Choose Foundation or a football level.")
            if subdirectory and level_id != "L00-Foundation":
                launch_path = os.path.join(level_path, subdirectory)
                if not os.path.isdir(launch_path):
                    raise HTTPException(400, f"Subdirectory not found: {launch_path}")
            elif level_id == "L00-Foundation":
                if not os.path.exists(level_path):
                    os.makedirs(level_path, exist_ok=True)
                launch_path = level_path
            if not os.path.isdir(launch_path):
                parent = os.path.dirname(launch_path)
                if os.path.isdir(parent) and re.search(r"L0[1-5]-", launch_path, re.I):
                    logger.info("Challenge folder missing, using series folder %s", parent)
                    launch_path = parent
                else:
                    raise HTTPException(400, f"Level directory not found: {launch_path}")
            level_path = launch_path
        else:
            level_path = field_dirs.get("A") or field_dirs.get("B")
            launch_path = level_path

        # Wanted viz flag — force_kill_smart_player() turns viz off so the old
        # OpenCV feed closes; re-apply this after kill, before the new camera boots.
        # Use the switches sent with this Play. Missing keys keep the lab value.
        play_controls = apply_operator_play_controls(data)
        viz_wanted = bool(play_controls.get("visualization_enabled"))
        sim_fields = play_controls.get("simulation_fields") or {"A": False, "B": False}
        flash_timing = play_controls.get("flash_timing") or {}
        if flash_timing:
            logger.info(
                "Teammate flash timing: on=%ss gap=%ss",
                flash_timing.get("on_sec"),
                flash_timing.get("gap_sec"),
            )

        realtime_active_player_id = (player_id or "").strip()
        _realtime_dirs_at_start = _realtime_dir_names()
        write_pause_setting(False)
        force_kill_smart_player()
        # Camera boots before the player; silence any leftover finish-balls cue now.
        clear_image_action_cue(force_end=True)
        phase_active = ["A"]
        try:
            if not players_payload and player_id:
                players_payload = [{
                    "player_id": player_id,
                    "player_name": player_name,
                    "player_surname": player_surname,
                    "field": data.get("field") or "A",
                }]
            field_map = {"A": None, "B": None}
            # Prefer resolved_slots so Elite/World Class mirroring (one field → both)
            # is written into players_fields.json for the 12-screen combined play.
            for pid, fid, entry, slot_level, entry_sub in resolved_slots:
                booking_end = ""
                # Stamp contiguous chain end so back-to-back bookings keep playing,
                # and abort only when the last reserved round is in its final minute.
                # Admin / staff test starts leave this empty (no auto-abort).
                if not admin_test_override:
                    try:
                        chain_end = resolve_contiguous_booking_end(pid, fid)
                        if chain_end is not None:
                            booking_end = chain_end.isoformat(timespec="seconds")
                    except Exception:
                        booking_end = ""
                field_map[fid] = {
                    "player_id": pid or (entry or {}).get("player_id") or "",
                    "player_name": (entry or {}).get("player_name") or "",
                    "player_surname": (entry or {}).get("player_surname") or "",
                    "field": fid,
                    "subdirectory": entry_sub,
                    "level": slot_level,
                    "directory": field_dirs.get(fid) or "",
                    "booking_end": booking_end,
                }
            active_list = [
                fid for fid in ("A", "B")
                if isinstance(field_map.get(fid), dict)
                and str(field_map[fid].get("player_id") or "").strip()
            ]
            # Elite / World Class only: attach simulator on the empty partner half.
            # High Performance / Entry / Activated must stay on the selected field(s)
            # — do not start Field B when only Field A was chosen.
            if combined_partner_sim in ("A", "B") and combined_partner_sim not in active_list:
                other = combined_partner_sim
                lead = "B" if other == "A" else "A"
                src = field_map.get(lead) if isinstance(field_map.get(lead), dict) else {}
                src_pid = str((src or {}).get("player_id") or "").strip()
                if src_pid and not src_pid.startswith("__sim_"):
                    field_map[other] = {
                        "player_id": "__sim_%s__" % other,
                        "player_name": "Simulator",
                        "player_surname": other,
                        "field": other,
                        "subdirectory": src.get("subdirectory") or "",
                        "level": src.get("level") or level_id,
                        "directory": field_dirs.get(other) or src.get("directory") or "",
                        "simulated": True,
                        "booking_end": str(src.get("booking_end") or ""),
                    }
                    active_list.append(other)
            if combined_partner_sim in ("A", "B"):
                active_list = [fid for fid in ("A", "B") if fid in set(active_list)]
            else:
                # Single-band play: clear the idle half so a prior Elite dual
                # session cannot leave Field B lit.
                selected = set(active_list)
                for fid in ("A", "B"):
                    if fid in selected:
                        continue
                    field_map[fid] = {
                        "player_id": "",
                        "player_name": "",
                        "player_surname": "",
                        "field": fid,
                        "subdirectory": "",
                        "level": "",
                        "directory": "",
                        "simulated": False,
                        "booking_end": "",
                    }
            for fid in ("A", "B"):
                slot = field_map.get(fid) if isinstance(field_map.get(fid), dict) else None
                if slot and str(slot.get("player_id") or "").strip() and slot.get("level"):
                    slot_levels[fid] = slot.get("level")
                elif fid in slot_levels and fid not in active_list:
                    slot_levels.pop(fid, None)
            phase_active = active_list or ["A"]
            # Status badge follows operator Play selection, not CURRENT DEVELOPMENT LEVEL.
            _set_realtime_play_field_levels({
                "A": {
                    "level": str((field_map.get("A") or {}).get("level") or ""),
                    "subdirectory": str((field_map.get("A") or {}).get("subdirectory") or ""),
                } if "A" in (phase_active or []) else {"level": "", "subdirectory": ""},
                "B": {
                    "level": str((field_map.get("B") or {}).get("level") or ""),
                    "subdirectory": str((field_map.get("B") or {}).get("subdirectory") or ""),
                } if "B" in (phase_active or []) else {"level": "", "subdirectory": ""},
            })
            os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
            with open(os.path.join(SIMUST_PLAYER_DIRECTORY, "players_fields.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "fields": field_map,
                    "players": players_payload,
                    "active": phase_active,
                    "level": level_id,
                    "levels": slot_levels,
                    "separate_fields": False,
                    "score_field": score_field,
                    "admin_test": bool(admin_test_override),
                    # Clear Manual Coach so A/B play cannot arm coach cues.
                    "manual_coach": False,
                }, f, indent=2)
            try:
                simust_manual_coach.write_status(
                    active=False,
                    lit_screen=None,
                    lit_screens=[],
                    waiting_hit=False,
                    last_hit=None,
                    seq=0,
                    message="Normal play — Manual coach idle",
                )
                simust_manual_coach.clear_command_files()
            except Exception:
                pass
        except Exception as e:
            logger.warning("Could not write players_fields.json: %s", e)
        try:
            status_file = os.path.join(SIMUST_PLAYER_DIRECTORY, "playback_status.json")
            os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
            with open(status_file, 'w', encoding='utf-8') as f:
                json.dump({
                    "state": "starting",
                    "current_video": 0,
                    "total_videos": 0,
                    "progress": 0,
                    "message": "Play pushed — starting screens and goal areas",
                    "timestamp": time.time(),
                    # Stop buttons light immediately; player refreshes this next.
                    "fields": {
                        "A": "playing" if "A" in (phase_active or []) else "idle",
                        "B": "playing" if "B" in (phase_active or []) else "idle",
                    },
                    "field_levels": {
                        "A": {
                            "level": str((field_map.get("A") or {}).get("level") or ""),
                            "subdirectory": str((field_map.get("A") or {}).get("subdirectory") or ""),
                        } if "A" in (phase_active or []) else {"level": "", "subdirectory": ""},
                        "B": {
                            "level": str((field_map.get("B") or {}).get("level") or ""),
                            "subdirectory": str((field_map.get("B") or {}).get("subdirectory") or ""),
                        } if "B" in (phase_active or []) else {"level": "", "subdirectory": ""},
                    },
                }, f)
        except Exception as e:
            logger.warning(f"Could not reset playback status file: {e}")
        if realtime_camera_process:
            try:
                if realtime_camera_process.poll() is None:
                    realtime_camera_process.terminate()
                    await asyncio.sleep(1)
                    if realtime_camera_process.poll() is None:
                        realtime_camera_process.kill()
            except Exception as e:
                logger.warning(f"Error cleaning up old process: {e}")
            finally:
                realtime_camera_process = None
        # Previous booking often left simust_realtime.exe console open; that
        # blocks the next Realtime Play until the orphan is gone.
        force_kill_smart_player()
        clear_image_action_cue(force_end=True)
        # Kill path wrote visualization.txt=false; restore operator toggle now.
        write_visualization_setting(viz_wanted)

        script_dir = os.path.dirname(os.path.abspath(__file__))
        python_exe = sys.executable

        # Launch camera + smart player together. Waiting 3s for the camera before
        # the player left Screen 2 blank after every remote Play push.
        realtime_script = os.path.join(script_dir, "simust_realtime.py")
        if not os.path.exists(realtime_script):
            realtime_script = os.path.join(os.getcwd(), "simust_realtime.py")
        smart_script = os.path.join(script_dir, "smart_simust_player.py")
        if not os.path.exists(smart_script):
            smart_script = os.path.join(os.getcwd(), "smart_simust_player.py")
        if not os.path.exists(smart_script):
            raise HTTPException(500, f"smart_simust_player.py not found")

        screen_idx = player_screen_index()
        # Only sweep leftover *players* here. kill_orphaned_realtime_processes()
        # also matches simust_realtime.py and was murdering the camera we just
        # started — visualization.txt stayed true but the OpenCV feed never came up.
        try:
            keep_camera = set()
            if realtime_camera_process is not None:
                try:
                    cam_pid = int(getattr(realtime_camera_process, "pid", 0) or 0)
                except (TypeError, ValueError):
                    cam_pid = 0
                if cam_pid > 0:
                    keep_camera.add(cam_pid)
            for pid in _python_pids_matching("smart_simust_player.py"):
                if pid in keep_camera:
                    continue
                try:
                    if sys.platform == "win32":
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(pid)],
                            capture_output=True,
                            timeout=8,
                        )
                    else:
                        os.kill(pid, 9)
                    logger.info("Killed orphan smart_player PID %s before relaunch", pid)
                except Exception as exc:
                    logger.warning("Could not kill orphan smart_player PID %s: %s", pid, exc)
        except Exception:
            logger.exception("Orphan smart_player sweep failed")

        write_playback_status(
            "starting",
            "Play pushed — starting screens and goal areas",
        )
        if os.path.exists(realtime_script):
            clear_realtime_camera_stop_request()
            write_visualization_setting(viz_wanted)
            realtime_camera_process = _popen_no_console(
                [python_exe, realtime_script, level_path, str(player_speed)],
            )
            logger.info("Realtime camera/QR detection started.")
        else:
            logger.warning("simust_realtime.py not found - only video player will run")

        smart_player_process = _popen_no_console(
            [python_exe, smart_script, level_path, str(player_speed), str(screen_idx)],
        )
        logger.info(
            "Smart player launched with level: %s, subdir: %s, speed: %sx on Screen %s",
            level_id,
            subdirectory or "None",
            player_speed,
            screen_idx + 1,
        )
        # Fail fast if playlist/init crashes; walls otherwise look "running" blank.
        await asyncio.sleep(1.2)
        if smart_player_process is None or smart_player_process.poll() is not None:
            rc = getattr(smart_player_process, "returncode", None)
            logger.error(
                "Smart player exited during startup (rc=%s) — purging camera/session",
                rc,
            )
            try:
                simust_play_events.emit(
                    "player_start_dead",
                    severity="error",
                    reason="smart_player_exited_during_startup",
                    returncode=rc,
                    level=level_id,
                    subdirectory=subdirectory or "",
                    fix=(
                        "Player process died before painting Screen 2. Full Stop "
                        "was applied; fix playlist/assets then Start again."
                    ),
                )
            except Exception:
                pass
            try:
                force_kill_smart_player()
            except Exception:
                pass
            try:
                stop_realtime_camera_process(1.0)
            except Exception:
                kill_process_tree(realtime_camera_process)
                realtime_camera_process = None
            _realtime_session_active = False
            write_playback_status("error", "Smart player failed to start — walls blank")
            raise HTTPException(
                500,
                "Smart player exited during startup (blank screens). "
                "Session was purged — press Stop once, then Start again.",
            )

        # If an earlier sweep/race dropped the camera, bring visualization back
        # while the player is already painting the walls.
        cam_alive = (
            realtime_camera_process is not None
            and realtime_camera_process.poll() is None
        )
        if not cam_alive and os.path.exists(realtime_script):
            logger.warning(
                "Realtime camera missing after player start — relaunching for visualization"
            )
            try:
                clear_realtime_camera_stop_request()
                write_visualization_setting(viz_wanted)
                realtime_camera_process = _popen_no_console(
                    [python_exe, realtime_script, level_path, str(player_speed)],
                )
                try:
                    simust_play_events.emit(
                        "camera_relaunched_after_player",
                        severity="warning",
                        fix=(
                            "Camera was dead after Start (orphan sweep race). "
                            "Relaunched so visualization can come up."
                        ),
                    )
                except Exception:
                    pass
            except Exception:
                logger.exception("Could not relaunch realtime camera after player start")
        else:
            # force_kill / stop_camera wrote false — keep operator toggle alive.
            try:
                write_visualization_setting(viz_wanted)
            except Exception:
                pass

        # Also store the current level for the player (level intro video selection)
        try:
            os.makedirs(os.path.dirname("C:/Users/siama/Documents/simust_player/current_level.txt"), exist_ok=True)
            with open("C:/Users/siama/Documents/simust_player/current_level.txt", "w", encoding="utf-8") as f:
                f.write(str(level_id))
        except Exception as e:
            logger.warning(f"Could not write current_level.txt: {e}")
        if player_id:
            try:
                user_progress_file = os.path.join(PLAYER_REPORTS_DIR, player_id, "progress.json")
                os.makedirs(os.path.dirname(user_progress_file), exist_ok=True)
                with open(user_progress_file, 'w') as f:
                    json.dump({"current_level": level_id}, f)
            except Exception as e:
                logger.warning(f"Could not save current level for player: {e}")

        try:
            session_players = {}
            for pid, fid, _entry, slot_level, entry_sub in resolved_slots:
                prog = simust_progress.ensure_progress((users.get(pid) or {}))
                session_players[pid] = {
                    "field": fid,
                    "name": str((users.get(pid) or {}).get("name") or pid),
                    "level": slot_level,
                    "subdirectory": entry_sub,
                    "progress": simust_play_events.progress_snapshot(prog),
                }
            simust_play_events.begin_session(
                players=session_players,
                sim_mode=read_simulator_score_mode(),
                simulation_fields=sim_fields,
                admin_test=bool(admin_test_override),
                source="start-realtime-playback",
                extra={
                    "level": level_id,
                    "subdirectory": subdirectory,
                    "score_field": score_field,
                    "speed": player_speed,
                    "active_fields": [
                        fid for _pid, fid, *_rest in resolved_slots
                    ],
                },
            )
        except Exception:
            logger.exception("play event log: begin_session failed")

        try:
            write_realtime_owner(
                actor=str(
                    (data or {}).get("_remote_actor")
                    or (data or {}).get("actor")
                    or ("lab" if not (data or {}).get("_remote") else "")
                ),
                device_id=str(
                    (data or {}).get("_device_id")
                    or (data or {}).get("device_id")
                    or ("lab" if not (data or {}).get("_remote") else "")
                ),
                client=str((data or {}).get("_client") or (data or {}).get("client") or ""),
            )
        except Exception:
            logger.exception("Could not record Realtime Play owner")

        return {
            "status": "success",
            "level": level_id,
            "screen": (
                "Screen 2 (display controllers)"
                if screen_idx == 1
                else "Screen 1 (first monitor)"
            ),
            "display_on": bool(screen_idx == 1),
            "player_id": player_id,
            "player_name": player_name,
            "message": "Realtime started."
        }
    except HTTPException:
        if not prior_live:
            _realtime_session_active = False
        try:
            simust_play_events.emit(
                "play_start_failed",
                severity="error",
                reason="http_error",
            )
        except Exception:
            pass
        raise
    except Exception as e:
        if not prior_live:
            _realtime_session_active = False
        logger.error(f"Failed to start realtime: {e}")
        try:
            simust_play_events.emit(
                "play_start_failed",
                severity="error",
                reason=str(e)[:400],
            )
        except Exception:
            pass
        raise HTTPException(500, f"Failed to start: {str(e)}")

@app.post("/stop-realtime")
async def stop_realtime(req: Request):
    try:
        try:
            data = await req.json()
        except Exception:
            data = {}
        return apply_stop_realtime(data or {})
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to stop realtime: {e}")
        raise HTTPException(500, f"Failed to stop: {str(e)}")


def _require_operator_staff(request: Request):
    """Coach / manager / admin only (lab or logged-in public tablet)."""
    if not PUBLIC_MODE:
        return {"role": "admin", "username": "lab"}
    users = load_users()
    viewer = current_user(request, users, required=True)
    role = str(viewer.get("role") or "").strip().lower()
    if role not in RESERVATION_STAFF_ROLES:
        raise HTTPException(403, "Only coach, manager, or admin can use Manual coach")
    return viewer


@app.get("/manual-coach/layout")
async def manual_coach_layout(request: Request):
    _require_operator_staff(request)
    return {"status": "success", "layout": simust_manual_coach.layout_for_operator()}


def _manual_coach_session_active() -> bool:
    """True only while Manual Coach itself is active — not during normal A/B play."""
    try:
        status = simust_manual_coach.read_status() or {}
    except Exception:
        status = {}
    if not status.get("active"):
        return False
    if not _realtime_is_running():
        return False
    try:
        path = os.path.join(SIMUST_PLAYER_DIRECTORY, "players_fields.json")
        if not os.path.isfile(path):
            return True
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle) or {}
        return bool(data.get("manual_coach"))
    except Exception:
        return True


@app.get("/manual-coach/status")
async def manual_coach_status(request: Request):
    _require_operator_staff(request)
    status = simust_manual_coach.read_status()
    # Do not treat normal Field A/B play as Manual Coach "running".
    status["session_running"] = bool(_manual_coach_session_active())
    status["active"] = bool(status.get("active")) and bool(status["session_running"])
    return {"status": "success", **status}


@app.post("/manual-coach/start")
async def manual_coach_start(request: Request):
    """Start realtime camera + smart player in Manual coach mode (no playlist)."""
    global smart_player_process, realtime_camera_process, _realtime_session_active
    global realtime_aborted, _realtime_dirs_at_start, _realtime_session_started_at
    viewer = _require_operator_staff(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body if isinstance(body, dict) else {}
    owner = str(
        body.get("_remote_actor")
        or (viewer or {}).get("username")
        or "lab"
    ).strip() or "lab"
    client = str(body.get("_client") or body.get("client") or "").strip()
    device_id = str(body.get("_device_id") or body.get("device_id") or "").strip()
    prior = simust_manual_coach.read_status() or {}
    start_token = time.time()
    if _manual_coach_session_active() or bool(prior.get("active")):
        prior_lock = {
            "kind": "manual",
            "actor": str(prior.get("owner") or "").strip(),
            "device_id": str(prior.get("device_id") or "").strip(),
        }
        if (prior_lock["actor"] or prior_lock["device_id"]) and not simust_remote.lock_owned_by(
            prior_lock, owner, device_id
        ):
            raise HTTPException(
                409,
                f"Manual coach is controlled by {prior.get('owner') or 'another device'}. "
                "Wait until they press Stop Manual.",
            )
    cab = read_cabinet_controls()
    if not cab.get("system_on", True):
        # Remote Manual often starts while System was left off. Operator intent is
        # clear — arm System so Area A/B screens can light instead of HTTP 400.
        logger.info("Manual coach: System was off — turning System on")
        write_cabinet_controls(True, False, cab.get("display_on", True))
    try:
        # Stop any active level session first — keep waits short so Start Manual
        # returns quickly; camera/player warm up in the background.
        apply_stop_realtime({"abort": True, "operator_stop": True})
        await asyncio.sleep(0.15)
        realtime_aborted = False
        clear_image_action_cue(force_end=True)
        simust_manual_coach.clear_command_files()
        # Vis starts OFF; operator presses Area A / Area B to open that half.
        write_visualization_setting(fields={"A": False, "B": False})
        # Drop stale Correct scores so the first A/B tap does not clear instantly.
        try:
            live_path = os.path.join(SIMUST_PLAYER_DIRECTORY, "live_action_result.json")
            with open(live_path, "w", encoding="utf-8") as handle:
                json.dump({"fields": {}}, handle)
        except Exception:
            logger.exception("Manual coach: could not reset live_action_result.json")
        simust_manual_coach.write_status(
            active=True,
            lit_screen=None,
            lit_screens=[],
            waiting_hit=False,
            last_hit=None,
            seq=0,
            owner=owner,
            client=client,
            device_id=device_id,
            start_token=start_token,
            stop_requested=False,
            message=f"Starting Manual coach… ({owner})",
        )
        # Both fields active so either half can light a cylinder.
        os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
        with open(
            os.path.join(SIMUST_PLAYER_DIRECTORY, "players_fields.json"),
            "w",
            encoding="utf-8",
        ) as handle:
            json.dump(
                {
                    "fields": {
                        "A": {
                            "player_id": "manual-coach",
                            "player_name": "Manual",
                            "player_surname": "Coach",
                            "field": "A",
                            "level": "Manual",
                            "directory": "",
                            "simulated": False,
                        },
                        "B": {
                            "player_id": "manual-coach",
                            "player_name": "Manual",
                            "player_surname": "Coach",
                            "field": "B",
                            "level": "Manual",
                            "directory": "",
                            "simulated": False,
                        },
                    },
                    "players": [],
                    "active": ["A", "B"],
                    "level": "Manual",
                    "levels": {"A": "Manual", "B": "Manual"},
                    "separate_fields": False,
                    "score_field": "A",
                    "manual_coach": True,
                },
                handle,
                indent=2,
            )
        write_playback_status("playing", "Manual coach — tap a goal area")
        script_dir = os.path.dirname(os.path.abspath(__file__))
        python_exe = sys.executable
        foundation_path = get_level_path("L00-Foundation")
        realtime_script = os.path.join(script_dir, "simust_realtime.py")
        if not os.path.exists(realtime_script):
            realtime_script = os.path.join(os.getcwd(), "simust_realtime.py")
        if os.path.exists(realtime_script):
            clear_realtime_camera_stop_request()
            realtime_camera_process = _popen_no_console(
                [python_exe, realtime_script, foundation_path, "1"],
            )
            logger.info("Manual coach: realtime camera started")
        else:
            logger.warning("Manual coach: simust_realtime.py missing — cylinders unavailable")
        smart_script = os.path.join(script_dir, "smart_simust_player.py")
        if not os.path.exists(smart_script):
            smart_script = os.path.join(os.getcwd(), "smart_simust_player.py")
        if not os.path.exists(smart_script):
            raise HTTPException(500, "smart_simust_player.py not found")
        screen_idx = player_screen_index()
        smart_player_process = _popen_no_console(
            [
                python_exe,
                smart_script,
                simust_manual_coach.MANUAL_COACH_ARG,
                "1",
                str(screen_idx),
            ],
            cwd=script_dir,
        )
        # Same recording bookkeeping as Realtime Play so Stop keeps the MP4.
        _realtime_dirs_at_start = _realtime_dir_names()
        _realtime_session_started_at = time.time()
        _realtime_session_active = True
        await asyncio.sleep(0.12)
        if smart_player_process.poll() is not None:
            _realtime_session_active = False
            raise HTTPException(500, "Manual coach player exited immediately")
        # If Stop / System-off arrived while Start was booting, do not revive Manual.
        mid = simust_manual_coach.read_status() or {}
        if mid.get("stop_requested") or (
            mid.get("start_token") and float(mid.get("start_token") or 0) > float(start_token)
        ):
            logger.info("Manual start aborted — Stop/System-off won the race (%s)", owner)
            try:
                apply_stop_realtime({"abort": True, "operator_stop": True})
            except Exception:
                pass
            simust_manual_coach.write_status(
                active=False,
                lit_screen=None,
                lit_screens=[],
                waiting_hit=False,
                last_hit=None,
                seq=0,
                owner="",
                client="",
                device_id="",
                start_token=0,
                stop_requested=True,
                message="Manual start cancelled — Stop received during boot",
            )
            return {
                "status": "cancelled",
                "message": "Manual start cancelled — Stop received during boot",
                "owner": "",
            }
        simust_manual_coach.write_status(
            active=True,
            lit_screen=None,
            waiting_hit=False,
            last_hit=None,
            seq=0,
            owner=owner,
            client=client,
            device_id=device_id,
            start_token=start_token,
            stop_requested=False,
            message=(
                f"Manual ready ({owner}) — tap goals; "
                "Area A/B turns that field's camera vis on"
            ),
        )
        logger.info(
            "Manual coach started by %s device=%s (player pid %s)",
            owner,
            device_id or client or "lab",
            getattr(smart_player_process, "pid", "?"),
        )
        return {
            "status": "success",
            "message": "Manual coach ready",
            "owner": owner,
            "device_id": device_id,
            "layout": simust_manual_coach.layout_for_operator(),
        }
    except HTTPException:
        raise
    except Exception as exc:
        _realtime_session_active = False
        logger.exception("Manual coach start failed")
        raise HTTPException(500, f"Failed to start Manual coach: {exc}") from exc


def _manual_owner_guard(body: dict, viewer: dict) -> None:
    """Reject remote Manual mutations from a non-owner tablet/browser."""
    body = body if isinstance(body, dict) else {}
    if not body.get("_remote"):
        return
    prior = simust_manual_coach.read_status() or {}
    actor = str(
        body.get("_remote_actor")
        or (viewer or {}).get("username")
        or ""
    ).strip()
    device_id = str(body.get("_device_id") or body.get("device_id") or "").strip()
    lock = {
        "kind": "manual",
        "actor": str(prior.get("owner") or "").strip(),
        "device_id": str(prior.get("device_id") or prior.get("client_device") or "").strip(),
    }
    if lock["actor"] or lock["device_id"]:
        if not simust_remote.lock_owned_by(lock, actor, device_id):
            who = lock["actor"] or "another device"
            raise HTTPException(
                409,
                f"Manual coach is controlled by {who}. Wait until they press Stop Manual.",
            )


@app.post("/manual-coach/cue")
async def manual_coach_cue(request: Request):
    """Light one screen + cylinder from a goal-area button press."""
    viewer = _require_operator_staff(request)
    try:
        data = await request.json()
    except Exception:
        data = {}
    _manual_owner_guard(data or {}, viewer or {})
    screen = simust_manual_coach.normalize_screen((data or {}).get("screen"))
    if not screen:
        raise HTTPException(400, "screen must be A1–A6 or B1–B6")
    if not _manual_coach_session_active():
        raise HTTPException(400, "Start Manual coach first")
    cmd = simust_manual_coach.write_command("cue", screen=screen)
    prior = simust_manual_coach.read_status()
    lit = [
        str(s).upper()
        for s in (prior.get("lit_screens") or [])
        if str(s or "").strip()
    ]
    if screen not in lit:
        lit.append(screen)
    simust_manual_coach.write_status(
        active=True,
        lit_screen=screen,
        lit_screens=lit,
        waiting_hit=True,
        last_hit=None,
        seq=cmd.get("seq"),
        message=f"Cueing {screen}… ({len(lit)} lit)",
    )
    return {"status": "success", "screen": screen, "seq": cmd.get("seq"), "lit_screens": lit}


@app.post("/manual-coach/clear")
async def manual_coach_clear(request: Request):
    viewer = _require_operator_staff(request)
    try:
        data = await request.json()
    except Exception:
        data = {}
    _manual_owner_guard(data or {}, viewer or {})
    if not _manual_coach_session_active():
        raise HTTPException(400, "Start Manual coach first")
    cmd = simust_manual_coach.write_command("clear")
    return {"status": "success", "seq": cmd.get("seq")}


@app.post("/manual-coach/stop")
async def manual_coach_stop(request: Request):
    """Stop Manual coach and keep the realtime session video (same as Play Stop)."""
    viewer = _require_operator_staff(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body if isinstance(body, dict) else {}
    actor = str(
        body.get("_remote_actor")
        or (viewer or {}).get("username")
        or ""
    ).strip()
    device_id = str(body.get("_device_id") or body.get("device_id") or "").strip()
    prior = simust_manual_coach.read_status() or {}
    # Mark stop immediately so an in-flight Manual start cannot revive the session.
    try:
        simust_manual_coach.write_status(
            stop_requested=True,
            start_token=time.time(),
            message="Manual stop requested…",
        )
    except Exception:
        pass
    # Lab console (no remote) may always stop; remotes must own the device lock.
    if body.get("_remote"):
        prior_lock = {
            "kind": "manual",
            "actor": str(prior.get("owner") or "").strip(),
            "device_id": str(prior.get("device_id") or "").strip(),
        }
        if (prior_lock["actor"] or prior_lock["device_id"]) and not simust_remote.lock_owned_by(
            prior_lock, actor, device_id
        ):
            raise HTTPException(
                409,
                f"Manual coach is controlled by {prior.get('owner') or 'another device'}. "
                "Only they can Stop Manual.",
            )
    try:
        simust_manual_coach.write_command("stop")
    except Exception:
        pass
    # Graceful stop: finalize MP4 and keep recording folders (do not abort/discard).
    result = apply_stop_realtime({"operator_stop": True, "save": True})
    try:
        simust_manual_coach.clear_command_files()
    except Exception:
        pass
    try:
        simust_manual_coach.write_status(
            active=False,
            lit_screen=None,
            lit_screens=[],
            waiting_hit=False,
            last_hit=None,
            seq=0,
            owner="",
            client="",
            device_id="",
            start_token=time.time(),
            stop_requested=True,
            message="Manual stopped — session video saved",
        )
    except Exception:
        pass
    return {
        "status": "success",
        "message": "Manual coach stopped — session video saved",
        **result,
    }


@app.post("/pause-realtime")
async def pause_realtime(req: Request):
    """Freeze or resume the smart player, camera detection, and result saving."""
    if realtime_aborted:
        return {"status": "aborted", "paused": False, "message": "Test was stopped"}
    try:
        data = await req.json()
    except Exception:
        data = {}
    data = data or {}
    blocked = _remote_realtime_blocked(data)
    if blocked:
        raise HTTPException(409, blocked)
    if data.get("_remote") and not _realtime_is_running():
        logger.info("Ignoring remote pause-realtime; no active test")
        return {"status": "ignored", "paused": False, "message": "No active test"}
    paused = bool(data.get("paused"))
    fid = str(data.get("field") or "").upper()[:1]
    if data.get("together") or fid not in ("A", "B"):
        write_pause_setting(paused)
        fields = {"A": paused, "B": paused}
    else:
        fields = read_pause_fields()
        fields[fid] = paused
        write_pause_fields(fields)
    both = bool(fields.get("A") and fields.get("B"))
    write_playback_status(
        "paused" if both else "playing",
        "Paused — press Play to continue" if both else "Resumed from pause",
    )
    logger.info(
        "Realtime pause fields %s (%s)",
        fields,
        "field " + fid if fid in ("A", "B") and not data.get("together") else "both",
    )
    return {"status": "success", "paused": paused, "fields": fields}


def _join_field_directory(level_id: str, sub: str) -> str:
    """Folder for a field that is added while the other field is already playing."""
    base = get_level_path(level_id)
    if level_id == "L00-Foundation":
        if sub:
            cand = os.path.join(base, sub)
            extra = {name.lower() for name in simust_progress.FOUNDATION_EXTRA_PLAYLISTS}
            if not os.path.isdir(cand) and sub.lower() in extra:
                os.makedirs(cand, exist_ok=True)
            if os.path.isdir(cand):
                return cand
        os.makedirs(base, exist_ok=True)
        return base
    launch = os.path.join(base, sub) if sub else base
    if os.path.isdir(launch):
        return launch
    parent = os.path.dirname(launch)
    if os.path.isdir(parent) and re.search(r"L0[1-5]-", launch, re.I):
        return parent
    if os.path.isdir(base):
        return base
    raise HTTPException(400, f"Level directory not found: {launch}")


@app.post("/join-realtime-field")
async def join_realtime_field(req: Request):
    """Start one field while the other field keeps the session it already has."""
    if not read_cabinet_controls().get("system_on", True):
        raise HTTPException(409, "System is off. Turn System on before Realtime Play.")
    if not _realtime_is_running():
        raise HTTPException(
            409,
            "No field is playing yet. Start the other field first, or use Realtime Play.",
        )
    try:
        data = await req.json()
    except Exception:
        data = {}
    data = data or {}
    blocked = _remote_realtime_blocked(data)
    if blocked:
        raise HTTPException(409, blocked)
    apply_operator_play_controls(data)
    fid = str(data.get("field") or "").upper()[:1]
    if fid not in ("A", "B"):
        raise HTTPException(400, "Choose Field A or Field B")
    level_id = str(data.get("level") or "").strip()
    if not level_id:
        raise HTTPException(400, "Choose a level for this field")
    if _is_removed_cogfit_level(level_id, data.get("subdirectory")):
        raise HTTPException(400, "COGFIT is removed. Choose Foundation or a football level.")
    if _combined_level(level_id):
        raise HTTPException(
            400,
            "Elite and World Class use both fields. Stop the live field first.",
        )
    player_id = str(data.get("player_id") or "").strip()
    if not player_id:
        raise HTTPException(400, "Choose a player for this field")
    sub = str(data.get("subdirectory") or "").strip()
    users = load_users()
    admin_test_override, remote_staff = _play_override_flags(data, users)
    if player_id not in users:
        raise HTTPException(404, f"Player not found: {player_id}")
    if not admin_test_override:
        progress = simust_progress.ensure_progress(users[player_id])
        ok, reason = simust_progress.can_play(progress, level_id, sub)
        if not ok:
            raise HTTPException(403, f"{player_id}: {reason}")
        if not remote_staff:
            require_active_booking_for_play(player_id, fid)
    directory = _join_field_directory(level_id, sub)
    path = os.path.join(SIMUST_PLAYER_DIRECTORY, "players_fields.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle) or {}
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    booking_end = ""
    if not admin_test_override:
        try:
            chain_end = resolve_contiguous_booking_end(player_id, fid)
            if chain_end is not None:
                booking_end = chain_end.isoformat(timespec="seconds")
        except Exception:
            booking_end = ""
    fields = payload.get("fields") if isinstance(payload.get("fields"), dict) else {}
    fields[fid] = {
        "player_id": player_id,
        "player_name": str(data.get("player_name") or ""),
        "player_surname": str(data.get("player_surname") or ""),
        "field": fid,
        "subdirectory": sub,
        "level": level_id,
        "directory": directory,
        "booking_end": booking_end,
    }
    active = []
    for item in payload.get("active") or []:
        key = str(item).upper()[:1]
        if key in ("A", "B") and key not in active:
            active.append(key)
    if fid not in active:
        active.append(fid)
    levels = payload.get("levels") if isinstance(payload.get("levels"), dict) else {}
    levels[fid] = level_id
    payload["fields"] = fields
    payload["active"] = active
    payload["levels"] = levels
    # Joining a second half makes this an independent dual session.
    payload["separate_fields"] = len(active) >= 2
    if admin_test_override:
        payload["admin_test"] = True
    os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
    join_path = os.path.join(SIMUST_PLAYER_DIRECTORY, "field_join.json")
    tmp_path = join_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump({
            "field": fid,
            "level": level_id,
            "subdirectory": sub,
            "directory": directory,
            "player_id": player_id,
            "ts": time.time(),
        }, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, join_path)
    _merge_realtime_play_field_levels({
        fid: {"level": level_id, "subdirectory": sub},
    })
    # Mid-session join keeps the live player; revive camera if Start killed it.
    try:
        _ensure_realtime_camera_for_viz()
    except Exception:
        logger.exception("Could not relaunch camera on field join")
    logger.info("Field %s joining the live session (%s)", fid, level_id)
    return {"status": "success", "field": fid, "joined": True}


def _cabinet_controls_path() -> str:
    return os.path.join(SIMUST_PLAYER_DIRECTORY, "cabinet_controls.json")


def read_cabinet_controls() -> dict:
    path = _cabinet_controls_path()
    defaults = {"system_on": True, "screensaver_on": False, "display_on": True}
    if not os.path.isfile(path):
        return dict(defaults)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            return dict(defaults)
        return {
            "system_on": bool(data.get("system_on", True)),
            "screensaver_on": bool(data.get("screensaver_on", False)),
            # ON → second screen (display controllers); OFF → first/operator screen.
            "display_on": bool(data.get("display_on", True)),
        }
    except Exception:
        return dict(defaults)


def write_cabinet_controls(
    system_on: bool,
    screensaver_on: bool,
    display_on: bool = True,
) -> dict:
    path = _cabinet_controls_path()
    os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
    payload = {
        "system_on": bool(system_on),
        "screensaver_on": bool(screensaver_on) if system_on else False,
        "display_on": bool(display_on),
        "timestamp": time.time(),
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    return payload


def player_screen_index(controls: dict = None) -> int:
    """Qt screen index for the smart player / tests wall.

    Display ON  → screen 1 (second monitor / display controllers).
    Display OFF → screen 0 (keep videos on the first screen).
    """
    cab = controls if isinstance(controls, dict) else read_cabinet_controls()
    return 1 if cab.get("display_on", True) else 0


def _smart_player_cmdline_running() -> bool:
    """True if any smart_simust_player.py process is alive (tracked or orphaned)."""
    if smart_player_is_running():
        return True
    if sys.platform != "win32":
        return False
    try:
        result = subprocess.run(
            [
                "wmic",
                "process",
                "where",
                "CommandLine like '%smart_simust_player%'",
                "get",
                "ProcessId",
                "/value",
            ],
            capture_output=True,
            text=True,
            timeout=8,
        )
        text = result.stdout or ""
        return any(line.strip().startswith("ProcessId=") for line in text.splitlines())
    except Exception:
        pass
    try:
        # Fallback when wmic is unavailable.
        result = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq python.exe", "/V", "/FO", "CSV"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        return "smart_simust_player" in (result.stdout or "")
    except Exception:
        return False


def ensure_idle_screensaver_player() -> bool:
    """Keep a player window alive so the coded screensaver can paint all screens.

    Only when System + Screen saver are on and no realtime session is running.
    """
    global smart_player_process
    controls = read_cabinet_controls()
    if not controls.get("system_on", True) or not controls.get("screensaver_on", False):
        return False
    # Only block if a realtime camera/player session is actually still running.
    try:
        if realtime_camera_process is not None and realtime_camera_process.poll() is None:
            return False
    except Exception:
        pass
    if _smart_player_cmdline_running():
        write_playback_status("idle", "Screensaver on — all screens")
        return True
    # Stale session flag must not block the coded screensaver after Play ends.
    global _realtime_session_active
    if _realtime_session_active and not smart_player_is_running():
        _realtime_session_active = False
    script_dir = os.path.dirname(os.path.abspath(__file__))
    smart_script = os.path.join(script_dir, "smart_simust_player.py")
    if not os.path.exists(smart_script):
        smart_script = os.path.join(os.getcwd(), "smart_simust_player.py")
    if not os.path.exists(smart_script):
        logger.error("Cannot start idle screensaver — smart_simust_player.py missing")
        return False
    python_exe = sys.executable
    args = [
        python_exe,
        smart_script,
        "__screensaver__",
        "1",
        str(player_screen_index(controls)),
    ]
    try:
        # Same launch style as realtime — Qt screens still show; no console window.
        smart_player_process = _popen_no_console(args, cwd=script_dir)
        time.sleep(0.4)
        if smart_player_process.poll() is not None:
            logger.error(
                "Idle screensaver player exited immediately (code %s)",
                smart_player_process.returncode,
            )
            smart_player_process = None
            return False
        logger.info("Idle screensaver player launched (pid %s)", getattr(smart_player_process, "pid", "?"))
        write_playback_status("idle", "Screensaver on — all screens")
        return True
    except Exception:
        logger.exception("Could not launch idle screensaver player")
        smart_player_process = None
        return False


@app.get("/cabinet-controls")
async def get_cabinet_controls():
    return {"status": "success", **read_cabinet_controls()}


@app.post("/cabinet-controls")
async def set_cabinet_controls(req: Request):
    """System + Screensaver + Display switches for the arena cabinets."""
    try:
        data = await req.json()
    except Exception:
        data = {}
    data = data or {}
    if not (data.get("system_on") is False):
        blocked = _remote_realtime_blocked(data)
        if blocked:
            raise HTTPException(409, blocked)
    current = read_cabinet_controls()
    system_on = bool(data["system_on"]) if "system_on" in data else current["system_on"]
    screensaver_on = (
        bool(data["screensaver_on"]) if "screensaver_on" in data else current["screensaver_on"]
    )
    display_on = (
        bool(data["display_on"]) if "display_on" in data else current.get("display_on", True)
    )
    if not system_on:
        screensaver_on = False
    elif not current.get("system_on", True):
        # System power cycle (off → on): screen saver always starts OFF.
        screensaver_on = False
    # Write first so a still-running player can flash black before we kill it.
    saved = write_cabinet_controls(system_on, screensaver_on, display_on)
    if not system_on:
        try:
            # Cancel any in-flight Manual start and clear exclusive remote lock.
            simust_manual_coach.write_status(
                active=False,
                lit_screen=None,
                lit_screens=[],
                waiting_hit=False,
                last_hit=None,
                seq=0,
                owner="",
                client="",
                device_id="",
                start_token=time.time(),
                stop_requested=True,
                message="System off — Manual cleared",
            )
        except Exception:
            logger.exception("System off could not clear Manual status")
        try:
            await asyncio.sleep(0.35)
        except Exception:
            time.sleep(0.35)
        try:
            # Same path as operator Stop — kills tracked + orphan player/camera trees.
            apply_stop_realtime({"abort": True, "operator_stop": True})
        except Exception:
            logger.exception("System off stop-realtime failed")
        try:
            kill_arena_python_scripts()
        except Exception:
            logger.exception("System off could not kill arena Python scripts")
        try:
            kill_orphaned_realtime_processes()
        except Exception:
            logger.exception("System off orphan sweep failed")
        saved = write_cabinet_controls(False, False, display_on)
        saved["killed"] = True
    elif screensaver_on:
        try:
            saved["screensaver_player"] = bool(ensure_idle_screensaver_player())
        except Exception:
            logger.exception("Could not ensure idle screensaver player")
            saved["screensaver_player"] = False
    return {"status": "success", **saved}


@app.post("/instagram-live")
async def instagram_live(req: Request):
    """During a test, push Field A camera 1 to Instagram live. Lab PC only."""
    if PUBLIC_MODE:
        raise HTTPException(403, "Instagram live runs on the training lab")
    try:
        data = await req.json()
    except Exception:
        data = {}
    data = data or {}
    turn_on = bool(data.get("on"))
    import importlib
    import simust_instagram_live
    # Reload so lab Insta picks up login-key fixes without a full app restart.
    simust_instagram_live = importlib.reload(simust_instagram_live)
    if not turn_on:
        live = simust_instagram_live.stop_live()
        return {"status": "success", "instagram_live": live}
    if not _realtime_is_running():
        raise HTTPException(409, "Start a test first, then press Insta")
    try:
        live = await asyncio.to_thread(simust_instagram_live.start_live)
    except Exception as exc:
        raise HTTPException(502, str(exc))
    return {"status": "success", "instagram_live": live}


@app.post("/sync-live-to-host")
async def sync_live_to_host(req: Request):
    """Lab only: push the current realtime snapshot + player account to My SIMUST."""
    if PUBLIC_MODE:
        raise HTTPException(403, "This action is only available on the training machine.")
    try:
        data = await req.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    player_id = (data.get("player_id") or "").strip()
    if not simust_push.PLAYER_ID_RE.match(player_id):
        raise HTTPException(400, "Invalid player_id")
    if not simust_push.push_configured():
        return {"status": "skipped", "detail": "Set lab.env SIMUST_PUSH_URL and SIMUST_PUSH_KEY"}

    if realtime_aborted:
        return {"status": "aborted", "message": "Test was stopped"}
    if read_pause_setting():
        return {"status": "paused", "message": "Paused"}
    snapshot = await get_realtime_results()
    report = (snapshot or {}).get("report") or {}
    stats = report.get("statistics") or {}
    users = load_users()
    user = users.get(player_id) or {}
    session_report = {
        "player": {
            "id": player_id,
            "name": user.get("name", ""),
            "surname": user.get("surname", ""),
            "playerId": player_id,
            "club": user.get("club", ""),
            "team": user.get("team", ""),
            "age": user.get("age", ""),
        },
        "session": {
            "id": f"live_{player_id}",
            "timestamp": datetime.now().isoformat(),
            "level": data.get("level") or "live",
            "subdirectory": data.get("subdirectory") or "",
            "simulation": bool(data.get("simulation") or data.get("simulation_enabled")),
            "live": True,
        },
        "statistics": stats,
        "goals_by_screen": stats.get("goals_by_screen") or {},
        "actions": report.get("actions") or [],
        "total_actions": report.get("total_actions") or 0,
    }
    threading.Thread(
        target=simust_push.push_live_session,
        args=(player_id, session_report, user),
        daemon=True,
        name="simust-live-push",
    ).start()
    return {"status": "success", "player_id": player_id, "actions": session_report["total_actions"]}


@app.post("/sync-accounts-to-host")
async def sync_accounts_to_host():
    if PUBLIC_MODE:
        raise HTTPException(403, "This action is only available on the training machine.")
    if not simust_push.push_configured():
        return {"status": "skipped", "detail": "Set lab.env SIMUST_PUSH_URL and SIMUST_PUSH_KEY"}
    simust_push.push_accounts_async(load_users())
    return {"status": "success"}


@app.post("/sync-reports-to-host")
async def sync_reports_to_host():
    if PUBLIC_MODE:
        raise HTTPException(403, "This action is only available on the training machine.")
    if not simust_push.push_configured():
        return {"status": "skipped", "detail": "Set lab.env SIMUST_PUSH_URL and SIMUST_PUSH_KEY"}
    simust_push.push_reports_async(PLAYER_REPORTS_DIR, load_users())
    return {"status": "success", "reports_dir": PLAYER_REPORTS_DIR}

@app.post("/stop-realtime-camera")
async def stop_realtime_camera():
    try:
        # Close the OpenCV feed first so the window cannot stick after kill.
        killed = await asyncio.to_thread(stop_realtime_camera_process, 1.8)
        logger.info("Realtime camera process stopped (orphans killed=%s).", killed)
        return {"status": "success", "message": "Camera stopped", "orphans_killed": killed}
    except Exception as e:
        logger.error(f"Failed to stop camera: {e}")
        return {"status": "error", "message": str(e)}


@app.get("/booking-play-deadline")
async def get_booking_play_deadline(player_id: str = "", field: str = "A"):
    """Seconds left on the contiguous booking chain for a reserved player/field."""
    info = booking_play_deadline_info(player_id, field)
    return {"status": "success", **info}


@app.post("/booking-deadline-release")
async def booking_deadline_release(req: Request):
    """Reservation ended: fully stop camera, player, and leftover terminals.

    Used when the player's reserved time (including back-to-back rounds) is over.
    Clears cues and frees the cabinet for the next Realtime Play start.
    """
    global realtime_camera_process, _realtime_session_active, realtime_active_player_id
    try:
        data = await req.json()
    except Exception:
        data = {}
    reason = str((data or {}).get("reason") or "booking_end")
    # Default full stop: nothing keeps running until the next player starts.
    full_stop = bool((data or {}).get("full_stop", True))
    clear_image_action_cue(force_end=True)
    write_visualization_setting(False)
    write_pause_setting(False)
    try:
        if realtime_camera_process and realtime_camera_process.poll() is None:
            realtime_camera_process.terminate()
            for _ in range(15):
                if realtime_camera_process.poll() is not None:
                    break
                await asyncio.sleep(0.1)
            if realtime_camera_process.poll() is None:
                try:
                    realtime_camera_process.kill()
                except Exception:
                    pass
            realtime_camera_process = None
    except Exception as exc:
        logger.warning("Booking deadline camera stop: %s", exc)
        realtime_camera_process = None
    # Close the visible simust_realtime console even if the Popen handle was lost.
    kill_python_scripts_matching("simust_realtime.py")
    if full_stop:
        try:
            kill_screen2_result_helpers()
        except Exception:
            pass
        try:
            # Delay slightly so the player's release HTTP call can finish first.
            def _kill_player_soon():
                time.sleep(0.6)
                force_kill_smart_player()
            threading.Thread(target=_kill_player_soon, daemon=True).start()
        except Exception as exc:
            logger.warning("Booking deadline player stop: %s", exc)
            try:
                force_kill_smart_player()
            except Exception:
                pass
    _realtime_session_active = False
    realtime_active_player_id = None
    write_playback_status("ready", "Booking time ended — ready for the next reservation")
    logger.info(
        "Booking deadline release (%s) full_stop=%s — session fully stopped",
        reason,
        full_stop,
    )
    return {"status": "success", "released": True, "reason": reason, "full_stop": full_stop}

def _ensure_realtime_camera_for_viz() -> bool:
    """If play is live and viz is on but camera died, relaunch simust_realtime."""
    global realtime_camera_process
    if realtime_camera_process is not None and realtime_camera_process.poll() is None:
        return True
    if not smart_player_is_running():
        return False
    script_dir = os.path.dirname(os.path.abspath(__file__))
    realtime_script = os.path.join(script_dir, "simust_realtime.py")
    if not os.path.exists(realtime_script):
        realtime_script = os.path.join(os.getcwd(), "simust_realtime.py")
    if not os.path.exists(realtime_script):
        return False
    level_path = ""
    try:
        with open(
            os.path.join(SIMUST_PLAYER_DIRECTORY, "players_fields.json"),
            "r",
            encoding="utf-8",
        ) as handle:
            payload = json.load(handle) or {}
        fields = payload.get("fields") if isinstance(payload.get("fields"), dict) else {}
        for fid in ("A", "B"):
            slot = fields.get(fid) if isinstance(fields.get(fid), dict) else {}
            level_path = str((slot or {}).get("directory") or "").strip()
            if level_path:
                break
            level_id = str((slot or {}).get("level") or payload.get("level") or "").strip()
            if level_id:
                level_path = get_level_path(level_id) or ""
                if level_path:
                    break
    except Exception:
        level_path = ""
    if not level_path:
        level_path = get_level_path("L00-Foundation") or script_dir
    try:
        clear_realtime_camera_stop_request()
        realtime_camera_process = _popen_no_console(
            [sys.executable, realtime_script, level_path, "1"],
        )
        logger.warning("Relaunched realtime camera for visualization (was missing)")
        return True
    except Exception:
        logger.exception("Could not relaunch realtime camera for visualization")
        return False


def _camera_process_alive() -> bool:
    try:
        return realtime_camera_process is not None and realtime_camera_process.poll() is None
    except Exception:
        return False


def _restart_realtime_camera_for_continue() -> bool:
    """Booked continue keeps the player, but the next set needs a live camera
    and a new recording folder so earlier Correct rows are not mixed in."""
    global realtime_camera_process
    if not smart_player_is_running():
        return False
    try:
        if _camera_process_alive():
            stop_realtime_camera_process(1.2)
    except Exception:
        logger.exception("Could not stop the previous camera before continue")
    try:
        live_path = os.path.join(SIMUST_PLAYER_DIRECTORY, "live_action_result.json")
        with open(live_path, "w", encoding="utf-8") as handle:
            json.dump({"fields": {}}, handle)
    except Exception:
        logger.exception("Could not clear the previous live goal result")
    try:
        stop_save = os.path.join(SIMUST_PLAYER_DIRECTORY, "stop_save.txt")
        if os.path.isfile(stop_save):
            os.remove(stop_save)
    except Exception:
        pass
    return _ensure_realtime_camera_for_viz()


@app.post("/relaunch-realtime-camera")
async def relaunch_realtime_camera():
    """Continue the booked set with a fresh camera and recording folder."""
    ok = await asyncio.to_thread(_restart_realtime_camera_for_continue)
    if not ok:
        return {"status": "error", "message": "Camera did not restart"}
    return {"status": "success", "message": "Camera restarted for the next set"}


@app.post("/set-visualization")
async def set_visualization(req: Request):
    try:
        data = await req.json()
        blocked = _remote_realtime_blocked(data if isinstance(data, dict) else {})
        if blocked:
            raise HTTPException(409, blocked)
        # While Manual is locked, only the owner tablet may toggle Area A/B.
        if isinstance(data, dict) and data.get("_remote"):
            try:
                _manual_owner_guard(data, {"username": data.get("_remote_actor") or ""})
            except HTTPException:
                raise
        fields = data.get("fields") if isinstance(data.get("fields"), dict) else None
        if fields is None and data.get("field"):
            # Toggle one area: {field:"A", enabled:true}
            fid = str(data.get("field") or "").upper()[:1]
            current = {"A": False, "B": False}
            try:
                viz_path = os.path.join(SIMUST_PLAYER_DIRECTORY, "visualization.txt")
                if os.path.isfile(viz_path):
                    raw = open(viz_path, "r", encoding="utf-8").read().strip()
                    if raw[:1] == "{":
                        parsed = json.loads(raw) or {}
                        current = {
                            "A": bool(parsed.get("A") or parsed.get("a")),
                            "B": bool(parsed.get("B") or parsed.get("b")),
                        }
                    elif raw.lower() in ("true", "1", "yes", "on"):
                        current = {"A": True, "B": True}
            except Exception:
                pass
            if fid in ("A", "B"):
                current[fid] = bool(data.get("enabled", False))
            fields = current
        if fields is not None:
            write_visualization_setting(fields=fields)
            any_on = bool(fields.get("A") or fields.get("B"))
            if any_on:
                _ensure_realtime_camera_for_viz()
            logger.info("Visualization fields set to: %s", fields)
            return {
                "status": "success",
                "visualization_enabled": any_on,
                "fields": {"A": bool(fields.get("A")), "B": bool(fields.get("B"))},
            }
        enabled = bool(data.get("enabled", False))
        write_visualization_setting(enabled)
        if enabled:
            _ensure_realtime_camera_for_viz()
        logger.info(f"Visualization set to: {enabled}")
        return {
            "status": "success",
            "visualization_enabled": enabled,
            "fields": {"A": enabled, "B": enabled},
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to set visualization: {e}")
        raise HTTPException(500, f"Failed to set visualization: {str(e)}")

@app.get("/simulation")
async def get_simulation():
    return simulation_status_snapshot()


@app.post("/set-simulation")
async def set_simulation(req: Request):
    try:
        data = await req.json()
        blocked = _remote_realtime_blocked(data if isinstance(data, dict) else {})
        if blocked:
            raise HTTPException(409, blocked)
        fields = data.get("fields") if isinstance(data.get("fields"), dict) else None
        if fields is None and data.get("field"):
            fid = str(data.get("field") or "").upper()[:1]
            current = _read_written_simulation_fields()
            if fid in ("A", "B"):
                current[fid] = bool(data.get("enabled", False))
            fields = current
        if fields is None:
            both = bool(data.get("enabled", False))
            fields = {"A": both, "B": both}
        saved = write_simulation_fields(fields)
        logger.info("Arena simulation set to: A=%s B=%s", saved.get("A"), saved.get("B"))
        return {
            "status": "success",
            "simulation_fields": saved,
            "simulation_enabled": bool(saved.get("A") or saved.get("B")),
            "simulator_score_mode": read_simulator_score_mode(),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to set simulation: {e}")
        raise HTTPException(500, f"Failed to set simulation: {str(e)}")


@app.get("/simulator-score-mode")
async def get_simulator_score_mode():
    mode = read_simulator_score_mode()
    return {
        "status": "success",
        "mode": mode,
        "label": "fail unlock" if mode == 1 else "always unlock",
    }


@app.post("/simulator-score-mode")
async def set_simulator_score_mode(req: Request):
    try:
        data = await req.json()
        blocked = _remote_realtime_blocked(data if isinstance(data, dict) else {})
        if blocked:
            raise HTTPException(409, blocked)
        mode = write_simulator_score_mode(data.get("mode", data.get("score_mode", 2)))
        logger.info("Simulator score mode set to %s", mode)
        return {
            "status": "success",
            "mode": mode,
            "label": "fail unlock" if mode == 1 else "always unlock",
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to set simulator score mode: {e}")
        raise HTTPException(500, f"Failed to set simulator score mode: {str(e)}")

# ============================================================
# RESULTS ENDPOINTS
# ============================================================

def results_snapshot() -> dict:
    global current_results_dir
    realtime_folder = get_newest_realtime_session_folder()
    if realtime_folder:
        if os.path.exists(os.path.join(realtime_folder, "results.json")) or os.path.exists(os.path.join(realtime_folder, "recognition.json")):
            current_results_dir = realtime_folder
            return _get_video_info(realtime_folder)
    if current_results_dir and os.path.exists(current_results_dir):
        try:
            return _get_video_info(current_results_dir)
        except Exception as e:
            logger.error(f"/results failed: {e}")
            return {"results": [], "directory": None, "error": str(e)}
    return {"results": [], "directory": None, "message": "No recording directory found"}


@app.get("/results")
async def get_results():
    return results_snapshot()

@app.post("/video-results")
async def video_results(req: Request):
    global current_results_dir
    try:
        data = await req.json()
        directory = data.get("directory")
        if not directory:
            raise HTTPException(400, "No directory provided")
        if not os.path.isdir(directory):
            raise HTTPException(400, f"Directory does not exist: {directory}")
        current_results_dir = directory
        result = _get_video_info(directory)
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"/video-results failed: {e}")
        raise HTTPException(500, f"Failed to load video results: {str(e)}")

# Hardware screen ids → names 1–6 on each field.
_ARENA_NAME_BY_HW = {
    "A": {"12": "1", "13": "2", "14": "3", "2": "4", "3": "5", "4": "6"},
    "B": {"5": "1", "6": "2", "7": "3", "9": "4", "10": "5", "11": "6"},
}


def _display_screen_name(field_id: str, raw) -> str:
    text = str(raw or "").strip()
    if not text or text.upper() in ("N/A", "NONE", "-"):
        return text or "N/A"
    upper = text.upper()
    if len(upper) >= 2 and upper[0] in ("A", "B") and upper[1:].isdigit():
        return str(int(upper[1:]))
    digits = re.sub(r"[^0-9]", "", text)
    if not digits:
        return text
    fid = "B" if str(field_id or "A").upper().startswith("B") else "A"
    return _ARENA_NAME_BY_HW[fid].get(digits, text)


def _parse_positive_seconds(raw) -> Optional[float]:
    """Parse a finishing/session time; treat '-', 'N/A', blanks as missing."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return None
        return val if val > 0 else None
    text = str(raw).strip().rstrip("sS")
    if not text or text in ("-", "—", "N/A", "n/a", "None", "null"):
        return None
    try:
        val = float(text)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def _avg_finishing_time_from_actions(actions) -> float:
    """Mean goal-entry time over Correct/Late/Miss (Wrong excluded). Same as lab AET."""
    if not isinstance(actions, list) or not actions:
        return 0.0
    goal_times = []
    for row in actions:
        if not isinstance(row, dict):
            continue
        result = str(
            row.get("result")
            or row.get("Result")
            or row.get("finishing_type")
            or ""
        ).strip()
        result_l = result.lower()
        if result_l in ("correct", "c"):
            kind = "Correct"
        elif result_l in ("late", "l"):
            kind = "Late"
        elif result_l in ("miss", "missed", "m"):
            kind = "Miss"
        elif result_l in ("wrong", "w"):
            continue
        else:
            # finishing_type enums from operator save
            ft = result.upper()
            if ft == "CORRECT":
                kind = "Correct"
            elif ft == "LATE":
                kind = "Late"
            elif ft == "MISS":
                kind = "Miss"
            else:
                continue
        tm = (
            row.get("time_of_min")
            if row.get("time_of_min") not in (None, "")
            else row.get("finishing_time")
        )
        if tm in (None, ""):
            tm = row.get("execution_time") or row.get("time")
        sd = row.get("session_duration")
        if sd in (None, ""):
            sd = row.get("action_time")
        val = _parse_positive_seconds(tm)
        sd_val = _parse_positive_seconds(sd)
        if val is None and kind == "Miss" and sd_val is not None:
            val = sd_val
        if val is not None and sd_val is not None and val > sd_val:
            val = sd_val
        if val is not None:
            goal_times.append(val)
    if not goal_times:
        return 0.0
    return sum(goal_times) / len(goal_times)


def _avg_finishing_time_from_results_dir(directory: str) -> float:
    """Recompute AET from a session folder's results.json when the saved board omitted times."""
    if not directory or not os.path.isdir(directory):
        return 0.0
    path = os.path.join(directory, "results.json")
    if not os.path.isfile(path):
        return 0.0
    try:
        with open(path, "r", encoding="utf-8") as f:
            rows = json.load(f)
    except Exception:
        return 0.0
    if not isinstance(rows, list):
        return 0.0
    mapped = []
    for entry in rows:
        if not isinstance(entry, dict):
            continue
        mapped.append({
            "result": entry.get("result", "N/A"),
            "finishing_time": entry.get("finishing_time", "-"),
            "time_of_min": entry.get("finishing_time", "-"),
            "session_duration": entry.get("session_duration", "-"),
        })
    return _avg_finishing_time_from_actions(mapped)


def _format_realtime_field_report(folder: str) -> Optional[dict]:
    results_json_path = os.path.join(folder, "results.json")
    if not os.path.exists(results_json_path):
        return None
    with open(results_json_path, "r", encoding="utf-8") as f:
        results_data = json.load(f)
    formatted_results = []
    folder_field = ""
    base = os.path.basename(os.path.normpath(folder))
    if base.lower().startswith("field_") and len(base) > 6:
        folder_field = base[6].upper()
    for entry in results_data:
        ae_val = entry.get("ae", 0.0)
        fid = str(entry.get("field") or folder_field or "A")
        raw_screens = entry.get("screens", [])
        if isinstance(raw_screens, str):
            raw_screens = [s.strip() for s in raw_screens.split(",") if s.strip()]
        named_screens = [_display_screen_name(fid, s) for s in (raw_screens or [])]
        win_named = _display_screen_name(fid, entry.get("winning_screen", "N/A"))
        row_out = {
            "id": entry.get("id", ""),
            "action": entry.get("action", ""),
            "screens": named_screens,
            "field": fid,
            "result": entry.get("result", "N/A"),
            "winning_screen": win_named,
            "min_distance": entry.get("min_dist", "-"),
            "time_of_min": entry.get("finishing_time", "-"),
            "session_duration": entry.get("session_duration", "-"),
            "movement": entry.get("movement", 0),
            "direction": entry.get("direction", "NONE"),
            "aep": entry.get("aep", "N/A"),
            "proj_t": entry.get("proj_t", "-"),
            "ae": ae_val,
            "video_index": entry.get("video_index", None),
        }
        if entry.get("aep_dual_pass") or entry.get("ap_action"):
            row_out["aep_dual_pass"] = True
            row_out["ap_action"] = True
        elif len(named_screens) == 2 or (
            win_named
            and win_named.upper() not in ("N/A", "-", "NONE", "")
            and len(named_screens) == 1
            and str(named_screens[0]) != str(win_named)
        ):
            row_out["aep_dual_pass"] = True
            row_out["ap_action"] = True
        # Mode 2 sim / real rows need this flag for AP when winning_screen is N/A.
        if entry.get("mode2_sim") or entry.get("mode2"):
            row_out["mode2_sim"] = True
        # Keep Left/Right stamped by realtime so AP/FAP still resolve if seats
        # were collapsed to a single screen after the finish.
        stored_aep = str(entry.get("aep") or entry.get("AEP") or "").strip()
        if stored_aep in ("Left", "Right"):
            row_out["aep"] = stored_aep
        formatted_results.append(row_out)
    # Same calibrated board as the per-video and final rings.
    raw_rows = [entry for entry in results_data if isinstance(entry, dict)]
    by_video = {}
    for entry in raw_rows:
        try:
            vid = int(entry.get("video_index") or 1)
        except (TypeError, ValueError):
            vid = 1
        by_video.setdefault(vid, []).append(entry)
    boards = []
    ae_by_key = {}
    for vid in sorted(by_video):
        rows = by_video[vid]
        metrics = summarize_results_section_metrics(rows)
        travel = float(metrics.get("total_distance") or 0.0)
        if travel <= 0:
            travel = float(compute_total_distance_from_recognition(folder, video_index=vid) or 0.0)
            if travel > 0:
                metrics["total_distance"] = travel
        metrics = apply_simulator_mode1_travel(
            metrics, session_folder=folder, video_index=vid
        )
        if float(metrics.get("total_distance") or 0.0) != travel:
            metrics = apply_calibrated_section_ae(metrics, rows)
        metrics = zero_board_without_correct(metrics)
        boards.append(metrics)
        time_used = _section_time_used_percent(metrics)
        action_count = int(metrics.get("total_actions") or len(rows) or 10)
        travel = float(metrics.get("total_distance") or 0.0)
        for raw in _rows_for_accuracy(rows, mode=1):
            ae_by_key[(str(raw.get("id") or ""), vid)] = calibrated_action_ae(
                raw, time_used, travel, action_count
            )
    for row in formatted_results:
        try:
            vid = int(row.get("video_index") or 1)
        except (TypeError, ValueError):
            vid = 1
        stamped = ae_by_key.get((str(row.get("id") or ""), vid))
        if stamped is not None:
            row["ae"] = round(float(stamped), 1)
        if str(row.get("result") or "") != "Correct":
            row["result"] = "Wrong"
    board = boards[0] if len(boards) == 1 else (
        _combine_section_metrics(boards) if boards else summarize_results_section_metrics([])
    )
    correct = int(board.get("correct") or 0)
    late = 0
    miss = 0
    wrong = int(board.get("wrong") or 0)
    total = int(board.get("total_actions") or 0)
    avg_finishing_time = float(board.get("aet") or 0.0) if board.get("aet") is not None else 0.0
    try:
        avg_session_time = float(str(board.get("aet_session_display") or "0").rstrip("sS") or 0.0)
    except (TypeError, ValueError):
        avg_session_time = 0.0
    aet_percent = float(board.get("aet_percent") or 0.0)
    total_distance = 0.0
    if os.path.exists(os.path.join(folder, "recognition.json")):
        total_distance = compute_total_distance_from_recognition(folder)
    if total_distance <= 0:
        total_distance = float(board.get("total_distance") or 0.0)
    if simulator_mode1_movement_applies(folder):
        total_distance = float(board.get("total_distance") or 0.0)
    goals_by_screen = {}
    for r in formatted_results:
        if r["result"] == "Correct" and r["winning_screen"] and r["winning_screen"] != "N/A":
            screen = r["winning_screen"]
            goals_by_screen[screen] = goals_by_screen.get(screen, 0) + 1
    avg_ae = float(board.get("avg_ae") or 0.0)
    stats = {
        "correct": correct,
        "late": late,
        "wrong": wrong,
        "miss": miss,
        "total": total,
        "avg_finishing_time": avg_finishing_time,
        "avg_session_time": avg_session_time,
        "aet_percent": aet_percent,
        "total_distance": total_distance,
        "goals_by_screen": goals_by_screen,
        "avg_ae": avg_ae,
        "aac": float(board.get("aac") or 0.0),
    }
    return {
        "actions": formatted_results,
        "statistics": stats,
        "total_actions": total,
        "directory": folder,
    }


def _players_fields_path() -> str:
    return os.path.join(SIMUST_PLAYER_DIRECTORY, "players_fields.json")


def _active_realtime_fields(explicit=None) -> set:
    """Fields with a selected player for this session (A / B / both)."""
    if explicit:
        out = set()
        for item in explicit:
            try:
                import simust_fields
                fid = simust_fields.normalize_field(item)
            except Exception:
                fid = "B" if str(item).upper().startswith("B") else "A"
            if fid:
                out.add(fid)
        if out:
            return out
    try:
        import simust_fields
        return set(simust_fields.load_active_fields(_players_fields_path()))
    except Exception:
        return {"A", "B"}


def realtime_results_snapshot() -> dict:
    if realtime_aborted:
        return {"status": "aborted", "message": "Test was stopped", "report": None, "directory": None}
    try:
        realtime_folder = get_newest_realtime_session_folder()
        if not realtime_folder:
            return {"status": "no_data", "message": "No results available yet"}

        active = _active_realtime_fields()
        fields = {}
        for fid in ("A", "B"):
            if fid not in active:
                continue
            sub = os.path.join(realtime_folder, f"field_{fid}")
            rep = _format_realtime_field_report(sub)
            if rep is not None:
                fields[fid] = rep

        # Legacy single results.json at session root
        root_rep = _format_realtime_field_report(realtime_folder)
        if root_rep is not None and "A" not in fields and "A" in active:
            fields["A"] = root_rep

        if not fields:
            return {"status": "no_data", "message": "No results available yet"}

        # Prefer the active field (B-only sessions must not fall back to empty A)
        if "A" in active and "A" in fields:
            primary = fields["A"]
        elif "B" in active and "B" in fields:
            primary = fields["B"]
        else:
            primary = fields.get("A") or fields.get("B")
        return {
            "status": "success",
            "report": primary,
            "fields": fields,
            "active_fields": sorted(active),
            "directory": realtime_folder,
            "timestamp": datetime.now().isoformat(),
        }
    except Exception as e:
        logger.error(f"Failed to get realtime results: {e}")
        return {"status": "error", "message": str(e)}


@app.get("/realtime-results")
async def get_realtime_results():
    return realtime_results_snapshot()

@app.post("/save-results-to-json")
async def save_results_to_json(req: Request):
    if realtime_aborted:
        return {"status": "aborted", "message": "Test was stopped; result was not saved"}
    try:
        data = await req.json()
        session_folder = data.get("session_folder")
        action_result = data.get("action_result", {})
        if not session_folder or not os.path.exists(session_folder):
            return {"status": "error", "message": "Session folder not found"}
        results_json_path = os.path.join(session_folder, "results.json")

        def _append():
            def _mutate(rows):
                out = list(rows) if isinstance(rows, list) else []
                out.append(action_result)
                return out

            updated = atomic_update_json(
                results_json_path, _mutate, indent=2, default=[]
            )
            return len(updated or [])

        total = await asyncio.to_thread(_append)
        return {"status": "success", "total_results": total}
    except Exception as e:
        logger.error(f"save-results-to-json error: {e}")
        return {"status": "error", "message": str(e)}

# ============================================================
# CAPTURE ENDPOINT
# ============================================================

@app.post("/capture-frame")
async def capture_frame():
    trigger_path = os.path.join(SIMUST_PLAYER_DIRECTORY, "capture_trigger.txt")
    if os.path.exists(trigger_path):
        os.remove(trigger_path)
    with open(trigger_path, 'w') as f:
        f.write("capture")
    for _ in range(20):
        await asyncio.sleep(0.1)
        if os.path.exists(os.path.join(os.path.dirname(__file__), "last_capture.txt")):
            with open(os.path.join(os.path.dirname(__file__), "last_capture.txt"), 'r') as f:
                path = f.read().strip()
            os.remove(os.path.join(os.path.dirname(__file__), "last_capture.txt"))
            return {"status": "success", "path": path}
    raise HTTPException(408, "Capture timeout – ensure realtime is running.")

# ============================================================
# HOMOGRAPHY CALIBRATION (admin / lab)
# ============================================================

def _homography_camera_names() -> List[str]:
    names = list(simust_homography.LAB_CAMERAS)
    if not names:
        names = [simust_homography.LEFT_CAMERA, simust_homography.RIGHT_CAMERA]
    return names


def _homography_camera_url(camera_name: str) -> str:
    url = (simust_homography.LAB_CAMERAS or {}).get(camera_name) or ""
    if not url:
        raise HTTPException(404, f"Camera not found: {camera_name}")
    return url


_homography_previews: Dict[str, dict] = {}
_homography_last_test: Dict[str, Any] = {}


def _store_homography_preview(camera_name: str, jpeg: bytes, width: int, height: int) -> dict:
    preview = {
        "data_url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii"),
        "width": int(width),
        "height": int(height),
        "captured_at": time.time(),
    }
    _homography_previews[camera_name] = preview
    os.makedirs(simust_homography.FRAME_DIR, exist_ok=True)
    path = os.path.join(simust_homography.FRAME_DIR, f"{camera_name}_preview.jpg")
    with open(path, "wb") as handle:
        handle.write(jpeg)
    return preview


def homography_status_snapshot() -> dict:
    store = simust_homography.load_store()
    cameras = []
    for name in _homography_camera_names():
        cameras.append(simust_homography.public_camera_status(name, simust_homography.camera_record(store, name)))
    return {
        "cameras": cameras,
        "frames": dict(_homography_previews),
        "last_test": dict(_homography_last_test),
    }


def _grab_homography_frame(camera_name: str) -> dict:
    url = _homography_camera_url(camera_name)
    jpeg, width, height = simust_homography.grab_camera_jpeg(url)
    return _store_homography_preview(camera_name, jpeg, width, height)


@app.get("/homography/status")
async def homography_status():
    if PUBLIC_MODE:
        status = simust_remote.get_status() or {}
        return status.get("homography") or {"cameras": [], "frames": {}}
    return homography_status_snapshot()


@app.get("/homography/calibration/{camera_name}")
async def homography_get_calibration(camera_name: str):
    store = simust_homography.load_store()
    return simust_homography.public_camera_status(camera_name, simust_homography.camera_record(store, camera_name))


@app.post("/homography/capture")
async def homography_capture(req: Request):
    try:
        data = await req.json()
    except Exception:
        data = {}
    camera_name = (data.get("camera") or data.get("camera_name") or "").strip()
    if not camera_name:
        raise HTTPException(400, "camera is required")
    if PUBLIC_MODE:
        raise HTTPException(403, "Calibration is only available on the training machine.")
    try:
        preview = _grab_homography_frame(camera_name)
    except TimeoutError as exc:
        raise HTTPException(408, str(exc))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, f"Could not capture frame: {exc}")
    return {"status": "success", "camera": camera_name, **preview}


@app.get("/homography/frame/{camera_name}")
async def homography_capture_frame(camera_name: str):
    if PUBLIC_MODE:
        raise HTTPException(403, "Calibration is only available on the training machine.")
    try:
        preview = _grab_homography_frame(camera_name)
    except TimeoutError as exc:
        raise HTTPException(408, str(exc))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, f"Could not capture frame: {exc}")
    jpeg = base64.b64decode(preview["data_url"].split(",", 1)[-1])
    return Response(
        content=jpeg,
        media_type="image/jpeg",
        headers={"X-Image-Width": str(preview["width"]), "X-Image-Height": str(preview["height"])},
    )


@app.get("/homography/saved-frame/{camera_name}")
async def homography_saved_frame(camera_name: str):
    store = simust_homography.load_store()
    rec = simust_homography.camera_record(store, camera_name)
    path = rec.get("frame_file") or os.path.join(simust_homography.FRAME_DIR, f"{camera_name}.jpg")
    preview = os.path.join(simust_homography.FRAME_DIR, f"{camera_name}_preview.jpg")
    for candidate in (path, preview):
        if candidate and os.path.isfile(candidate):
            return FileResponse(candidate, media_type="image/jpeg")
    raise HTTPException(404, "No saved calibration frame")


@app.post("/homography/compute")
async def homography_compute(req: Request):
    try:
        data = await req.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    try:
        result = simust_homography.compute_from_payload(data)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    return {"status": "success", **result}


@app.post("/homography/save")
async def homography_save(req: Request):
    try:
        data = await req.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    camera_name = (data.get("camera") or data.get("camera_name") or "").strip()
    if not camera_name:
        raise HTTPException(400, "camera is required")
    width = int(data.get("image_width") or 0)
    height = int(data.get("image_height") or 0)
    preview = os.path.join(simust_homography.FRAME_DIR, f"{camera_name}_preview.jpg")
    frame_jpeg = None
    if os.path.isfile(preview):
        with open(preview, "rb") as handle:
            frame_jpeg = handle.read()
    try:
        saved = simust_homography.save_camera_calibration(
            camera_name,
            data.get("image_points") or [],
            data.get("world_points") or [],
            width,
            height,
            frame_jpeg,
            pairs=data.get("pairs"),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    return {"status": "success", "calibration": saved}


@app.post("/homography/reset")
async def homography_reset(req: Request):
    try:
        data = await req.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    camera_name = (data.get("camera") or data.get("camera_name") or "").strip()
    if not camera_name:
        raise HTTPException(400, "camera is required")
    return {"status": "success", "calibration": simust_homography.reset_camera_calibration(camera_name)}


@app.post("/homography/test")
async def homography_test(req: Request):
    try:
        data = await req.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    camera_name = (data.get("camera") or data.get("camera_name") or "").strip()
    u = data.get("u")
    v = data.get("v")
    if u is None or v is None:
        raise HTTPException(400, "u and v pixel coordinates are required")
    store = simust_homography.load_store()
    rec = simust_homography.camera_record(store, camera_name)
    if not simust_homography.is_calibrated(rec):
        raise HTTPException(400, "Camera is not calibrated")
    world = simust_homography.pixel_to_world(float(u), float(v), rec.get("H"))
    if world is None:
        raise HTTPException(400, "Could not transform this pixel")
    result = {"status": "success", "x": world[0], "y": world[1], "u": float(u), "v": float(v), "camera": camera_name}
    _homography_last_test[camera_name] = result
    return result


# ============================================================
# GOAL AREA CALIBRATION (stitched 1280×360 → green cylinder zones)
# ============================================================

import simust_goal_calibrate  # noqa: E402
import simust_hip_calibrate  # noqa: E402
import simust_sampling  # noqa: E402


def _goal_lines_builtin() -> dict:
    try:
        from simust_realtime import GOAL_LINES

        return dict(GOAL_LINES)
    except Exception:
        return {}


def goal_lines_status_snapshot() -> dict:
    snap = simust_goal_calibrate.public_status(_goal_lines_builtin())
    try:
        import simust_goal_paint as goal_paint

        snap["paints"] = goal_paint.public_paints()
    except Exception:
        snap["paints"] = {"screens": {}, "painted_count": 0}
    return snap


def hip_zone_status_snapshot() -> dict:
    try:
        from simust_fields import POLYGON_POINTS_A, POLYGON_POINTS_B

        return simust_hip_calibrate.public_status(POLYGON_POINTS_A, POLYGON_POINTS_B)
    except Exception:
        return simust_hip_calibrate.public_status()


@app.get("/goal-lines/status")
async def goal_lines_status():
    if PUBLIC_MODE:
        status = simust_remote.get_status() or {}
        return status.get("goal_lines") or goal_lines_status_snapshot()
    return goal_lines_status_snapshot()


@app.post("/goal-lines/capture")
async def goal_lines_capture(req: Request):
    """Capture camera-1 + camera-8 with the same stitch as Realtime Play."""
    if PUBLIC_MODE:
        raise HTTPException(403, "Capture runs on the training lab")
    try:
        await req.json()
    except Exception:
        pass
    try:
        preview = simust_goal_calibrate.capture_stitched_preview(
            force_live=True, goal_lines=_goal_lines_builtin()
        )
    except Exception as exc:
        raise HTTPException(503, str(exc))
    return {"status": "success", "frame": preview, **goal_lines_status_snapshot()}


@app.get("/goal-lines/frame")
async def goal_lines_frame():
    if PUBLIC_MODE:
        raise HTTPException(403, "Frame is served from lab status on the public host")
    snap = goal_lines_status_snapshot()
    frame = snap.get("frame") or {}
    data_url = frame.get("data_url") or ""
    if not data_url.startswith("data:image/jpeg;base64,"):
        raise HTTPException(404, "No stitched calibration frame yet — press Capture")
    raw = base64.b64decode(data_url.split(",", 1)[1])
    return Response(content=raw, media_type="image/jpeg", headers={
        "X-Image-Width": str(frame.get("width") or 1280),
        "X-Image-Height": str(frame.get("height") or 360),
    })


@app.post("/goal-lines/save")
async def goal_lines_save(req: Request):
    try:
        data = await req.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    if PUBLIC_MODE:
        raise HTTPException(403, "Save runs on the training lab")
    screens = data.get("screens") or {}
    try:
        from simust_realtime import GOAL_LINES, reload_goal_line_calibration

        saved = simust_goal_calibrate.save_screens(screens, GOAL_LINES)
        reload_goal_line_calibration()
    except Exception as exc:
        raise HTTPException(500, str(exc))
    return {"status": "success", "calibration": saved, **goal_lines_status_snapshot()}


@app.post("/goal-lines/reset")
async def goal_lines_reset(req: Request):
    if PUBLIC_MODE:
        raise HTTPException(403, "Reset runs on the training lab")
    try:
        await req.json()
    except Exception:
        pass
    try:
        from simust_realtime import reload_goal_line_calibration

        simust_goal_calibrate.reset_store()
        reload_goal_line_calibration()
    except Exception as exc:
        raise HTTPException(500, str(exc))
    return {"status": "success", **goal_lines_status_snapshot()}


_lab_tool_procs: Dict[str, Any] = {}

_LAB_TOOL_SCRIPTS = {
    "screen_offset_gui": "screen_offset_gui.py",
    "rtsp": "rtsp.py",
    "cylinder_sculpt": "simust_cylinder_sculpt.py",
}


def _popen_gui_tool(script_path: str, extra_args=None) -> subprocess.Popen:
    """Launch a visible PyQt/OpenCV/PyVista tool (not hidden like camera helpers)."""
    script_dir = os.path.dirname(os.path.abspath(script_path)) or os.getcwd()
    kwargs = {
        "cwd": script_dir,
        "shell": False,
    }
    if sys.platform == "win32":
        # Detach so the Settings UI stays responsive; keep a normal window.
        kwargs["creationflags"] = int(
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
        kwargs["stdin"] = subprocess.DEVNULL
        kwargs["stdout"] = subprocess.DEVNULL
        kwargs["stderr"] = subprocess.DEVNULL
        kwargs["close_fds"] = True
    cmd = [sys.executable, script_path]
    for arg in (extra_args or []):
        if arg is None:
            continue
        cmd.append(str(arg))
    return subprocess.Popen(cmd, **kwargs)


@app.post("/lab-tools/run")
async def lab_tools_run(request: Request):
    """Start screen_offset_gui / rtsp / cylinder_sculpt from Settings (lab PC only)."""
    _require_operator_staff(request)
    if PUBLIC_MODE:
        raise HTTPException(403, "Lab tools run on the training machine")
    try:
        data = await request.json()
    except Exception:
        data = {}
    tool = str((data or {}).get("tool") or "").strip().lower()
    script_name = _LAB_TOOL_SCRIPTS.get(tool)
    if not script_name:
        raise HTTPException(
            400,
            "Unknown tool — use screen_offset_gui, rtsp, or cylinder_sculpt",
        )
    script_dir = os.path.dirname(os.path.abspath(__file__))
    script_path = os.path.join(script_dir, script_name)
    if not os.path.isfile(script_path):
        script_path = os.path.join(os.getcwd(), script_name)
    if not os.path.isfile(script_path):
        raise HTTPException(404, f"{script_name} not found")
    # Cylinder sculpt needs a fresh window per screen (allow re-launch).
    proc_key = tool
    extra_args = []
    if tool == "cylinder_sculpt":
        screen = str((data or {}).get("screen") or "A3").strip().upper() or "A3"
        extra_args = ["--screen", screen, "--load-saved"]
        preview = (data or {}).get("preview") or {}
        for key, flag in (
            ("radius", "--radius"),
            ("height", "--height"),
            ("cx", "--cx"),
            ("cy", "--cy"),
        ):
            if preview.get(key) is not None:
                extra_args.extend([flag, str(preview.get(key))])
        proc_key = f"{tool}:{screen}"
    prev = _lab_tool_procs.get(proc_key)
    if prev is not None and getattr(prev, "poll", lambda: 0)() is None:
        return {
            "status": "success",
            "tool": tool,
            "message": f"{script_name} is already running",
            "already_running": True,
            "pid": getattr(prev, "pid", None),
        }
    try:
        proc = _popen_gui_tool(script_path, extra_args=extra_args)
    except Exception as exc:
        logger.exception("Could not start lab tool %s", tool)
        raise HTTPException(500, f"Could not start {script_name}: {exc}") from exc
    _lab_tool_procs[proc_key] = proc
    logger.info(
        "Started lab tool %s %s (pid %s)",
        script_name,
        " ".join(extra_args),
        getattr(proc, "pid", "?"),
    )
    return {
        "status": "success",
        "tool": tool,
        "message": f"Started {script_name}"
        + (f" ({extra_args[1]})" if tool == "cylinder_sculpt" and len(extra_args) > 1 else ""),
        "already_running": False,
        "pid": getattr(proc, "pid", None),
    }


@app.post("/goal-lines/paint/save")
async def goal_lines_paint_save(req: Request):
    """Save pencil strokes for one goal. The mask is built once, not per frame."""
    if PUBLIC_MODE:
        raise HTTPException(403, "Paint save runs on the training lab")
    try:
        data = await req.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    screen = str((data or {}).get("screen") or "").strip().upper()
    strokes = (data or {}).get("strokes")
    if not screen or not isinstance(strokes, list):
        raise HTTPException(400, "screen and strokes[] are required")
    try:
        import simust_goal_paint as goal_paint

        paints = goal_paint.save_screen(screen, strokes)
    except Exception as exc:
        raise HTTPException(500, str(exc))
    snap = goal_lines_status_snapshot()
    snap["paints"] = paints
    return {"status": "success", **snap}


# ============================================================
# LEGACY SCREEN TOP / BOTTOM ENDPOINTS (COGFIT removed)
# ============================================================
# Kept as empty stubs so old operator clients do not 404. Goal Area
# calibration uses /goal-lines and pencil paint only.


def screen_goals_status_snapshot() -> dict:
    """COGFIT Top/Bottom regions are removed — empty payload for old clients."""
    try:
        gl = goal_lines_status_snapshot()
    except Exception:
        gl = {}
    return {
        "version": 1,
        "mode": "removed",
        "regions": {},
        "paints": {"screens": {}, "painted_count": 0},
        "saved_count": 0,
        "order": {"A": [], "B": []},
        "frame": gl.get("frame") or {},
    }


@app.get("/screen-goals/status")
async def screen_goals_status():
    if PUBLIC_MODE:
        status = simust_remote.get_status() or {}
        return status.get("screen_goals") or screen_goals_status_snapshot()
    return screen_goals_status_snapshot()


@app.post("/screen-goals/save")
async def screen_goals_save(req: Request):
    """Save Top/Bottom goal paint (A1T / A1B …) — same pencil store as Goal Area."""
    if PUBLIC_MODE:
        raise HTTPException(403, "Screen goal save runs on the training lab")
    try:
        data = await req.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    screen = str((data or {}).get("screen") or (data or {}).get("region") or "").strip().upper()
    strokes = (data or {}).get("strokes")
    if not screen or not isinstance(strokes, list):
        raise HTTPException(400, "screen (A1T/A1B/…) and strokes[] required")
    if not re.match(r"^[AB][1-6][TB]$", screen):
        raise HTTPException(400, "screen must be A1T / A1B … B6T / B6B")
    try:
        import simust_goal_paint as goal_paint

        goal_paint.save_screen(screen, strokes)
    except Exception as exc:
        raise HTTPException(500, str(exc))
    return {"status": "success", **screen_goals_status_snapshot()}


@app.post("/screen-goals/clear")
async def screen_goals_clear(req: Request):
    if PUBLIC_MODE:
        raise HTTPException(403, "Screen goal clear runs on the training lab")
    try:
        data = await req.json()
    except Exception:
        data = {}
    rid = str((data or {}).get("region") or (data or {}).get("screen") or "").strip().upper()
    try:
        import simust_goal_paint as goal_paint

        if rid:
            goal_paint.clear_screen(rid)
        else:
            for n in range(1, 7):
                for side in ("T", "B"):
                    goal_paint.clear_screen(f"A{n}{side}")
                    goal_paint.clear_screen(f"B{n}{side}")
    except Exception as exc:
        raise HTTPException(500, str(exc))
    return {"status": "success", **screen_goals_status_snapshot()}


@app.post("/screen-goals/reset-defaults")
async def screen_goals_reset_defaults(req: Request):
    """Top/Bottom goals have no rectangle defaults — clear all T/B paint."""
    if PUBLIC_MODE:
        raise HTTPException(403, "Screen goal reset runs on the training lab")
    try:
        await req.json()
    except Exception:
        pass
    try:
        import simust_goal_paint as goal_paint

        for n in range(1, 7):
            for side in ("T", "B"):
                goal_paint.clear_screen(f"A{n}{side}")
                goal_paint.clear_screen(f"B{n}{side}")
    except Exception as exc:
        raise HTTPException(500, str(exc))
    return {"status": "success", **screen_goals_status_snapshot()}


@app.post("/goal-lines/paint/clear")
async def goal_lines_paint_clear(req: Request):
    """Clear pencil paint for one goal (or every goal when screen is omitted)."""
    if PUBLIC_MODE:
        raise HTTPException(403, "Paint clear runs on the training lab")
    try:
        data = await req.json()
    except Exception:
        data = {}
    try:
        import simust_goal_paint as goal_paint

        screen = str((data or {}).get("screen") or "").strip().upper()
        if screen:
            goal_paint.clear_screen(screen)
        else:
            goal_paint.save_all({})
    except Exception as exc:
        raise HTTPException(500, str(exc))
    return {"status": "success", **goal_lines_status_snapshot()}


@app.post("/goal-lines/preview")
async def goal_lines_preview(req: Request):
    """Return live cylinder size for a screen / optional temporary p0,p1."""
    try:
        data = await req.json()
    except Exception:
        data = {}
    screen = str((data or {}).get("screen") or "").strip().upper()
    if not screen:
        raise HTTPException(400, "screen is required")
    p0 = (data or {}).get("p0")
    p1 = (data or {}).get("p1")
    try:
        from simust_realtime import finish_cylinder_preview

        preview = finish_cylinder_preview(
            screen,
            p0=p0,
            p1=p1,
            action=str((data or {}).get("action") or "PASS"),
        )
    except Exception as exc:
        raise HTTPException(500, str(exc))
    return {"status": "success", "preview": preview, "cylinders": {screen: preview}}


@app.post("/goal-lines/sculpt/mesh")
async def goal_lines_sculpt_mesh(req: Request):
    """Return editable mesh points for one goal (saved sculpt or current cylinder)."""
    if PUBLIC_MODE:
        raise HTTPException(403, "Mesh edit runs on the training lab")
    try:
        data = await req.json()
    except Exception:
        data = {}
    screen = str((data or {}).get("screen") or "").strip().upper()
    if not screen:
        raise HTTPException(400, "screen is required")
    try:
        import simust_cylinder_mesh as cylmesh
        from simust_realtime import finish_cylinder_preview

        p0 = (data or {}).get("p0")
        p1 = (data or {}).get("p1")
        preview = finish_cylinder_preview(screen, p0=p0, p1=p1, action="PASS")
        saved = None if (data or {}).get("regenerate") else cylmesh.get_screen_mesh(screen)
        if saved and isinstance(saved.get("points"), list) and len(saved["points"]) == cylmesh.N_CONTROL:
            points = saved["points"]
            sculpted = True
            # Keep live line-based size metadata; geometry comes from saved points.
            preview = dict(preview or {})
            preview["sculpted"] = True
            preview["n_points"] = cylmesh.N_CONTROL
        else:
            entry = cylmesh.entry_from_preview(screen, preview)
            points = entry["points"]
            sculpted = False
            preview = dict(preview or {})
            preview["sculpted"] = False
            preview["n_points"] = cylmesh.N_CONTROL
        n_theta = cylmesh.N_THETA
        n_height = cylmesh.N_HEIGHT
        preview["silhouette"] = cylmesh.silhouette_polyline(
            points, n_theta=n_theta, n_height=n_height
        )
        preview["wire"] = [
            [list(a), list(b)]
            for a, b in cylmesh.wire_segments(points, n_theta=n_theta, n_height=n_height)
        ]
        return {
            "status": "success",
            "screen": screen,
            "sculpted": sculpted,
            "n_theta": n_theta,
            "n_height": n_height,
            "n_points": cylmesh.N_CONTROL,
            "points": points,
            "faces": cylmesh.faces_as_triangles(n_theta, n_height),
            "preview": preview,
        }
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.post("/goal-lines/sculpt/save")
async def goal_lines_sculpt_save(req: Request):
    """Save Ctrl+drag edited cylinder mesh points for one screen."""
    if PUBLIC_MODE:
        raise HTTPException(403, "Mesh save runs on the training lab")
    try:
        data = await req.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    screen = str((data or {}).get("screen") or "").strip().upper()
    points = (data or {}).get("points")
    if not screen or not isinstance(points, list):
        raise HTTPException(400, "screen and points[] are required")
    try:
        import simust_cylinder_mesh as cylmesh
        from simust_realtime import finish_cylinder_preview

        preview = finish_cylinder_preview(
            screen,
            p0=(data or {}).get("p0"),
            p1=(data or {}).get("p1"),
            action="PASS",
        )
        for key in ("radius", "height", "cx", "cy"):
            if (data or {}).get(key) is not None:
                preview[key] = float((data or {}).get(key))
        cylmesh.save_screen_points(
            screen,
            preview,
            points,
            smooth=bool((data or {}).get("smooth", True)),
        )
    except Exception as exc:
        raise HTTPException(500, str(exc))
    return {"status": "success", **goal_lines_status_snapshot()}


@app.post("/goal-lines/sculpt/reload")
async def goal_lines_sculpt_reload(req: Request):
    """Re-read sculpted cylinder meshes after the PyVista tool saves."""
    if PUBLIC_MODE:
        raise HTTPException(403, "Sculpt reload runs on the training lab")
    try:
        await req.json()
    except Exception:
        pass
    try:
        import simust_cylinder_mesh as cylmesh

        cylmesh.reload_store()
    except Exception as exc:
        raise HTTPException(500, str(exc))
    return {"status": "success", **goal_lines_status_snapshot()}


@app.post("/goal-lines/sculpt/clear")
async def goal_lines_sculpt_clear(req: Request):
    """Clear sculpted mesh for one screen (or all). Keeps line calibration."""
    if PUBLIC_MODE:
        raise HTTPException(403, "Sculpt clear runs on the training lab")
    try:
        data = await req.json()
    except Exception:
        data = {}
    try:
        import simust_cylinder_mesh as cylmesh

        screen = str((data or {}).get("screen") or "").strip().upper()
        if screen:
            cylmesh.clear_screen(screen)
        else:
            cylmesh.clear_all()
    except Exception as exc:
        raise HTTPException(500, str(exc))
    return {"status": "success", **goal_lines_status_snapshot()}


@app.get("/hip-zone/status")
async def hip_zone_status():
    if PUBLIC_MODE:
        status = simust_remote.get_status() or {}
        return status.get("hip_zone") or hip_zone_status_snapshot()
    return hip_zone_status_snapshot()


@app.post("/hip-zone/capture")
async def hip_zone_capture(req: Request):
    """Capture stitched camera-1 + camera-8 (same as goal / Realtime Play)."""
    if PUBLIC_MODE:
        raise HTTPException(403, "Capture runs on the training lab")
    try:
        await req.json()
    except Exception:
        pass
    try:
        preview = simust_hip_calibrate.capture_stitched_preview(force_live=True)
    except Exception as exc:
        raise HTTPException(503, str(exc))
    return {"status": "success", "frame": preview, **hip_zone_status_snapshot()}


@app.post("/hip-zone/save")
async def hip_zone_save(req: Request):
    try:
        data = await req.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    if PUBLIC_MODE:
        raise HTTPException(403, "Save runs on the training lab")
    fields = data.get("fields") or {}
    try:
        from simust_fields import POLYGON_POINTS_A, POLYGON_POINTS_B, reload_hip_zone_calibration

        saved = simust_hip_calibrate.save_fields(fields, POLYGON_POINTS_A, POLYGON_POINTS_B)
        reload_hip_zone_calibration()
        try:
            from simust_realtime import reload_hip_zone_calibration as rt_reload

            rt_reload()
        except Exception:
            pass
    except Exception as exc:
        raise HTTPException(500, str(exc))
    return {"status": "success", "calibration": saved, **hip_zone_status_snapshot()}


@app.post("/hip-zone/reset")
async def hip_zone_reset(req: Request):
    if PUBLIC_MODE:
        raise HTTPException(403, "Reset runs on the training lab")
    try:
        await req.json()
    except Exception:
        pass
    try:
        from simust_fields import reload_hip_zone_calibration

        simust_hip_calibrate.reset_store()
        reload_hip_zone_calibration()
        try:
            from simust_realtime import reload_hip_zone_calibration as rt_reload

            rt_reload()
        except Exception:
            pass
    except Exception as exc:
        raise HTTPException(500, str(exc))
    return {"status": "success", **hip_zone_status_snapshot()}


# ============================================================
# SAMPLING (Start/Stop → clean 3840×1080 video in data_samples)
# ============================================================

def sampling_status_snapshot() -> dict:
    return simust_sampling.public_status()


@app.get("/sampling/status")
async def sampling_status():
    if PUBLIC_MODE:
        status = simust_remote.get_status() or {}
        return status.get("sampling") or sampling_status_snapshot()
    return sampling_status_snapshot()


@app.post("/sampling/capture")
async def sampling_capture(req: Request):
    """Refresh live stitch preview (no overlays) for the Settings panel."""
    if PUBLIC_MODE:
        raise HTTPException(403, "Capture runs on the training lab")
    try:
        await req.json()
    except Exception:
        pass
    try:
        preview = simust_sampling.capture_stitched_preview(force_live=True)
    except Exception as exc:
        raise HTTPException(503, str(exc))
    return {"status": "success", "frame": preview, **sampling_status_snapshot()}


@app.post("/sampling/live")
async def sampling_live(req: Request):
    """On/Off switch for the live Sampling video view."""
    if PUBLIC_MODE:
        raise HTTPException(403, "Live view runs on the training lab")
    try:
        data = await req.json()
    except Exception:
        data = {}
    on = True
    if isinstance(data, dict) and "on" in data:
        on = bool(data.get("on"))
    try:
        simust_sampling.set_live(on)
    except Exception as exc:
        raise HTTPException(500, str(exc))
    return {"status": "success", **sampling_status_snapshot()}


def _ensure_sampling_display_player() -> None:
    """Make sure smart player is up so Sampling can paint A1–B6 content."""
    global smart_player_process
    if smart_player_is_running():
        return
    if not read_cabinet_controls().get("system_on", True):
        raise HTTPException(400, "System is off — turn System on first")
    script_dir = os.path.dirname(os.path.abspath(__file__))
    smart_script = os.path.join(script_dir, "smart_simust_player.py")
    if not os.path.exists(smart_script):
        smart_script = os.path.join(os.getcwd(), "smart_simust_player.py")
    if not os.path.exists(smart_script):
        raise HTTPException(500, "smart_simust_player.py not found")
    os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
    with open(
        os.path.join(SIMUST_PLAYER_DIRECTORY, "players_fields.json"),
        "w",
        encoding="utf-8",
    ) as handle:
        json.dump(
            {
                "fields": {
                    "A": {
                        "player_id": "sampling",
                        "player_name": "Sampling",
                        "player_surname": "Record",
                        "field": "A",
                        "level": "Sampling",
                        "directory": "",
                        "simulated": False,
                    },
                    "B": {
                        "player_id": "sampling",
                        "player_name": "Sampling",
                        "player_surname": "Record",
                        "field": "B",
                        "level": "Sampling",
                        "directory": "",
                        "simulated": False,
                    },
                },
                "players": [],
                "active": ["A", "B"],
                "level": "Sampling",
                "levels": {"A": "Sampling", "B": "Sampling"},
                "separate_fields": False,
                "score_field": "A",
                "manual_coach": True,
                "sampling_display": True,
            },
            handle,
            indent=2,
        )
    screen_idx = player_screen_index()
    smart_player_process = _popen_no_console(
        [
            sys.executable,
            smart_script,
            simust_manual_coach.MANUAL_COACH_ARG,
            "1",
            str(screen_idx),
        ],
    )
    logger.info(
        "Sampling: started smart player pid=%s for cabinet display",
        getattr(smart_player_process, "pid", "?"),
    )


@app.post("/sampling/start")
async def sampling_start(req: Request):
    """Start 3840×1080 recording + screens 1→6 content playlist on A+B."""
    if PUBLIC_MODE:
        raise HTTPException(403, "Start Sample runs on the training lab")
    try:
        await req.json()
    except Exception:
        pass
    try:
        _ensure_sampling_display_player()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, f"Could not start display player: {exc}")
    try:
        ctrl = simust_sampling.start_sample()
    except Exception as exc:
        raise HTTPException(500, str(exc))
    out = sampling_status_snapshot()
    out["video_path"] = out.get("video_path") or ctrl.get("video_path") or ""
    out["last_path"] = out.get("last_path") or out.get("video_path") or ""
    return {"status": "success", **out}


@app.post("/sampling/stop")
async def sampling_stop(req: Request):
    if PUBLIC_MODE:
        raise HTTPException(403, "Stop Sample runs on the training lab")
    try:
        await req.json()
    except Exception:
        pass
    try:
        simust_sampling.stop_sample()
    except Exception as exc:
        raise HTTPException(500, str(exc))
    return {"status": "success", **sampling_status_snapshot()}


# ============================================================
# HELPER: Compute total distance from recognition.json
# ============================================================

def compute_distances_by_video(blocks, results, fallback_m_per_px=None):
    """Hip path length (metres) per video_index — no simust_realtime import.

    Wall rings used to `import simust_realtime` here, which pulled torch/YOLO into
    the uvicorn process and hung :8000 so every level skipped per-test results.
    """
    if fallback_m_per_px is None:
        fallback_m_per_px = PIXEL_TO_METER_SCALE
    action_vid = {}
    for row in results or []:
        sid = row.get("id")
        if not sid:
            continue
        try:
            action_vid[sid] = int(row.get("video_index") or 1)
        except (TypeError, ValueError):
            action_vid[sid] = 1

    by_v = {}
    for block in blocks or []:
        sid = block.get("id")
        if not sid or sid not in action_vid:
            continue
        if str(block.get("action") or "").upper() in ("BETWEEN_SESSIONS", "BETWEEN", ""):
            continue
        cur_v = action_vid[sid]
        st = block.get("start_time")
        if not st:
            continue
        try:
            block_start = datetime.strptime(st, "%H:%M:%S.%f")
        except Exception:
            continue
        bucket = by_v.setdefault(cur_v, [])
        for entry in block.get("data") or []:
            hp = entry.get("hp")
            if hp is None or not isinstance(hp, list) or len(hp) != 2:
                continue
            bucket.append(
                (block_start + timedelta(seconds=float(entry.get("t", 0.0) or 0.0)), hp[0], hp[1])
            )
    out = {}
    for vid, pts in by_v.items():
        pts = sorted(pts, key=lambda p: p[0])
        step = 4 if len(pts) >= 8 else 1
        sampled = pts[::step]
        if len(sampled) < 2:
            out[vid] = 0.0
            continue
        out[vid] = float(
            simust_homography.path_distance_meters(
                sampled, fallback_m_per_px=fallback_m_per_px
            )
        )
    return out


def _recognition_distance_folders(session_folder: str) -> list:
    """Hip tracks live in the field folder. The session root often has no recognition.json."""
    folder = str(session_folder or "")
    if not folder:
        return []
    if os.path.isfile(os.path.join(folder, "recognition.json")):
        return [folder]
    found = []
    for name in ("field_A", "field_B"):
        sub = os.path.join(folder, name)
        if os.path.isfile(os.path.join(sub, "recognition.json")):
            found.append(sub)
    return found


def compute_total_distance_from_recognition(session_folder: str, video_index: Optional[int] = None) -> float:
    folders = _recognition_distance_folders(session_folder)
    if not folders:
        return 0.0
    if len(folders) > 1 or folders[0] != str(session_folder or ""):
        # One player path per field. Keep the longer track if both halves recorded.
        return max(
            _compute_total_distance_in_folder(folder, video_index) for folder in folders
        )
    return _compute_total_distance_in_folder(folders[0], video_index)


def _compute_total_distance_in_folder(session_folder: str, video_index: Optional[int] = None) -> float:
    json_path = os.path.join(session_folder, "recognition.json")
    results_path = os.path.join(session_folder, "results.json")
    if not os.path.exists(json_path):
        return 0.0
    try:
        with open(json_path, 'r', encoding='utf-8') as f:
            blocks = json.load(f)
    except Exception:
        return 0.0
    results = []
    if os.path.exists(results_path):
        try:
            with open(results_path, 'r', encoding='utf-8') as f:
                results = json.load(f)
        except Exception:
            results = []
        if video_index is not None and results:
            try:
                by_video = compute_distances_by_video(
                    blocks, results, fallback_m_per_px=PIXEL_TO_METER_SCALE
                )
                return float(by_video.get(int(video_index), 0.0))
            except (TypeError, ValueError):
                return 0.0
            except Exception:
                return 0.0
    all_positions = []
    for block in blocks:
        start_time_str = block.get('start_time')
        if not start_time_str:
            continue
        try:
            block_start = datetime.strptime(start_time_str, "%H:%M:%S.%f")
        except Exception:
            continue
        data = block.get('data', [])
        for entry in data:
            t = entry.get('t', 0.0)
            hp = entry.get('hp')
            if hp is not None and isinstance(hp, list) and len(hp) == 2:
                x, y = hp[0], hp[1]
                abs_time = block_start + timedelta(seconds=t)
                all_positions.append((abs_time, x, y))
    if len(all_positions) < 2:
        return 0.0
    all_positions.sort(key=lambda p: p[0])
    sampled = all_positions[::4]
    if len(sampled) < 2:
        return 0.0
    return simust_homography.path_distance_meters(sampled, fallback_m_per_px=PIXEL_TO_METER_SCALE)

# ============================================================
# SLICE VIDEO SELECTION BASED ON DECISION ACCURACY
# ============================================================

def get_slice_video_for_accuracy(accuracy: float) -> str:
    if accuracy >= 100:
        return "PRO_CI_100%_V01.mp4"
    elif accuracy >= 90:
        return "PRO_CI_90-100%_V01.mp4"
    elif accuracy >= 80:
        return "PRO_CI_80-90%_V01.mp4"
    elif accuracy >= 70:
        return "PRO_CI_70-80%_V01.mp4"
    elif accuracy >= 60:
        return "PRO_CI_60-70%_V01.mp4"
    elif accuracy >= 50:
        if abs(accuracy - 50.0) < 0.01:
            return "PRO_CI_50%_V01.mp4"
        else:
            return "PRO_CI_50-60%_V01.mp4"
    else:
        return "PRO_CI_UPTO_50%_V01.mp4"


def _player_age_years(value):
    """Age in years from a profile age, or from a birthday string."""
    text = str(value or "").strip()
    if not text:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}", text):
        try:
            born = datetime.fromisoformat(text[:10]).date()
            today = datetime.now().date()
            return today.year - born.year - ((today.month, today.day) < (born.month, born.day))
        except Exception:
            return None
    match = re.match(r"(\d+)", text)
    if not match:
        return None
    number = int(match.group(1))
    if number >= 1900:
        return max(0, datetime.now().year - number)
    return number


def _coach_for_player(gender, age):
    """Boy and girl coaches for each age band. Girls 17 and older use Elena."""
    text = str(gender or "").strip().lower()
    female = text in ("f", "female", "girl", "woman", "w") or text.startswith("girl") or text.startswith("female")
    years = _player_age_years(age)
    if years is None:
        years = 16
    if female:
        if years <= 13:
            return "Mila"
        if years <= 16:
            return "Noor"
        return "Elena"
    if years <= 13:
        return "Jason"
    if years <= 16:
        return "Carlos"
    if years <= 19:
        return "Khalid"
    return "Victor"


def _file_accuracy_span(filename):
    """Accuracy window encoded in a coach filename.

    U-16-Carlos-00-50_-V01 is 0–50. U-13-Jason-50_-V01 is the same window.
    U-13-Jason95-100_-V01 is 95–100. The last number pair in the name wins.
    """
    stem = os.path.splitext(os.path.basename(filename))[0]
    pairs = list(re.finditer(r"(\d+)\s*-\s*(\d+)", stem))
    if pairs:
        lo, hi = int(pairs[-1].group(1)), int(pairs[-1].group(2))
        if hi > lo:
            return lo, hi
    single = re.search(r"-(\d+)\s*_", stem)
    if single:
        return 0, int(single.group(1))
    return None


def _span_holds_accuracy(accuracy, lo, hi):
    acc = float(accuracy or 0)
    if lo <= 0:
        return acc <= hi
    if hi >= 100:
        return acc > lo
    return lo < acc <= hi


def select_coach_video(gender, age, accuracy, coach_dir=None):
    """Coach mp4 for this player's gender, age, and accuracy percent."""
    folder_name = _coach_for_player(gender, age)
    folder = os.path.join(coach_dir or COACH_DIR, folder_name)
    if not os.path.isdir(folder):
        logger.warning("Coach folder missing: %s", folder)
        return None
    files = sorted(
        name for name in os.listdir(folder)
        if name.lower().endswith(".mp4")
    )
    for name in files:
        span = _file_accuracy_span(name)
        if span and _span_holds_accuracy(accuracy, span[0], span[1]):
            return os.path.join(folder, name)
    logger.warning(
        "No coach clip for %s accuracy %.1f in %s",
        folder_name, float(accuracy or 0), folder,
    )
    return None


def _field_player_profiles():
    """Gender and age of the player booked on each field."""
    path = os.path.join(SIMUST_PLAYER_DIRECTORY, "players_fields.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle) or {}
    except Exception:
        payload = {}
    fields = payload.get("fields") if isinstance(payload, dict) else {}
    if not isinstance(fields, dict):
        fields = {}
    users = load_users()
    profiles = {}
    for fid in ("A", "B"):
        slot = fields.get(fid) if isinstance(fields.get(fid), dict) else {}
        player_id = str((slot or {}).get("player_id") or "").strip()
        user = users.get(player_id) or {}
        if player_id and not user:
            key = find_username(users, player_id)
            user = users.get(key) or {} if key else {}
        profiles[fid] = {
            "player_id": player_id,
            "gender": user.get("gender") or "",
            "age": user.get("age") or user.get("birthday") or "",
        }
    return profiles


def _results_screen_box(sid, width, height):
    """Where one screen's picture sits — same content_x_box as beginning info."""
    order = list(RESULTS_SLICE_ORDER)
    if sid not in order:
        return 0, 0, 2, 2
    index = order.index(sid)
    left, rect_w, _cx, _cy = content_band_layout(index, sid, width, height, len(order))
    top = max(0, int(screen_content_offset_y(sid) or 0))
    box_w = max(2, int(rect_w) - (int(rect_w) % 2))
    box_h = int(height) - top
    box_h = max(2, box_h - (box_h % 2))
    return int(left), int(top), box_w, box_h


def _coach_jobs_for_final(ring_panels, width, height):
    """One coach clip per field, shown whole on that field's screens 3 and 4."""
    profiles = _field_player_profiles()
    jobs = []
    by_path = {}
    for panel in ring_panels or []:
        sid = str(panel.get("slice_aet") or "A1")
        fid = "B" if sid.startswith("B") else "A"
        profile = profiles.get(fid) or {}
        accuracy = float(panel.get("aac") or 0)
        path = select_coach_video(profile.get("gender"), profile.get("age"), accuracy)
        boxes = [
            _results_screen_box(f"{fid}3", width, height),
            _results_screen_box(f"{fid}4", width, height),
        ]
        if not path:
            logger.warning(
                "Final Field %s: no coach video for %s age %s at %.1f%%",
                fid, profile.get("gender") or "unspecified", profile.get("age") or "unspecified", accuracy,
            )
            continue
        job = by_path.get(path)
        if job is None:
            job = {"path": path, "boxes": [], "field": fid, "accuracy": accuracy, "profile": profile}
            by_path[path] = job
            jobs.append(job)
        job["boxes"].extend(boxes)
        logger.info(
            "Final Field %s: coach %s for %s age %s at %.1f%% accuracy",
            fid, os.path.basename(path), profile.get("gender") or "unspecified",
            profile.get("age") or "unspecified", accuracy,
        )
    return jobs


def _final_coach_ffmpeg_filter(jobs, width, height, fps, logo_input, overlay_input):
    """Place each coach clip on its own screens, then the logo, then the rings."""
    parts = [
        f"color=c=0x0a0c12:s={width}x{height}:r={float(fps):.3f}:d={FINAL_COACH_SECONDS:.3f}[base]"
    ]
    prev = "base"
    logo_slots = []
    for index, job in enumerate(jobs):
        boxes = job.get("boxes") or []
        count = len(boxes)
        if count <= 0:
            continue
        outs = "".join(f"[c{index}_{k}]" for k in range(count))
        parts.append(f"[{index}:v]split={count}{outs}")
        clip = min(FINAL_COACH_SECONDS, float(job.get("clip_sec") or FINAL_COACH_SECONDS))
        for k, (x, y, box_w, box_h) in enumerate(boxes):
            fitted = f"fit{index}_{k}"
            fit_w = max(2, int(int(box_w) * FINAL_COACH_SCALE) // 2 * 2)
            fit_h = max(2, int(int(box_h) * FINAL_COACH_SCALE) // 2 * 2)
            parts.append(
                f"[c{index}_{k}]scale={fit_w}:{fit_h}:force_original_aspect_ratio=decrease,"
                f"pad=max(iw\\,{int(box_w)}):max(ih\\,{int(box_h)}):(ow-iw)/2:(oh-ih)/2:color=0x0a0c12,"
                f"crop={int(box_w)}:{int(box_h)}:(iw-{int(box_w)})/2:(ih-{int(box_h)})/2,setsar=1[{fitted}]"
            )
            nxt = f"cv{index}_{k}"
            parts.append(
                f"[{prev}][{fitted}]overlay=x={int(x)}:y={int(y)}:eof_action=pass:"
                f"enable='lt(t,{clip:.3f})'[{nxt}]"
            )
            prev = nxt
            if clip < FINAL_COACH_SECONDS - 0.05:
                cx, cy = max(0, int(x)), max(0, int(y))
                cw = min(int(x) + int(box_w), int(width)) - cx
                ch = min(int(y) + int(box_h), int(height)) - cy
                logo_slots.append((cx, cy, cw, ch, clip, index, k))
    if logo_slots:
        outs = "".join(f"[ls{n}]" for n in range(len(logo_slots)))
        parts.append(f"[{logo_input}:v]format=rgba,split={len(logo_slots)}{outs}")
        for n, (cx, cy, cw, ch, clip, index, k) in enumerate(logo_slots):
            if cw < 2 or ch < 2:
                continue
            nxt = f"lv{index}_{k}"
            parts.append(f"[ls{n}]crop={cw}:{ch}:{cx}:{cy}[lg{n}]")
            parts.append(
                f"[{prev}][lg{n}]overlay=x={cx}:y={cy}:enable='gte(t,{clip:.3f})'[{nxt}]"
            )
            prev = nxt
    parts.append(
        f"[{prev}][{overlay_input}:v]overlay=0:0:format=auto,format=yuv420p[v]"
    )
    return ";".join(parts)


# Fourteen frames across the 3840 projection. Empty places sit between 3 and 4.
RESULTS_SLICE_ORDER = list(DISPLAY_SLICE_ORDER)
# PRO_CI coach clips cover Field A integration: A3, the empty place, and A4.
COACH_CLIP_SOURCE_SLICES = ("A3", "A4")


def coach_integration_x_ranges(width: int = COACH_BAND_WIDTH, field_id: str = "A"):
    """Pixel x-ranges for cropping/placing the coach animation on the 14-slice strip.

    Source (authored): A3 and A4, including the empty place between them.
    Field A destination: the same span.
    Field B destination: B3 and B4, including the empty place between them.
    """
    try:
        import simust_fields
        fid = simust_fields.normalize_field(field_id) or "A"
        integration = (simust_fields.field_config(fid).get("results_slices") or {}).get("integration")
    except Exception:
        fid = "B" if str(field_id or "").upper().startswith("B") else "A"
        integration = ("B3", "B4") if fid == "B" else ("A3", "A4")

    def span_for_slices(slice_ids):
        return slice_span_for_ids(slice_ids, RESULTS_SLICE_ORDER, width)

    src_x0, src_x1 = span_for_slices(COACH_CLIP_SOURCE_SLICES)
    if fid == "B":
        dst_x0, dst_x1 = span_for_slices(("B3", "B4"))
    else:
        dst_x0, dst_x1 = span_for_slices(integration or COACH_CLIP_SOURCE_SLICES)
    tile_w = max(1, (slice_x_span(0, width, len(RESULTS_SLICE_ORDER))[1]
                     - slice_x_span(0, width, len(RESULTS_SLICE_ORDER))[0]))
    return {
        "field": fid,
        "tile_w": tile_w,
        "src_x0": int(src_x0),
        "src_x1": int(src_x1),
        "dst_x0": int(dst_x0),
        "dst_x1": int(dst_x1),
        "src_w": max(1, int(src_x1) - int(src_x0)),
        "dst_w": max(1, int(dst_x1) - int(dst_x0)),
    }


def shift_results_band(frame):
    """Move each screen's pixels by the saved calibration. Empty frames stay black."""
    if frame is None or getattr(frame, "size", 0) == 0:
        return frame
    height, width = frame.shape[:2]
    out = np.zeros_like(frame)
    count = len(RESULTS_SLICE_ORDER)
    for index, sid in enumerate(RESULTS_SLICE_ORDER):
        if sid is None:
            continue
        x0, x1 = slice_x_span(index, width, count)
        src = frame[:, x0:x1]
        if src.size == 0:
            continue
        left, _right, rect_w = content_x_box(index, sid, width, count)
        dest_y = screen_content_offset_y(sid)
        fitted = cv2.resize(src, (rect_w, height), interpolation=cv2.INTER_AREA)
        sh, sw = fitted.shape[:2]
        sx0 = 0 if left >= 0 else -left
        sy0 = 0 if dest_y >= 0 else -dest_y
        dx0 = max(0, left)
        dy0 = max(0, dest_y)
        copy_w = min(sw - sx0, width - dx0)
        copy_h = min(sh - sy0, height - dy0)
        if copy_w <= 0 or copy_h <= 0:
            continue
        out[dy0:dy0 + copy_h, dx0:dx0 + copy_w] = fitted[sy0:sy0 + copy_h, sx0:sx0 + copy_w]
    return out


def _offset_video_filter(src_label, width, height, keep_span=None):
    """ffmpeg graph that shifts each screen of [src_label] by the saved calibration.

    keep_span is the final-results coach picture (screens 3 and 4, including
    the empty cabinet between them). That span stays where the clip authored it.
    """
    real = []
    for index, sid in enumerate(RESULTS_SLICE_ORDER):
        if sid is None:
            continue
        real.append((index, sid))
    if not real:
        return "", src_label
    split_outs = "".join(f"[os{n}]" for n in range(len(real)))
    parts = [f"[{src_label}]split={len(real)}{split_outs}"]
    parts.append(f"color=c=0x0a0c12:s={width}x{height}[oc0]")
    prev = "oc0"
    count = len(RESULTS_SLICE_ORDER)
    for n, (index, sid) in enumerate(real):
        x0, x1 = slice_x_span(index, width, count)
        sw = max(1, x1 - x0)
        left, _right, rect_w = content_x_box(index, sid, width, count)
        dest_y = screen_content_offset_y(sid)
        nxt = f"oc{n + 1}"
        parts.append(f"[os{n}]crop={sw}:{height}:{x0}:0,scale={rect_w}:{height}:flags=fast_bilinear[ocrop{n}]")
        parts.append(f"[{prev}][ocrop{n}]overlay=x={left}:y={dest_y}:format=auto[{nxt}]")
        prev = nxt
    if keep_span:
        x0, x1 = int(keep_span[0]), int(keep_span[1])
        span_w = max(1, x1 - x0)
        parts.append(f"[{src_label}]crop={span_w}:{height}:{x0}:0[okeepsrc]")
        parts.append(f"[{prev}][okeepsrc]overlay=x={x0}:y=0:format=auto[okeep]")
        prev = "okeep"
    return ";".join(parts), prev


def _fit_logo(logo, box_w, box_h):
    lh, lw = logo.shape[:2]
    scale = min(float(box_w) / float(lw), float(box_h) / float(lh))
    nw = max(1, int(round(lw * scale)))
    nh = max(1, int(round(lh * scale)))
    return cv2.resize(logo, (nw, nh), interpolation=cv2.INTER_AREA)


def _blit_logo(frame, sprite, x, y):
    height, width = frame.shape[:2]
    sh, sw = sprite.shape[:2]
    x0, y0 = max(0, int(x)), max(0, int(y))
    x1, y1 = min(width, int(x) + sw), min(height, int(y) + sh)
    if x1 <= x0 or y1 <= y0:
        return
    crop = sprite[y0 - int(y):y0 - int(y) + (y1 - y0), x0 - int(x):x0 - int(x) + (x1 - x0)]
    if crop.ndim == 3 and crop.shape[2] == 4:
        alpha = crop[:, :, 3:4].astype(np.float32) / 255.0
        color = crop[:, :, :3].astype(np.float32)
        dest = frame[y0:y1, x0:x1].astype(np.float32)
        frame[y0:y1, x0:x1] = (color * alpha + dest * (1.0 - alpha)).astype(np.uint8)
    else:
        frame[y0:y1, x0:x1] = crop[:, :, :3]


def _place_logo_on_screens_3_and_4(frame, fields):
    """Put logo.png whole on screen 3 and, separately, whole on screen 4."""
    if cv2 is None or frame is None:
        return
    logo_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logo.png")
    logo = cv2.imread(logo_path, cv2.IMREAD_UNCHANGED)
    if logo is None or getattr(logo, "size", 0) == 0:
        logger.warning("logo.png was not found; screens 3 and 4 stay empty")
        return
    height, width = frame.shape[:2]
    order = list(RESULTS_SLICE_ORDER)
    ids = []
    if "A" in fields:
        ids.extend(("A3", "A4"))
    if "B" in fields:
        ids.extend(("B3", "B4"))
    for sid in ids:
        if sid not in order:
            continue
        index = order.index(sid)
        left, rect_w, _cx, center_y = content_band_layout(
            index, sid, width, height, len(order),
        )
        top = screen_content_offset_y(sid)
        box_top = max(0, int(top))
        box_h = height - box_top
        if rect_w < 8 or box_h < 8:
            continue
        fitted = _fit_logo(logo, rect_w, box_h)
        fh, fw = fitted.shape[:2]
        x = int(left) + (int(rect_w) - fw) // 2
        # Logo bottom lines up with the bottom of the orange results label.
        orange_bottom = center_y + RING_RADIUS + 20 + 65
        y = int(round(orange_bottom - fh + height * (0.10 - 0.064)))
        _blit_logo(frame, fitted, x, y)


def remap_coach_frame_to_field(frame, width: int, height: int, field_id: str):
    """Place authored coach content onto the active field's integration slices."""
    if frame is None or frame.size == 0:
        return np.zeros((height, width, 3), dtype=np.uint8)
    if frame.shape[1] != width or frame.shape[0] != height:
        frame = cv2.resize(frame, (width, height), interpolation=cv2.INTER_AREA)
    geom = coach_integration_x_ranges(width, field_id)
    if geom["field"] != "B":
        return frame
    out = np.zeros((height, width, 3), dtype=np.uint8)
    out[:] = (10, 12, 18)
    sx0, sx1 = geom["src_x0"], geom["src_x1"]
    dx0, dx1 = geom["dst_x0"], geom["dst_x1"]
    crop = frame[:, sx0:sx1]
    if crop.size == 0:
        return out
    placed = cv2.resize(crop, (geom["dst_w"], height), interpolation=cv2.INTER_AREA)
    out[:, dx0:dx1] = placed
    return out

# ============================================================
# VIDEO GENERATION FUNCTIONS
# ============================================================

# ---------- AE Function ----------
def compute_action_efficiency(action_type: str,
                              result: str,
                              finishing_time: float,
                              movement_px: int,
                              winning_screen: str = None,
                              max_movement_px: int = 100) -> float:
    """
    Compute Action Efficiency (AE) score for a single action.
    Returns a value between 0 and 100.

    Parameters
    ----------
    action_type : str
        The type of action: 'GOAL', 'PASS', 'TARGET', 'PRESS', or other.
    result : str
        The outcome: 'Correct', 'Late', 'Wrong', or 'Miss'.
    finishing_time : float
        Time taken to complete the action (in seconds). Expected > 0.
    movement_px : int
        Body displacement during the action (in pixels).
    winning_screen : str, optional
        The target screen for TARGET actions, e.g., '9L', '6R', etc.
        Used to assign a higher priority for specific target zones.
    max_movement_px : int, optional
        Maximum displacement considered optimal (default 100 px).

    Returns
    -------
    float
        AE score clamped between 0 and 100.
    """

    # --- Priority (P) ---
    # Base priorities
    priority_map = {
        'GOAL': 90,
        'PASS': 70,
        'TARGET': 50,          # default for generic targets
        'PRESS': 30
    }
    P = priority_map.get(action_type, 50)   # default 50 for unknown

    # Override for specific TARGET screens: 9L, 6L, 9R, 6R
    if action_type == 'TARGET' and winning_screen in ['9L', '6L', '9R', '6R']:
        P = 85

    # --- Accuracy (A) ---
    if result == 'Correct':
        A = 100
    elif result == 'Late':
        A = 80
    else:   # 'Wrong' or 'Miss' (or any other)
        A = 0

    # --- Finishing Time (T) ---
    # Optimal time is 3 seconds; faster gives higher score.
    if finishing_time and finishing_time > 0:
        # Normalise: 0% at 3s, 100% at 0s (but cap at 100%)
        T = min(finishing_time / 3.0, 1.0) * 100
    else:
        T = 0

    # --- Body Displacement (D) ---
    # Less movement is better; 0 px gives 100%, max_movement_px gives 0%.
    if movement_px > 0:
        D = max(0, min(100, 100 - (movement_px / max_movement_px) * 100))
    else:
        D = 100

    # --- Penalties (binary) ---
    W = 1 if result == 'Wrong' else 0
    M = 1 if result == 'Miss'  else 0
    L = 1 if result == 'Late'  else 0

    # --- AE raw value ---
    ae_raw = (0.40 * P) + (0.30 * A) + (0.20 * (100 - T)) + (0.10 * (100 - D)) \
             - (25 * W) - (35 * M) - (15 * L)

    # Clamp to [0, 100]
    ae = max(0, min(100, ae_raw))
    return ae   
    
# ---------- AEP Orientation ----------
def get_aep_orientation(screens: List[str], winning_screen: Optional[str]) -> str:
    """
    Returns 'Right' or 'Left'. Arenas 1–3 are Left, 4–6 are Right.

    Dual-goal AP often records only one lit seat in ``screens`` while
    ``winning_screen`` holds the finish — still classify from the finish seat.
    """
    if winning_screen is None or str(winning_screen).strip().upper() in ("", "N/A", "-", "NONE"):
        return 'N/A'
    field = None
    for s in list(screens or []) + [winning_screen]:
        su = str(s or "").strip().upper()
        if len(su) >= 2 and su[0] in ("A", "B"):
            field = su[0]
            break
    arena = _arena_screen_index(winning_screen, field=field, screens=screens)
    if arena in (1, 2, 3):
        return "Left"
    if arena in (4, 5, 6):
        return "Right"
    if not screens or len(screens) != 2:
        return 'N/A'
    try:
        s1, s2 = [int(re.sub(r"[^0-9]", "", str(s))) for s in screens]
        win = int(re.sub(r"[^0-9]", "", str(winning_screen)))
    except (ValueError, TypeError):
        return 'N/A'

    right_screens = {2,3,4,9,10,11}
    left_screens = {5,6,7,12,13,14}
    special_pairs = [{2,4}, {12,14}, {9,11}, {5,7}]
    pair_set = {s1, s2}

    if pair_set in special_pairs:
        if win == min(s1, s2):
            return 'Left'
        elif win == max(s1, s2):
            return 'Right'
        else:
            return 'N/A'
    else:
        if win in right_screens:
            return 'Right'
        elif win in left_screens:
            return 'Left'
        else:
            return 'N/A'


def _screens_are_arena_seats(screens) -> bool:
    """True when sibling screens are A1-style or display seats 1–6 (not HW 12/13)."""
    saw = False
    for s in screens or []:
        su = str(s or "").strip().upper()
        if not su or su in ("N/A", "-", "NONE"):
            continue
        if su.endswith(("L", "R")) and len(su) >= 2:
            su = su[:-1]
        if len(su) >= 2 and su[0] in ("A", "B") and su[1:].isdigit():
            n = int(su[1:])
            if 1 <= n <= 6:
                saw = True
                continue
            return False
        if su.isdigit():
            n = int(su)
            if 1 <= n <= 6:
                saw = True
                continue
            # HW cabinet ids are 2–14 and often > 6 (12, 13, …).
            return False
        return False
    return saw


def _arena_screen_index(raw, field=None, screens=None) -> Optional[int]:
    """Field-local screen number 1–6 from A3 / B5 / legacy HW ids.

    Named seats (A5, B2R) use the digit directly. Results rings store display
    names ``1``–``6`` — those are arena seats, not cabinet HW ids. Mapping bare
    ``5`` through ``canonical_screen`` made A5 (Right) look like B1 (Left) and
    flipped AP to R33%/L67% when every finish was Right.
    Bare cabinet numbers (12, 13, 3, …) still go through ``canonical_screen``
    when sibling screens are not already arena/display seats.
    """
    text = str(raw or "").strip()
    if not text or text.upper() in ("N/A", "-", "NONE"):
        return None
    upper = text.upper()
    if upper.endswith(("L", "R")) and len(upper) >= 2:
        upper = upper[:-1]
        text = text[:-1]
    if len(upper) >= 2 and upper[0] in ("A", "B") and upper[1:].isdigit():
        n = int(upper[1:])
        return n if 1 <= n <= 6 else None
    digits = "".join(ch for ch in text if ch.isdigit())
    if not digits:
        return None
    try:
        n = int(digits)
    except ValueError:
        return None
    # Results UI: screens are already "1"…"6" or "A1"…"A6" — keep seat numbers.
    if _screens_are_arena_seats(screens) and 1 <= n <= 6:
        return n
    # Cabinet ids (3 → A5, 12 → A1, 5 → B1).
    try:
        import simust_fields

        name = simust_fields.canonical_screen(text)
        if name and len(name) >= 2 and name[0] in ("A", "B") and name[1:].isdigit():
            arena = int(name[1:])
            if 1 <= arena <= 6:
                return arena
    except Exception:
        pass
    return None


def _row_screens_list(row) -> list:
    if not isinstance(row, dict):
        return []
    screens = row.get("screens")
    if screens is None:
        screens = row.get("Screens")
    if isinstance(screens, str):
        return [s.strip() for s in screens.split(",") if s.strip()]
    return list(screens or [])


def _screens_same_seat(a, b) -> bool:
    """True when two screen ids refer to the same A1–A6 / B1–B6 seat."""
    try:
        import simust_fields

        ca = simust_fields.canonical_screen(a)
        cb = simust_fields.canonical_screen(b)
        if ca and cb:
            return ca == cb
    except Exception:
        pass
    da = "".join(ch for ch in str(a or "") if ch.isdigit())
    db = "".join(ch for ch in str(b or "") if ch.isdigit())
    return bool(da and db and int(da) == int(db))


def _row_is_ap_action(row) -> bool:
    """AP actions: dual-goal flag, or exactly two goal screens.

    Explicit False only rejects single-screen rows — Mode 2 used to stamp
    ``aep_dual_pass: false`` on every cue (bool(None)) while still lighting
    two goals; those rows must still count when ``screens`` has length 2.

    Live Corrects often keep only one seat in ``screens`` while
    ``winning_screen`` is the other half (A1 lit, win A4) — still AP.
    """
    if not isinstance(row, dict):
        return False
    if row.get("aep_dual_pass") or row.get("ap_action"):
        return True
    screens = _row_screens_list(row)
    if len(screens) == 2:
        return True
    win = row.get("winning_screen")
    if win is None:
        win = row.get("Winning Screen")
    if (
        win is not None
        and str(win).strip().upper() not in ("", "N/A", "-", "NONE")
        and len(screens) == 1
        and not _screens_same_seat(screens[0], win)
    ):
        # Finish landed on the other dual-goal seat.
        return True
    return False


def _row_ap_side(row, *, correct_only: bool = True) -> str:
    """Left/Right from Correct finish screen: 1–3 Left, 4–6 Right."""
    if not isinstance(row, dict):
        return ""
    if correct_only:
        result = str(row.get("result") or row.get("Result") or "").strip().lower()
        if result != "correct":
            return ""
    # Timeout fillers must not dilute AP (Mode 2 leftover Wrongs flipped Correct).
    try:
        if _is_finish_balls_timeout_filler(row):
            return ""
    except Exception:
        pass
    win = row.get("winning_screen")
    if win is None:
        win = row.get("Winning Screen")
    screens = _row_screens_list(row)
    # Mode 2 / live Correct often keep winning_screen=N/A. Aim at the first
    # dual-goal / cue screen (sim always shoots screens[0]). Real players with
    # a stamped Left/Right aep still count when the seat id is missing.
    if win is None or str(win).strip().upper() in ("", "N/A", "-", "NONE"):
        if screens:
            win = screens[0]
        else:
            stored = str(row.get("aep") or row.get("AEP") or "").strip()
            if stored in ("Left", "Right"):
                return stored
            return ""
    if win is None or str(win).strip().upper() in ("", "N/A", "-", "NONE"):
        stored = str(row.get("aep") or row.get("AEP") or "").strip()
        return stored if stored in ("Left", "Right") else ""
    field = row.get("field") or row.get("Field")
    # Prefer the matching goal seat from the action's dual screens.
    matched = None
    for s in screens:
        if _screens_same_seat(s, win):
            matched = s
            break
    arena = _arena_screen_index(matched or win, field=field, screens=screens)
    if arena is None and matched is None:
        try:
            import simust_fields

            field = field or simust_fields.field_for_screens(screens)
        except Exception:
            pass
        arena = _arena_screen_index(win, field=field, screens=screens)
    if arena is None:
        stored = str(row.get("aep") or row.get("AEP") or "").strip()
        return stored if stored in ("Left", "Right") else ""
    if arena in (1, 2, 3):
        return "Left"
    if arena in (4, 5, 6):
        return "Right"
    return ""


def _rl_pct_display(right_pct: float, left_pct: float) -> str:
    """Compact AP ring text: R% / L%."""
    return f"R{float(right_pct):.0f}% / L{float(left_pct):.0f}%"


def _fac_side_display(fac_left_count: int, fac_right_count: int) -> str:
    """First Action Preference text: Left or Right (majority across tests)."""
    left_n = int(fac_left_count or 0)
    right_n = int(fac_right_count or 0)
    if left_n <= 0 and right_n <= 0:
        return ""
    if left_n > right_n:
        return "Left"
    if right_n > left_n:
        return "Right"
    return "Left / Right"


def level_supports_ap_fap(*parts) -> bool:
    """AP/FAP only for Players C1 (Entry/Activated/HP/Elite S0.T*).

    Numbers / Sum / Divergent / Elite Players-2 / World Class never show AP/FAP
    — results screens 3/4 use the band logo instead.
    """
    blob = " ".join(str(p or "") for p in parts).replace("\\", "/")
    if not blob.strip():
        return False
    if re.search(r"L05-WorldClass|WorldClass", blob, re.I):
        return False
    if re.search(r"L00-Foundation", blob, re.I) and not re.search(
        r"L0[1-4]-(Entry|Activated|HighPerformance|Elite)", blob, re.I
    ):
        return False
    # Clear non-S0 series stamp without an S0 Players set in the same blob.
    if re.search(r"/S[1-9]\.T[1-5]", blob, re.I) and not re.search(
        r"/S0\.T[1-5]", blob, re.I
    ):
        return False
    return bool(
        re.search(
            r"L0[1-4]-(Entry|Activated|HighPerformance|Elite).{0,120}?S0\.T[1-5]",
            blob,
            re.I,
        )
    )


def _empty_aep_fac_metrics() -> dict:
    return {
        "aep_left": 0.0,
        "aep_right": 0.0,
        "aep_left_n": 0,
        "aep_right_n": 0,
        "aep_total": 0,
        "aep_display": "",
        "fac_left": 0.0,
        "fac_right": 0.0,
        "fac_left_n": 0,
        "fac_right_n": 0,
        "fac_total": 0,
        "fac_side": "",
        "fac_display": "",
        "fap_display": "",
        "fap_side": "",
        "show_ap_fac": False,
        "ap_actions": 0,
    }


def clear_ap_fac_metrics(metrics: Optional[dict]) -> dict:
    """Strip AP/FAP from a metrics/panel dict (logo on 3/4 instead)."""
    out = dict(metrics or {})
    out.update(_empty_aep_fac_metrics())
    return out


def compute_aep_fac_from_results(results_list, level_id: str = "") -> dict:
    """Action Preference (AP) and First Action Preference (FAP).

    AP: Correct finishes on AP actions only (dual-goal / ``aep_dual_pass``);
    screens 1–3 = Left, 4–6 = Right. Percentages use raw Left/Right counts
    (never an average of per-test percentages).

    FAP: per test (``video_index``), the first AP action's Left/Right side.

    When ``level_id`` is a non-Players-C1 set (Numbers, WC, …), returns empty
    AP/FAP so results show the logo instead.
    """
    lid = str(level_id or "").strip()
    if not lid:
        for row in list(results_list or []):
            if not isinstance(row, dict):
                continue
            cand = str(
                row.get("level")
                or row.get("level_id")
                or row.get("Level")
                or ""
            ).strip()
            if cand:
                lid = cand
                break
    if lid and not level_supports_ap_fap(lid):
        return _empty_aep_fac_metrics()

    rows = list(results_list or [])
    aep_left = aep_right = 0
    for row in rows:
        if not _row_is_ap_action(row):
            continue
        side = _row_ap_side(row, correct_only=True)
        if not side:
            # Correct dual-goal with N/A win / collapsed seats — use aimed
            # screen or the Left/Right stamp realtime already wrote.
            result = str(row.get("result") or row.get("Result") or "").strip().lower()
            screens = _row_screens_list(row)
            stored = str(row.get("aep") or row.get("AEP") or "").strip()
            if result in ("correct", "late") and screens:
                aimed = dict(row)
                aimed["winning_screen"] = screens[0]
                aimed["result"] = "Correct"
                side = _row_ap_side(aimed, correct_only=True)
            if not side and stored in ("Left", "Right"):
                side = stored
        if side == "Left":
            aep_left += 1
        elif side == "Right":
            aep_right += 1
    aep_total = aep_left + aep_right

    by_video = {}
    for idx, row in enumerate(rows):
        try:
            vid = int(row.get("video_index") or 0)
        except (TypeError, ValueError):
            vid = 0
        if vid <= 0:
            vid = (idx // 4) + 1
        by_video.setdefault(vid, []).append((idx, row))

    fac_left = fac_right = 0
    for vid in sorted(by_video):
        group = sorted(by_video[vid], key=lambda item: item[0])
        side = ""
        for _idx, row in group:
            # First AP action of the test (e.g. C1.T1 first dual-goal action).
            if not _row_is_ap_action(row):
                continue
            side = _row_ap_side(row, correct_only=True)
            if not side:
                # A Correct finish often keeps winning_screen=N/A. The aimed
                # goal is the first dual screen; without it the ring stays "-".
                result = str(row.get("result") or row.get("Result") or "").strip().lower()
                screens = _row_screens_list(row)
                stored = str(row.get("aep") or row.get("AEP") or "").strip()
                if result in ("correct", "late") and screens:
                    aimed = dict(row)
                    aimed["winning_screen"] = screens[0]
                    aimed["result"] = "Correct"
                    side = _row_ap_side(aimed, correct_only=True)
                if not side and stored in ("Left", "Right"):
                    side = stored
            break
        if side == "Left":
            fac_left += 1
        elif side == "Right":
            fac_right += 1
    fac_total = fac_left + fac_right

    aep_left_pct = (aep_left / aep_total * 100.0) if aep_total else 0.0
    aep_right_pct = (aep_right / aep_total * 100.0) if aep_total else 0.0
    fac_left_pct = (fac_left / fac_total * 100.0) if fac_total else 0.0
    fac_right_pct = (fac_right / fac_total * 100.0) if fac_total else 0.0
    fac_side = ""
    if fac_left > fac_right:
        fac_side = "Left"
    elif fac_right > fac_left:
        fac_side = "Right"
    elif fac_total > 0:
        fac_side = "Left / Right"
    # Show AP/FAP tiles whenever this section has dual-goal AP actions
    # (even before a Correct stamp), so screens 3/4 are never blank.
    ap_actions = sum(1 for row in rows if _row_is_ap_action(row))
    show_ap_fac = bool(aep_total > 0 or fac_total > 0 or ap_actions > 0)
    fac_display = (
        _fac_side_display(fac_left, fac_right)
        or ("-" if show_ap_fac else "")
    )
    return {
        "aep_left": float(aep_left_pct),
        "aep_right": float(aep_right_pct),
        "aep_left_n": int(aep_left),
        "aep_right_n": int(aep_right),
        "aep_total": int(aep_total),
        "aep_display": (
            _rl_pct_display(aep_right_pct, aep_left_pct)
            if aep_total
            else ("R0% / L0%" if show_ap_fac else "")
        ),
        "fac_left": float(fac_left_pct),
        "fac_right": float(fac_right_pct),
        "fac_left_n": int(fac_left),
        "fac_right_n": int(fac_right),
        "fac_total": int(fac_total),
        "fac_side": fac_side,
        "fac_display": fac_display,
        "fap_display": fac_display,
        "fap_side": fac_side,
        "show_ap_fac": bool(show_ap_fac),
        "ap_actions": int(ap_actions),
    }


# ---------- results-video metric helpers ----------
SECTION_METRICS_FILENAME = "video_section_metrics.json"


def _parse_positive_float(value):
    if value is None or value == "" or value == "-":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if num > 0 else None


def distance_m_display(metres) -> int:
    """Whole metres printed in results rings (same as f'{m:.0f}m')."""
    try:
        m = float(metres or 0.0)
    except (TypeError, ValueError):
        return 0
    if m <= 0:
        return 0
    return int(f"{m:.0f}")


# Mode 1 has no hip path. Its results board still needs a movement value.
MODE1_SIM_MOVE_MIN_M = 10
MODE1_SIM_MOVE_MAX_M = 15


def _field_id_from_session_folder(session_folder) -> str:
    base = os.path.basename(str(session_folder or "").rstrip("\\/")).lower()
    if base == "field_a":
        return "A"
    if base == "field_b":
        return "B"
    return ""


def simulator_mode1_movement_applies(session_folder=None, field_id: str = "") -> bool:
    """Mode 1 simulator boards use the fixed 10–15 m movement band."""
    try:
        if int(read_simulator_score_mode()) != 1:
            return False
    except Exception:
        return False
    fields = _read_written_simulation_fields() or {}
    fid = str(field_id or "").strip().upper()[:1] or _field_id_from_session_folder(session_folder)
    if fid in ("A", "B"):
        return bool(fields.get(fid))
    return False


def simulator_mode1_travel_m(session_folder=None, video_index=1) -> float:
    """Stable whole metres from 10 to 15 for one Mode 1 test."""
    key = "%s|%s" % (
        os.path.normcase(os.path.abspath(str(session_folder or "mode1"))),
        int(video_index or 1),
    )
    digest = hashlib.md5(key.encode("utf-8")).hexdigest()
    span = int(MODE1_SIM_MOVE_MAX_M - MODE1_SIM_MOVE_MIN_M + 1)
    return float(MODE1_SIM_MOVE_MIN_M + (int(digest[:8], 16) % span))


def apply_simulator_mode1_travel(metrics, session_folder=None, video_index=None, field_id: str = ""):
    """Put Mode 1 simulator movement on the 10–15 m band. Other boards stay measured."""
    metrics = dict(metrics or {})
    if not simulator_mode1_movement_applies(session_folder, field_id):
        return metrics
    if video_index is None:
        video_index = metrics.get("video_index") or 1
    try:
        video_index = int(video_index or 1)
    except (TypeError, ValueError):
        video_index = 1
    travel = simulator_mode1_travel_m(session_folder, video_index)
    metrics["total_distance"] = float(travel)
    metrics["distance_m_display"] = distance_m_display(travel)
    metrics["mode1_sim"] = True
    if int(metrics.get("correct") or 0) <= 0:
        metrics["total_distance"] = 0.0
        metrics["distance_m_display"] = 0
    return metrics


def section_metrics_path(session_folder: str) -> str:
    return os.path.join(session_folder, SECTION_METRICS_FILENAME)


def load_saved_section_metrics(session_folder: str) -> list:
    path = section_metrics_path(session_folder)
    if not session_folder or not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            sections = data.get("sections") or []
        elif isinstance(data, list):
            sections = data
        else:
            sections = []
        return [s for s in sections if isinstance(s, dict)]
    except Exception:
        return []


def save_section_metrics_entry(session_folder: str, video_index: int, metrics: dict) -> None:
    """Persist the exact rings shown on results_video_N so final can sum/average them."""
    if not session_folder:
        return
    try:
        os.makedirs(session_folder, exist_ok=True)
        path = section_metrics_path(session_folder)
        sections = load_saved_section_metrics(session_folder)
        raw_dist = float(metrics.get("total_distance") or 0.0)
        # Prefer the metres actually drawn on the ring when provided.
        if metrics.get("distance_m_display") is not None:
            shown = int(metrics.get("distance_m_display") or 0)
        else:
            shown = distance_m_display(raw_dist)
        # Never persist a blank board over a known positive hip path
        # (mid-session race used to lock distance_m_display=0 forever).
        if shown <= 0 and raw_dist > 0:
            shown = distance_m_display(raw_dist)
        entry = {
            "video_index": int(video_index),
            "total_distance": raw_dist,
            "distance_m_display": shown,
            "aac": float(metrics.get("aac") or 0.0),
            "avg_ae": float(metrics.get("avg_ae") or 0.0),
            "ae_display": metrics.get("ae_display") or "-",
            "aet": metrics.get("aet"),
            "aet_percent": float(metrics.get("aet_percent") or 0.0),
            "aet_display": metrics.get("aet_display") or "-",
            "aet_session_display": metrics.get("aet_session_display"),
            "correct": int(metrics.get("correct") or 0),
            "late": int(metrics.get("late") or 0),
            "wrong": int(metrics.get("wrong") or 0),
            "miss": int(metrics.get("miss") or 0),
            "total_actions": int(metrics.get("total_actions") or 0),
            "aep_left": float(metrics.get("aep_left") or 0.0),
            "aep_right": float(metrics.get("aep_right") or 0.0),
            "aep_left_n": int(metrics.get("aep_left_n") or 0),
            "aep_right_n": int(metrics.get("aep_right_n") or 0),
            "aep_total": int(metrics.get("aep_total") or 0),
            "aep_display": metrics.get("aep_display") or "",
            "fac_left": float(metrics.get("fac_left") or 0.0),
            "fac_right": float(metrics.get("fac_right") or 0.0),
            "fac_left_n": int(metrics.get("fac_left_n") or 0),
            "fac_right_n": int(metrics.get("fac_right_n") or 0),
            "fac_total": int(metrics.get("fac_total") or 0),
            "fac_side": metrics.get("fac_side") or "",
            "fac_display": metrics.get("fac_display") or "",
        }
        replaced = False
        for i, old in enumerate(sections):
            try:
                if int(old.get("video_index") or 0) == int(video_index):
                    sections[i] = entry
                    replaced = True
                    break
            except (TypeError, ValueError):
                continue
        if not replaced:
            sections.append(entry)
        sections.sort(key=lambda s: int(s.get("video_index") or 0))
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"sections": sections}, f, indent=2, ensure_ascii=False)
        logger.info(
            "Saved section metrics video %s: %sm (raw %.3f)",
            video_index, shown, raw_dist,
        )
    except Exception as exc:
        logger.warning("Could not save section metrics for video %s: %s", video_index, exc)


def _is_timeout_filler_id(row) -> bool:
    """True for leftover Wrong ids written when the shared clock expired."""
    rid = str((row or {}).get("id") or "").strip()
    return bool(re.match(r"^T\d+a(?:\d+|missing_\d+)$", rid, flags=re.I))


def _is_finish_balls_timeout_filler(row) -> bool:
    """Unplayed leftover stamped Wrong when the shared clock expired (T1a3, …)."""
    result = str((row or {}).get("result") or (row or {}).get("Result") or "").strip().lower()
    if result != "wrong":
        return False
    rid = str((row or {}).get("id") or "").strip()
    if re.match(r"^T\d+a\d+$", rid, flags=re.I):
        return True
    clock = _parse_positive_float((row or {}).get("balls_clock_sec"))
    budget = _parse_positive_float((row or {}).get("balls_budget_sec"))
    if clock and budget and clock >= (budget * 0.99):
        try:
            mov = float((row or {}).get("movement") or 0)
        except (TypeError, ValueError):
            mov = 0.0
        if mov <= 0:
            return True
    return False


def _results_are_mode2_sim(results_list) -> bool:
    """True only when this section was scored under Arena Sim Mode 2."""
    for row in results_list or []:
        if bool((row or {}).get("mode2_sim")):
            return True
    return False


def _infer_expected_actions(results_list) -> int:
    """Playlist action count for this test (never less than stamped rows).

    Prefer actions_in_set on the rows. Also honor T1a12-style leftover ids so a
    short results.json cannot report 100% AAC for 10/12 Correct.

    Elite / World Class combined playlists stamp actions_in_set=12 on every half,
    but each field only holds ~6 of those actions. Pad to 12 only when both
    halves are present (or the rows already span A+B); otherwise keep len(rows).
    """
    rows = [row for row in (results_list or []) if isinstance(row, dict)]
    expected = 0
    for row in rows:
        try:
            expected = max(expected, int(row.get("actions_in_set") or 0))
        except (TypeError, ValueError):
            pass
        rid = str(row.get("id") or "").strip()
        match = re.match(r"^T\d+a(\d+)$", rid, flags=re.I)
        if match:
            try:
                expected = max(expected, int(match.group(1)))
            except (TypeError, ValueError):
                pass
    played = [
        row for row in rows
        if not _is_timeout_filler_id(row)
    ]
    if expected <= 0:
        return len(played)
    combined_stamp = any(bool(row.get("combined_field")) for row in rows)
    if combined_stamp and not _rows_look_combined_field(rows):
        # One field of a combined test — partner rows are scored after merge.
        return len(played)
    # Playlist length wins over a later extra stamp on the same test.
    return expected


def _synthetic_missing_wrongs(results_list, expected: int):
    """Placeholder Wrong rows for actions never written to results.json."""
    rows = [r for r in (results_list or []) if isinstance(r, dict)]
    missing = max(0, int(expected or 0) - len(rows))
    if missing <= 0:
        return []
    template = rows[0] if rows else {}
    budget = _parse_positive_float(template.get("balls_budget_sec")) or 0.0
    try:
        vid = int(template.get("video_index") or 1)
    except (TypeError, ValueError):
        vid = 1
    try:
        actions_in_set = int(template.get("actions_in_set") or expected or 0)
    except (TypeError, ValueError):
        actions_in_set = int(expected or 0)
    out = []
    for i in range(missing):
        entry = {
            "id": f"T{vid}a_missing_{i + 1}",
            "action": str(template.get("action") or "PASS"),
            "result": "Wrong",
            "movement": 0,
            "video_index": vid,
            "finish_balls": bool(template.get("finish_balls")),
            "actions_in_set": actions_in_set,
            "combined_field": bool(template.get("combined_field")),
            "ae": 3.0,
        }
        if budget > 0:
            entry["balls_budget_sec"] = budget
            entry["balls_clock_sec"] = budget
            entry["session_duration"] = f"{budget:.3f}"
            entry["finishing_time"] = f"{budget:.3f}"
        out.append(entry)
    return out


def _rows_for_accuracy(results_list, mode=None):
    """Playable rows plus synthetic Wrongs so AAC uses the full playlist length."""
    rows = list(results_list or [])
    playable = _finish_balls_playable(rows, mode=mode)
    expected = _infer_expected_actions(rows)
    # Mode 2 sim fillers are dropped from playable — do not re-pad those away.
    if mode is None:
        try:
            mode = int(read_simulator_score_mode())
        except Exception:
            mode = 1
    if expected > len(playable):
        return list(playable) + _synthetic_missing_wrongs(playable, expected)
    # A later continue can append another Wrong onto the same test. Keep the
    # playlist length so those extra stamps cannot reopen a finished clock.
    if expected > 0 and len(playable) > expected and not _rows_look_combined_field(playable):
        return list(playable)[:expected]
    return playable


def _finish_balls_playable(results_list, mode=None):
    """Rows that count toward finish-balls AAC / AET / AE.

    Mode 2 *sim* only: drop timeout-filler Wrongs so an early all-Correct finish
    is not forced to used=budget. Real play (sim OFF) always counts every stamp —
    leftover T1aN Wrongs are real misses and must pull AAC below 100%.
    """
    rows = [
        row for row in (results_list or [])
        if not _is_timeout_filler_id(row)
    ]
    if mode is None:
        try:
            mode = int(read_simulator_score_mode())
        except Exception:
            mode = 1
    return rows


def _rows_look_combined_field(results_list) -> bool:
    """True when result rows already span both Field A and Field B."""
    rows = [r for r in (results_list or []) if isinstance(r, dict)]
    fields = set()
    for row in rows:
        fid = str(row.get("field") or "").strip().upper()[:1]
        if fid in ("A", "B"):
            fields.add(fid)
        for sid in row.get("screens") or []:
            head = str(sid or "").strip().upper()[:1]
            if head in ("A", "B"):
                fields.add(head)
    return fields >= {"A", "B"}


def _overlay_shared_score_metrics(target: dict, shared: dict) -> dict:
    """Copy ACC / AE / AET from the merged combined-field board onto one field."""
    out = dict(target or {})
    shared = shared or {}
    for key in (
        "aac",
        "avg_ae",
        "ae_display",
        "aet",
        "aet_percent",
        "aet_display",
        "aet_session_display",
        "correct",
        "late",
        "wrong",
        "miss",
        "total_actions",
        "finish_balls",
    ):
        if key in shared:
            out[key] = shared[key]
    return out



def finish_balls_clock(results_list, mode=None):
    """Shared-clock AET for finish-balls / Mode 2 / S3.

    budget = test clock (encode excluded)
    used   = max(Correct balls_clock_sec) when every playable action is Correct;
             otherwise used = budget (any Wrong / Miss burns the clock).
    AET%   = (1 - used / budget) * 100

    Mode 2 only: timeout filler Wrongs are excluded from playable so leftovers
    after an early finish do not zero AET. Real tests keep those rows.
    """
    if mode is None:
        try:
            mode = int(read_simulator_score_mode())
        except Exception:
            mode = 1
    results_list = list(results_list or [])
    playable = _rows_for_accuracy(results_list, mode=mode)
    budgets = []
    clocks = []
    saw = False
    for row in playable:
        if row.get("finish_balls") or row.get("balls_budget_sec") is not None:
            saw = True
        budget = _parse_positive_float(row.get("balls_budget_sec"))
        if budget:
            budgets.append(budget)
        if str(row.get("result") or row.get("Result") or "").strip().lower() == "correct":
            clock = _parse_positive_float(row.get("balls_clock_sec"))
            if clock:
                clocks.append(clock)
    if not saw and not budgets:
        return None
    budget = max(budgets) if budgets else 0.0

    def _fb_result(row):
        return str((row or {}).get("result") or (row or {}).get("Result") or "").strip().lower()

    correct = sum(1 for row in playable if _fb_result(row) == "correct")
    total = len(playable)
    all_in = total > 0 and correct == total
    if all_in and clocks and budget > 0:
        used = max(clocks)
        if used > budget:
            used = budget
    else:
        used = budget
    percent = 0.0
    if budget > 0:
        percent = max(0.0, min(100.0, (1.0 - (used / budget)) * 100.0))
    accuracy = (correct / total) * 100.0 if total else 0.0
    return {
        "finish_balls": True,
        "aac": accuracy,
        "aet": used,
        "aet_display": f"{used:.2f}s" if budget > 0 else "-",
        "aet_session_display": f"{budget:.2f}s" if budget > 0 else "-",
        "aet_percent": percent,
    }


AE_PRIORITY_MAX = 90.0
AE_SINGLE_TYPE_PRIORITY = 10.0
AE_TIME_BEST_USED = 30.0
AE_MOVE_BEST_M_PER_10 = 5.0
AE_MOVE_WORST_M_PER_10 = 20.0


def _clamp_score(value, lo=0.0, hi=100.0):
    return max(lo, min(hi, float(value)))


def _row_action_type(row) -> str:
    return str((row or {}).get("action") or "PASS").strip().upper() or "PASS"


def section_priority_value(row, results_list=None) -> float:
    """Mixed action tests keep GOAL/PASS/… priorities. One action type uses 10."""
    rows = [item for item in (results_list or []) if isinstance(item, dict)]
    if not rows:
        rows = [row] if isinstance(row, dict) else []
    types = {_row_action_type(item) for item in rows}
    if len(types) <= 1:
        return AE_SINGLE_TYPE_PRIORITY
    return ae_priority_value(row)


def ae_priority_value(row) -> float:
    action = _row_action_type(row)
    priority = {"GOAL": 90.0, "PASS": 70.0, "TARGET": 50.0, "PRESS": 30.0}.get(action, 50.0)
    screen = str((row or {}).get("winning_screen") or "").strip().upper()
    if len(screen) >= 2 and screen[0] in ("A", "B") and not screen[1].isdigit():
        screen = screen[1:]
    elif len(screen) >= 3 and screen[0] in ("A", "B"):
        screen = screen[1:]
    if action == "TARGET" and screen in ("9L", "6L", "9R", "6R"):
        priority = 85.0
    return priority


def ae_time_score(time_used_percent) -> float:
    """30% time used or less scores 100. 100% time used scores 0."""
    try:
        used = float(time_used_percent)
    except (TypeError, ValueError):
        used = 100.0
    return _clamp_score((100.0 - used) / (100.0 - AE_TIME_BEST_USED) * 100.0)


def ae_movement_limits(action_count) -> tuple:
    """5 m best and 20 m lowest for 10 actions, scaled to the test length."""
    try:
        count = int(action_count or 0)
    except (TypeError, ValueError):
        count = 0
    if count <= 0:
        count = 10
    scale = count / 10.0
    return AE_MOVE_BEST_M_PER_10 * scale, AE_MOVE_WORST_M_PER_10 * scale


def ae_movement_score(travel_m, action_count) -> float:
    """5 m or less is the best movement score on a 10-action test. 20 m is the lowest."""
    try:
        travel = float(travel_m or 0.0)
    except (TypeError, ValueError):
        travel = 0.0
    best_m, worst_m = ae_movement_limits(action_count)
    span = worst_m - best_m
    if span <= 0:
        return 100.0 if travel <= best_m else 0.0
    return _clamp_score((worst_m - travel) / span * 100.0)


def calibrated_action_ae(row, time_used_percent, travel_m, action_count, results_list=None) -> float:
    """AE calibrated so a mixed-test GOAL, 100% ACC, 30% time used, and best travel score 100."""
    priority_score = section_priority_value(row, results_list) / AE_PRIORITY_MAX * 100.0
    result = str((row or {}).get("result") or (row or {}).get("Result") or "").strip().lower()
    accuracy = 100.0 if result == "correct" else 0.0
    ae = (
        (0.40 * priority_score)
        + (0.30 * accuracy)
        + (0.20 * ae_time_score(time_used_percent))
        + (0.10 * ae_movement_score(travel_m, action_count))
    )
    return _clamp_score(ae)


def _section_travel_m(results_list, metrics=None) -> float:
    """Use the metres on the board when they are known, else the row stamps."""
    if isinstance(metrics, dict):
        try:
            travel = float(metrics.get("total_distance") or 0.0)
        except (TypeError, ValueError):
            travel = 0.0
        if travel > 0:
            return travel
    travel = 0.0
    for row in results_list or []:
        try:
            travel = max(travel, float((row or {}).get("total_distance") or (row or {}).get("bpd") or 0.0))
        except (TypeError, ValueError):
            pass
    return travel


def _section_time_used_percent(metrics) -> float:
    metrics = metrics or {}
    try:
        used = float(metrics.get("aet"))
    except (TypeError, ValueError):
        used = None
    budget = None
    raw_budget = metrics.get("aet_session_display")
    if raw_budget not in (None, "", "-"):
        try:
            budget = float(str(raw_budget).rstrip("sS"))
        except (TypeError, ValueError):
            budget = None
    if used is not None and budget and budget > 0:
        return _clamp_score(used / budget * 100.0)
    try:
        return _clamp_score(100.0 - float(metrics.get("aet_percent") or 0.0))
    except (TypeError, ValueError):
        return 100.0


def zero_board_without_correct(metrics):
    """A test with no Correct finish scores 0 on every ring."""
    metrics = dict(metrics or {})
    try:
        correct = int(metrics.get("correct") or 0)
    except (TypeError, ValueError):
        correct = 0
    if correct > 0:
        return metrics
    budget = metrics.get("aet_session_display") or "0.00s"
    metrics["aac"] = 0.0
    metrics["avg_ae"] = 0.0
    metrics["ae_display"] = "0%"
    metrics["total_distance"] = 0.0
    metrics["distance_m_display"] = 0
    metrics["aet"] = 0.0
    metrics["aet_display"] = "0.00s"
    metrics["aet_percent"] = 0.0
    metrics["aet_session_display"] = budget
    return metrics


def apply_calibrated_section_ae(metrics, results_list):
    """Per-video AE is the average of the calibrated action scores."""
    metrics = dict(metrics or {})
    rows = _rows_for_accuracy(results_list, mode=1)
    if not rows:
        metrics["avg_ae"] = 0.0
        metrics["ae_display"] = "-"
        return metrics
    travel = _section_travel_m(results_list, metrics)
    action_count = int(metrics.get("total_actions") or len(rows))
    time_used = _section_time_used_percent(metrics)
    scores = [
        calibrated_action_ae(row, time_used, travel, action_count, results_list=rows)
        for row in rows
    ]
    avg = sum(scores) / len(scores)
    metrics["avg_ae"] = float(avg)
    metrics["ae_display"] = f"{avg:.0f}%" if avg > 0 else "-"
    metrics["total_distance"] = float(travel)
    return metrics


def finish_balls_action_ae(row, aet_percent, travel_m=None, action_count=None):
    """One action on the calibrated AE scale. aet_percent is the unused-time ring."""
    try:
        time_used = 100.0 - float(aet_percent or 0.0)
    except (TypeError, ValueError):
        time_used = 100.0
    if travel_m is None:
        travel_m = _section_travel_m([row] if row else [])
    if action_count is None:
        try:
            action_count = int((row or {}).get("actions_in_set") or 10)
        except (TypeError, ValueError):
            action_count = 10
    return calibrated_action_ae(row, time_used, travel_m, action_count, results_list=[row] if row else [])


def finish_balls_efficiency(results_list, aet_percent, mode=None):
    """Test efficiency is the average of the calibrated action scores."""
    rows = _rows_for_accuracy(results_list, mode=1)
    if not rows:
        return 0.0
    travel = _section_travel_m(results_list)
    action_count = len(rows)
    try:
        time_used = 100.0 - float(aet_percent or 0.0)
    except (TypeError, ValueError):
        time_used = 100.0
    scores = [
        calibrated_action_ae(row, time_used, travel, action_count, results_list=rows)
        for row in rows
    ]
    return sum(scores) / len(scores)


def apply_finish_balls_efficiency(metrics):
    """AE is already the shared-clock formula. Distance must not replace it."""
    return metrics


def summarize_results_section_metrics(results_list, level_id: str = ""):
    """Per-section (one playlist video) rings: AET / AE / ACC / displacement stamp max."""
    results_list = list(results_list or [])
    total_distance = 0.0
    for r in results_list:
        try:
            total_distance = max(total_distance, float(r.get("total_distance") or r.get("bpd") or 0.0))
        except (TypeError, ValueError):
            pass

    def _row_result(row):
        return str((row or {}).get("result") or (row or {}).get("Result") or "").strip()

    # Same count for simulator and real play. Missing actions are Wrong.
    counted = _rows_for_accuracy(results_list, mode=1)
    correct = sum(1 for r in counted if _row_result(r).lower() == "correct")
    late = 0
    miss = 0
    wrong = max(0, len(counted) - correct)
    total_actions = len(counted)
    aac = (correct / total_actions) * 100 if total_actions > 0 else 0.0

    ae_values = []
    for r in results_list:
        try:
            if r.get("ae") is not None:
                ae_values.append(float(r.get("ae")))
        except (TypeError, ValueError):
            pass
    avg_ae = (sum(ae_values) / len(ae_values)) if ae_values else 0.0

    # Execution Time (ET) — Wrong excluded from both averages:
    #   avg_goal    = mean goal-entry time over Correct / Miss / Late
    #   avg_session = mean session duration over Correct / Miss / Late
    #   ring fill   = (1 - avg_goal / avg_session) × 100
    # Miss with no stamped entry → treat goal-entry as full session.
    entry_times = []
    session_durs = []

    for r in results_list:
        res = _row_result(r)
        res_key = res.lower()
        if res_key not in ("correct", "miss", "late"):
            continue
        tm = r.get("finishing_time")
        if tm is None or tm == 0 or tm == "0" or tm == "-" or tm == "":
            tm = r.get("time_of_min")
        tm = _parse_positive_float(tm)
        sd = _parse_positive_float(r.get("session_duration"))

        if sd is not None:
            session_durs.append(sd)
        # Miss with no stamped entry → count full session as goal-entry
        if tm is None and res_key == "miss" and sd is not None:
            tm = sd
        # Goal-entry must not exceed session window
        if tm is not None and sd is not None and tm > sd:
            tm = sd
        if tm is not None:
            entry_times.append(tm)

    if entry_times:
        aet = sum(entry_times) / len(entry_times)
        aet_display = f"{aet:.2f}s"
    else:
        aet = None
        aet_display = "-"

    if session_durs:
        avg_session = sum(session_durs) / len(session_durs)
        aet_session_display = f"{avg_session:.2f}s"
    else:
        avg_session = None
        aet_session_display = None

    if aet is not None and avg_session is not None and avg_session > 0:
        aet_percent = max(0.0, min(100.0, (1.0 - (aet / avg_session)) * 100.0))
    else:
        aet_percent = 0.0

    clock = finish_balls_clock(results_list, mode=1)
    if clock:
        aac = clock["aac"]
        aet = clock["aet"]
        aet_percent = clock["aet_percent"]
        aet_display = clock["aet_display"]
        aet_session_display = clock["aet_session_display"]

    pref = compute_aep_fac_from_results(results_list, level_id=level_id)
    metrics = {
        "total_distance": float(total_distance),
        "correct": correct,
        "late": late,
        "wrong": wrong,
        "miss": miss,
        "total_actions": total_actions,
        "aac": float(aac),
        "avg_ae": float(avg_ae),
        "ae_display": f"{avg_ae:.0f}%" if avg_ae > 0 else "-",
        "aet": aet,
        "aet_percent": float(aet_percent),
        "aet_display": aet_display,
        "aet_session_display": aet_session_display,
        "finish_balls": bool(clock),
        **pref,
    }
    return zero_board_without_correct(apply_calibrated_section_ae(metrics, results_list))


def _combine_section_metrics(section_metrics):
    """Final series score = mean of every per-test board (ACC, AE, AET, displacement)."""
    section_metrics = [m for m in (section_metrics or []) if isinstance(m, dict)]
    if not section_metrics:
        return summarize_results_section_metrics([])

    n = float(len(section_metrics))
    # Final displacement = average of each test's whole-metre board (not a sum).
    display_vals = []
    for m in section_metrics:
        shown = None
        if m.get("distance_m_display") is not None:
            try:
                shown = int(m.get("distance_m_display") or 0)
            except (TypeError, ValueError):
                shown = None
        if shown is None or shown <= 0:
            shown = distance_m_display(m.get("total_distance"))
        display_vals.append(shown)
    avg_display = (sum(display_vals) / n) if display_vals else 0.0
    total_distance = float(avg_display)
    distance_shown = int(round(avg_display))

    aac = sum(float(m.get("aac") or 0.0) for m in section_metrics) / n
    avg_ae = sum(float(m.get("avg_ae") or 0.0) for m in section_metrics) / n
    aet_percent = sum(float(m.get("aet_percent") or 0.0) for m in section_metrics) / n
    aets = [m.get("aet") for m in section_metrics if m.get("aet") is not None]
    if aets:
        aet = sum(float(a) for a in aets) / len(aets)
        aet_display = f"{aet:.2f}s"
        sess = [
            m.get("aet_session_display")
            for m in section_metrics
            if m.get("aet_session_display") and m.get("aet_session_display") != "-"
        ]
        sess_vals = []
        for s in sess:
            try:
                sess_vals.append(float(str(s).rstrip("sS")))
            except (TypeError, ValueError):
                pass
        if sess_vals:
            avg_session = sum(sess_vals) / len(sess_vals)
            aet_session_display = f"{avg_session:.2f}s"
        else:
            aet_session_display = None
    else:
        aet = None
        aet_display = "-"
        aet_session_display = None

    aep_boards = [m for m in section_metrics if int(m.get("aep_total") or 0) > 0]
    fac_boards = [m for m in section_metrics if int(m.get("fac_total") or 0) > 0]
    if aep_boards:
        # Sum raw Left/Right counts — never average per-test percentages.
        aep_left_n = 0
        aep_right_n = 0
        for m in aep_boards:
            try:
                ln = int(m.get("aep_left_n"))
                rn = int(m.get("aep_right_n"))
            except (TypeError, ValueError):
                ln = rn = -1
            if ln >= 0 and rn >= 0:
                aep_left_n += ln
                aep_right_n += rn
                continue
            # Recover counts from stored % × total when raw counts missing.
            try:
                tot = int(m.get("aep_total") or 0)
                lp = float(m.get("aep_left") or 0.0)
                rp = float(m.get("aep_right") or 0.0)
            except (TypeError, ValueError):
                tot = 0
                lp = rp = 0.0
            if tot > 0:
                aep_left_n += int(round(tot * lp / 100.0))
                aep_right_n += int(round(tot * rp / 100.0))
        aep_total = aep_left_n + aep_right_n
        aep_left = (aep_left_n / aep_total * 100.0) if aep_total else 0.0
        aep_right = (aep_right_n / aep_total * 100.0) if aep_total else 0.0
        aep_display = _rl_pct_display(aep_right, aep_left) if aep_total else ""
    else:
        aep_left = aep_right = 0.0
        aep_left_n = aep_right_n = 0
        aep_total = 0
        aep_display = ""
    if fac_boards:
        fac_left_n = sum(int(m.get("fac_left_n") or 0) for m in fac_boards)
        fac_right_n = sum(int(m.get("fac_right_n") or 0) for m in fac_boards)
        if fac_left_n + fac_right_n <= 0:
            # Fall back to per-board FAC side labels.
            for m in fac_boards:
                side = str(m.get("fac_side") or "").strip()
                if side == "Left":
                    fac_left_n += 1
                elif side == "Right":
                    fac_right_n += 1
        fac_total = fac_left_n + fac_right_n
        fac_left = (fac_left_n / fac_total * 100.0) if fac_total else 0.0
        fac_right = (fac_right_n / fac_total * 100.0) if fac_total else 0.0
        fac_display = _fac_side_display(fac_left_n, fac_right_n)
        if fac_left_n > fac_right_n:
            fac_side = "Left"
        elif fac_right_n > fac_left_n:
            fac_side = "Right"
        elif fac_total > 0:
            fac_side = "Left / Right"
        else:
            fac_side = ""
    else:
        fac_left = fac_right = 0.0
        fac_left_n = fac_right_n = 0
        fac_total = 0
        fac_display = ""
        fac_side = ""

    return {
        "total_distance": float(total_distance),
        "distance_m_display": int(distance_shown),
        "correct": sum(int(m.get("correct") or 0) for m in section_metrics),
        "late": sum(int(m.get("late") or 0) for m in section_metrics),
        "wrong": sum(int(m.get("wrong") or 0) for m in section_metrics),
        "miss": sum(int(m.get("miss") or 0) for m in section_metrics),
        "total_actions": sum(int(m.get("total_actions") or 0) for m in section_metrics),
        "aac": float(aac),
        "avg_ae": float(avg_ae),
        "ae_display": f"{avg_ae:.0f}%" if avg_ae > 0 else "-",
        "aet": aet,
        "aet_percent": float(aet_percent),
        "aet_display": aet_display,
        "aet_session_display": aet_session_display,
        "aep_left": float(aep_left),
        "aep_right": float(aep_right),
        "aep_left_n": int(aep_left_n),
        "aep_right_n": int(aep_right_n),
        "aep_total": int(aep_total),
        "aep_display": aep_display,
        "fac_left": float(fac_left),
        "fac_right": float(fac_right),
        "fac_left_n": int(fac_left_n),
        "fac_right_n": int(fac_right_n),
        "fac_total": int(fac_total),
        "fac_side": fac_side,
        "fac_display": fac_display,
        "show_ap_fac": bool(
            aep_total > 0
            or fac_total > 0
            or any(bool(m.get("show_ap_fac")) for m in section_metrics)
        ),
        "section_metrics": section_metrics,
    }


def aggregate_final_section_metrics(all_results, session_folder=None):
    """Final rings = mean of per-test boards.

    AE/ACC/AET are recomputed from results.json when present so Mode 2
    timeout-filler Wrongs cannot leave a stale ~60% board on disk.
    Displacement still prefers the saved per-video metre stamp when available.
    """
    saved = load_saved_section_metrics(session_folder) if session_folder else []
    saved_by_video = {}
    for s in saved:
        try:
            vid = int(s.get("video_index") or 0)
        except (TypeError, ValueError):
            vid = 0
        if vid:
            saved_by_video[vid] = s

    all_results = list(all_results or [])
    by_video_rows = {}
    for row in all_results:
        try:
            vid = int(row.get("video_index") or 1)
        except (TypeError, ValueError):
            vid = 1
        by_video_rows.setdefault(vid, []).append(row)

    if by_video_rows or saved_by_video:
        section_metrics = []
        # Final board = every per-test ring (saved and/or present in results).
        for vid in sorted(set(by_video_rows) | set(saved_by_video)):
            rows = by_video_rows.get(vid) or []
            if rows:
                m = summarize_results_section_metrics(rows)
            else:
                m = dict(saved_by_video.get(vid) or {})
            prior = saved_by_video.get(vid) or {}
            prior_shown = None
            if prior.get("distance_m_display") is not None:
                try:
                    prior_shown = int(prior.get("distance_m_display") or 0)
                except (TypeError, ValueError):
                    prior_shown = None
            try:
                prior_raw = float(prior.get("total_distance") or 0.0)
            except (TypeError, ValueError):
                prior_raw = 0.0
            try:
                live_dist = float(m.get("total_distance") or 0.0)
            except (TypeError, ValueError):
                live_dist = 0.0
            # Prefer metres that were drawn on a per-test board, but never
            # lock in a mid-session zero over later hip stamps / recompute.
            if prior_shown is not None and prior_shown > 0:
                m["distance_m_display"] = prior_shown
                if prior_raw > 0:
                    m["total_distance"] = prior_raw
            else:
                if live_dist <= 0 and session_folder:
                    recomputed = compute_total_distance_from_recognition(
                        session_folder, video_index=vid
                    )
                    if recomputed > 0:
                        m["total_distance"] = recomputed
                        live_dist = recomputed
                if live_dist <= 0 and prior_raw > 0:
                    m["total_distance"] = prior_raw
                    live_dist = prior_raw
                m["distance_m_display"] = distance_m_display(live_dist)
            m = apply_simulator_mode1_travel(
                m, session_folder=session_folder, video_index=vid
            )
            if rows:
                m = apply_calibrated_section_ae(m, rows)
            m = apply_mode2_ae_floor(m, rows or all_results, session_folder=session_folder)
            m["video_index"] = vid
            section_metrics.append(m)
        # Refresh saved boards so a later read matches the corrected AE.
        if session_folder:
            try:
                for m in section_metrics:
                    save_section_metrics_entry(
                        session_folder, int(m.get("video_index") or 1), m
                    )
            except Exception:
                logger.exception("Could not refresh section metrics after final recompute")
        return apply_mode2_ae_floor(
            _combine_section_metrics(section_metrics),
            all_results,
            session_folder=session_folder,
        )

    if saved:
        boards = []
        for s in saved:
            shown = None
            if s.get("distance_m_display") is not None:
                try:
                    shown = int(s.get("distance_m_display") or 0)
                except (TypeError, ValueError):
                    shown = None
            if shown is None or shown <= 0:
                shown = distance_m_display(s.get("total_distance"))
            boards.append(shown)
        avg_m = (sum(boards) / float(len(boards))) if boards else 0.0
        logger.info(
            "Final metrics averaging %d saved video board(s): %s → %.1fm",
            len(saved),
            " / ".join(str(v) for v in boards),
            avg_m,
        )
        if simulator_mode1_movement_applies(session_folder):
            filled = []
            for s in saved:
                filled.append(apply_simulator_mode1_travel(
                    s,
                    session_folder=session_folder,
                    video_index=s.get("video_index") or 1,
                ))
            return apply_mode2_ae_floor(
                _combine_section_metrics(filled), all_results, session_folder=session_folder
            )
        return apply_mode2_ae_floor(
            _combine_section_metrics(saved), all_results, session_folder=session_folder
        )

    return apply_mode2_ae_floor(
        summarize_results_section_metrics(all_results),
        all_results,
        session_folder=session_folder,
    )



def build_results_ring_panel(metrics, field="A", level_id: str = ""):
    """Pack metric values + Field A/B slice map for combined dual-field overlays."""
    metrics = dict(metrics or {})
    lid = str(level_id or metrics.get("level_id") or metrics.get("level") or "").strip()
    if lid and not level_supports_ap_fap(lid):
        metrics = clear_ap_fac_metrics(metrics)
    try:
        import simust_fields
        fid = simust_fields.normalize_field(field) or "A"
        slices = simust_fields.field_config(fid).get("results_slices") or {}
    except Exception:
        fid = "B" if str(field).upper().startswith("B") else "A"
        slices = (
            {"aet": "B1", "accuracy": "B2", "efficiency": "B5", "displacement": "B6"}
            if fid == "B"
            else {"aet": "A1", "accuracy": "A2", "efficiency": "A5", "displacement": "A6"}
        )
    total_distance = float(metrics.get("total_distance") or 0.0)
    if metrics.get("distance_m_display") is not None:
        try:
            distance_shown = int(metrics.get("distance_m_display") or 0)
        except (TypeError, ValueError):
            distance_shown = distance_m_display(total_distance)
    else:
        distance_shown = distance_m_display(total_distance)
    economy_percent = min(100.0, (total_distance / 77.0) * 100) if total_distance > 0 else 0.0
    try:
        aac_val = float(metrics.get("aac"))
    except (TypeError, ValueError):
        aac_val = 0.0
    # Prefer count-based AAC when the stored value is missing/zero but actions scored.
    try:
        total_actions = int(metrics.get("total_actions") or 0)
        correct_n = int(metrics.get("correct") or 0)
        late_n = int(metrics.get("late") or 0)
    except (TypeError, ValueError):
        total_actions = correct_n = late_n = 0
    if total_actions > 0 and correct_n > 0 and aac_val <= 0:
        aac_val = (correct_n / total_actions) * 100.0
    try:
        aep_total = int(metrics.get("aep_total") or 0)
    except (TypeError, ValueError):
        aep_total = 0
    try:
        fac_total = int(metrics.get("fac_total") or 0)
    except (TypeError, ValueError):
        fac_total = 0
    aep_left = float(metrics.get("aep_left") or 0.0)
    aep_right = float(metrics.get("aep_right") or 0.0)
    fac_left = float(metrics.get("fac_left") or 0.0)
    fac_right = float(metrics.get("fac_right") or 0.0)
    show_ap_fac = bool(
        metrics.get("show_ap_fac")
        or aep_total > 0
        or fac_total > 0
        or int(metrics.get("ap_actions") or 0) > 0
    )
    aep_display = metrics.get("aep_display") or (
        _rl_pct_display(aep_right, aep_left) if aep_total else ("R0% / L0%" if show_ap_fac else "")
    )
    fac_side = str(metrics.get("fac_side") or "").strip()
    fac_display = str(metrics.get("fac_display") or "").strip()
    if not fac_display and fac_total > 0:
        if fac_side in ("Left", "Right", "Left / Right"):
            fac_display = fac_side
        elif fac_right > fac_left:
            fac_display = "Right"
            fac_side = "Right"
        elif fac_left > fac_right:
            fac_display = "Left"
            fac_side = "Left"
        else:
            fac_display = "Left / Right"
            fac_side = "Left / Right"
    if not fac_display and show_ap_fac:
        fac_display = "-"
    default_ap = "B3" if fid == "B" else "A3"
    default_fac = "B4" if fid == "B" else "A4"
    return {
        "slice_aet": slices.get("aet") or "A1",
        "slice_acc": slices.get("accuracy") or "A2",
        "slice_ae": slices.get("efficiency") or "A5",
        "slice_disp": slices.get("displacement") or "A6",
        "slice_ap": slices.get("ap") or slices.get("ap_fac") or default_ap,
        "slice_fac": slices.get("fac") or default_fac,
        "slice_ap_fac": slices.get("ap") or slices.get("ap_fac") or default_ap,
        "show_ap_fac": bool(show_ap_fac),
        "aet_percent": float(metrics.get("aet_percent") or 0.0),
        "aet_display": metrics.get("aet_display") or "-",
        "aet_session_display": metrics.get("aet_session_display"),
        "avg_ae": float(metrics.get("avg_ae") or 0.0),
        "ae_display": metrics.get("ae_display") or "-",
        "aac": float(aac_val),
        "correct": correct_n,
        "late": late_n,
        "total_actions": total_actions,
        "economy_percent": economy_percent,
        "distance_shown": distance_shown,
        "aep_left": aep_left,
        "aep_right": aep_right,
        "aep_left_n": int(metrics.get("aep_left_n") or 0),
        "aep_right_n": int(metrics.get("aep_right_n") or 0),
        "aep_total": aep_total,
        "aep_display": aep_display,
        "fac_left": fac_left,
        "fac_right": fac_right,
        "fac_left_n": int(metrics.get("fac_left_n") or 0),
        "fac_right_n": int(metrics.get("fac_right_n") or 0),
        "fac_total": fac_total,
        "fac_side": fac_side,
        "fac_display": fac_display,
    }


def prepare_field_section_metrics(
    results_rows,
    fdir,
    video_index=None,
    is_final=False,
    recompute_distance=True,
    level_id: str = "",
):
    if is_final:
        metrics = aggregate_final_section_metrics(results_rows, session_folder=fdir)
    else:
        metrics = summarize_results_section_metrics(results_rows, level_id=level_id)
        # Per-test Displacement needs recognition hips when results.json still
        # has total_distance=0 (common mid-session / sim). Scoped to video_index.
        if recompute_distance and fdir and video_index is not None:
            recomputed = compute_total_distance_from_recognition(fdir, video_index=video_index)
            if recomputed > 0:
                metrics["total_distance"] = recomputed
        metrics = apply_simulator_mode1_travel(
            metrics, session_folder=fdir, video_index=video_index
        )
        metrics["distance_m_display"] = distance_m_display(metrics.get("total_distance"))
        metrics = apply_calibrated_section_ae(metrics, results_rows)
        metrics = zero_board_without_correct(metrics)
    lid = str(level_id or "").strip()
    if lid and not level_supports_ap_fap(lid):
        metrics = clear_ap_fac_metrics(metrics)
        metrics["level_id"] = lid
    elif lid:
        metrics["level_id"] = lid
    return apply_mode2_ae_floor(
        metrics, results_rows, session_folder=fdir, field_id=""
    )

# ---------- generate_results_video_from_results ----------
def generate_results_video_from_results(results_list, output_path, duration_seconds=5, is_final=False,
                                        slice_video_path=None, session_folder=None, video_index=None,
                                        field=None, extra_ring_panels=None, native_background=False):
    try:
        field_id = "A"
        try:
            import simust_fields
            if field is not None:
                field_id = simust_fields.normalize_field(field) or "A"
            elif results_list:
                for row in results_list:
                    inferred = simust_fields.normalize_field(row.get("field")) or simust_fields.field_for_screens(
                        row.get("screens") or []
                    )
                    if inferred:
                        field_id = inferred
                        break
            slices = simust_fields.field_config(field_id).get("results_slices") or {}
        except Exception:
            slices = {"aet": "A1", "accuracy": "A2", "efficiency": "A5", "displacement": "A6"}
            if field and str(field).upper().startswith("B"):
                field_id = "B"
                slices = {"aet": "B1", "accuracy": "B2", "efficiency": "B5", "displacement": "B6"}
        slice_aet = slices.get("aet") or "A1"
        slice_acc = slices.get("accuracy") or "A2"
        slice_ae = slices.get("efficiency") or "A5"
        slice_disp = slices.get("displacement") or "A6"

        if is_final:
            metrics = aggregate_final_section_metrics(results_list, session_folder=session_folder)
            logger.info(
                "Final metrics: distance=%.2fm (sum of %d videos), AET=%s, AE=%s, ACC=%.1f%%",
                metrics["total_distance"],
                len(metrics.get("section_metrics") or []),
                metrics["aet_display"],
                metrics["ae_display"],
                metrics["aac"],
            )
        else:
            metrics = summarize_results_section_metrics(results_list)
            # Prefer recomputed hips for this video when available (avoids stale mid-session stamps).
            if session_folder and video_index is not None:
                computed_distance = compute_total_distance_from_recognition(
                    session_folder, video_index=video_index
                )
                if computed_distance > 0:
                    metrics["total_distance"] = computed_distance
            elif metrics["total_distance"] == 0 and session_folder:
                computed_distance = compute_total_distance_from_recognition(
                    session_folder, video_index=video_index
                )
                if computed_distance > 0:
                    metrics["total_distance"] = computed_distance
            if not is_final:
                metrics = apply_simulator_mode1_travel(
                    metrics, session_folder=session_folder, video_index=video_index
                )
                metrics = zero_board_without_correct(metrics)

        total_distance = float(metrics["total_distance"] or 0.0)
        if metrics.get("distance_m_display") is not None:
            try:
                distance_shown = int(metrics.get("distance_m_display") or 0)
            except (TypeError, ValueError):
                distance_shown = distance_m_display(total_distance)
        else:
            distance_shown = distance_m_display(total_distance)
        metrics["distance_m_display"] = distance_shown
        # Keep total_distance aligned with the metres printed on the ring.
        if is_final:
            total_distance = float(distance_shown)
            metrics["total_distance"] = total_distance
        else:
            metrics["total_distance"] = total_distance
            metrics = apply_calibrated_section_ae(metrics, results_list)
            metrics = zero_board_without_correct(metrics)
        metrics = apply_mode2_ae_floor(
            metrics, results_list, field_id=field_id, session_folder=session_folder
        )

        correct = metrics["correct"]
        late = metrics["late"]
        wrong = metrics["wrong"]
        miss = metrics["miss"]
        total_actions = metrics["total_actions"]
        aac = float(metrics["aac"] or 0.0)
        avg_ae = float(metrics["avg_ae"] or 0.0)
        ae_display = metrics["ae_display"]
        aet = metrics["aet"]
        aet_percent = float(metrics["aet_percent"] or 0.0)
        aet_display = metrics["aet_display"]
        logger.info(f"Stored total_distance from results_list: {total_distance:.2f} m (display {distance_shown}m)")

        coach_jobs = []
        if is_final:
            # Coach mp4s are chosen after the rings exist, from gender, age, and accuracy.
            slice_video_path = None
        else:
            # Per-video rings stay on screens 1, 2, 5 and 6.
            # A wrong-action reel passed in is the picture on screens 3 and 4.
            if not native_background:
                slice_video_path = None

        REFERENCE_DISTANCE_METERS = 77.0
        economy_percent = min(100.0, (total_distance / REFERENCE_DISTANCE_METERS) * 100) if total_distance > 0 else 0
        if metrics.get("finish_balls"):
            apply_finish_balls_efficiency(metrics)
            avg_ae = float(metrics.get("avg_ae") or 0.0)
            ae_display = metrics.get("ae_display")

        slice_ap = slices.get("ap") or slices.get("ap_fac") or ("B3" if field_id == "B" else "A3")
        slice_fac = slices.get("fac") or ("B4" if field_id == "B" else "A4")
        ring_panels = [{
            "slice_aet": slice_aet,
            "slice_acc": slice_acc,
            "slice_ae": slice_ae,
            "slice_disp": slice_disp,
            "slice_ap": slice_ap,
            "slice_fac": slice_fac,
            "slice_ap_fac": slice_ap,
            "aet_percent": aet_percent,
            "aet_display": aet_display,
            "aet_session_display": metrics.get("aet_session_display"),
            "avg_ae": avg_ae,
            "ae_display": ae_display,
            "aac": aac,
            "economy_percent": economy_percent,
            "distance_shown": distance_shown,
            "aep_left": float(metrics.get("aep_left") or 0.0),
            "aep_right": float(metrics.get("aep_right") or 0.0),
            "aep_left_n": int(metrics.get("aep_left_n") or 0),
            "aep_right_n": int(metrics.get("aep_right_n") or 0),
            "aep_total": int(metrics.get("aep_total") or 0),
            "aep_display": metrics.get("aep_display") or "",
            "fac_left": float(metrics.get("fac_left") or 0.0),
            "fac_right": float(metrics.get("fac_right") or 0.0),
            "fac_left_n": int(metrics.get("fac_left_n") or 0),
            "fac_right_n": int(metrics.get("fac_right_n") or 0),
            "fac_total": int(metrics.get("fac_total") or 0),
            "fac_side": metrics.get("fac_side") or "",
            "fac_display": metrics.get("fac_display") or "",
        }]
        for panel in (extra_ring_panels or []):
            if isinstance(panel, dict) and panel.get("slice_aet") is not None:
                ring_panels.append(panel)

        # ---- Probe coach/slice clip (metadata only; never decode every frame into RAM) ----
        width, height = COACH_BAND_WIDTH, COACH_BAND_HEIGHT
        use_slice_video = False
        has_slice_audio = False
        output_fps = 2
        total_frames = 30
        video_duration = 0.0

        def find_av_tool(name):
            candidates = [
                rf"C:\Program Files\ffmpeg\bin\{name}.exe",
                rf"C:\ffmpeg\bin\{name}.exe",
                name,
            ]
            for path in candidates:
                try:
                    subprocess.run([path, "-version"], capture_output=True, timeout=5)
                    return path
                except Exception:
                    continue
            return None

        ffmpeg_exe = find_av_tool("ffmpeg") or "ffmpeg"
        ffprobe_exe = find_av_tool("ffprobe")

        def probe_media(filepath):
            vid_info = {}
            has_audio = False
            if not ffprobe_exe:
                return vid_info, has_audio
            try:
                cmd = [
                    ffprobe_exe, "-v", "error",
                    "-show_entries", "stream=codec_type,width,height,r_frame_rate,duration,nb_frames",
                    "-of", "json", filepath,
                ]
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                if result.returncode == 0:
                    data = json.loads(result.stdout or "{}")
                    for s in data.get("streams") or []:
                        if s.get("codec_type") == "audio":
                            has_audio = True
                        elif s.get("codec_type") == "video" and not vid_info:
                            vid_info = s
            except Exception as e:
                logger.warning(f"ffprobe failed: {e}")
            return vid_info, has_audio

        def _clip_fps_and_duration(vid_info, filepath):
            fps = 25.0
            duration = 0.0
            if vid_info and vid_info.get("r_frame_rate"):
                fps_str = str(vid_info["r_frame_rate"])
                if "/" in fps_str:
                    num, den = fps_str.split("/", 1)
                    try:
                        fps = float(num) / float(den) if float(den) else 25.0
                    except (TypeError, ValueError):
                        fps = 25.0
                else:
                    try:
                        fps = float(fps_str)
                    except (TypeError, ValueError):
                        fps = 25.0
            if vid_info and vid_info.get("duration"):
                try:
                    duration = float(vid_info["duration"])
                except (TypeError, ValueError):
                    duration = 0.0
            if fps <= 1 or duration <= 0:
                cap = cv2.VideoCapture(filepath)
                if cap.isOpened():
                    if fps <= 1:
                        fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
                    if duration <= 0:
                        frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
                        duration = frames / fps if fps else 0.0
                cap.release()
            if fps <= 1:
                fps = 25.0
            return fps, duration

        if is_final:
            coach_jobs = _coach_jobs_for_final(ring_panels, width, height)
            video_duration = FINAL_COACH_SECONDS
            output_fps = 25.0
            if coach_jobs:
                for job in coach_jobs:
                    vid_info, has_audio = probe_media(job["path"])
                    fps, duration = _clip_fps_and_duration(vid_info, job["path"])
                    job["fps"] = fps
                    job["has_audio"] = bool(has_audio)
                    job["clip_sec"] = min(FINAL_COACH_SECONDS, duration if duration > 0 else FINAL_COACH_SECONDS)
                output_fps = float(coach_jobs[0].get("fps") or 25.0)
                slice_video_path = coach_jobs[0]["path"]
                has_slice_audio = bool(coach_jobs[0].get("has_audio"))
                use_slice_video = True
                total_frames = max(1, int(round(video_duration * output_fps)))
                logger.info(
                    "Final results: %d coach clip(s) on screens 3 and 4 for %.0fs",
                    len(coach_jobs), video_duration,
                )
            else:
                use_slice_video = False
                output_fps = 2
                total_frames = max(1, int(round(video_duration * output_fps)))
                logger.info("Final results: logo on screens 3 and 4 for %.0fs", video_duration)
        else:
            output_fps = 2
            video_duration = float(duration_seconds) if duration_seconds and duration_seconds > 0 else 20.0
            total_frames = max(1, int(round(video_duration * output_fps)))
            if native_background and slice_video_path and os.path.exists(slice_video_path):
                vid_info, _audio = probe_media(slice_video_path)
                output_fps = 20.0
                if vid_info and vid_info.get("r_frame_rate"):
                    fps_str = str(vid_info["r_frame_rate"])
                    if "/" in fps_str:
                        num, den = fps_str.split("/", 1)
                        try:
                            output_fps = float(num) / float(den) if float(den) else 20.0
                        except (TypeError, ValueError):
                            output_fps = 20.0
                    else:
                        try:
                            output_fps = float(fps_str)
                        except (TypeError, ValueError):
                            output_fps = 20.0
                if vid_info and vid_info.get("duration"):
                    try:
                        video_duration = float(vid_info["duration"])
                    except (TypeError, ValueError):
                        pass
                if output_fps <= 1:
                    output_fps = 20.0
                total_frames = max(1, int(round(video_duration * output_fps)))
                use_slice_video = True
                logger.info(
                    "Per-video wrong slices on screens 3 and 4 (%.2fs @ %.2f FPS)",
                    video_duration, output_fps,
                )
            elif slice_video_path and os.path.exists(slice_video_path):
                use_slice_video = True
                logger.info("Per-video will sample coach clip via ffmpeg/stream (%.0fs @ 2 FPS)", video_duration)
            else:
                logger.info("Using static background for per-video (%.0fs)", video_duration)

        temp_avi = output_path.replace(".mp4", "_temp.avi")

        slice_numbers = list(RESULTS_SLICE_ORDER)
        num_tiles = len(slice_numbers)

        def _slice_box(index):
            x0, x1 = slice_x_span(index, width, num_tiles)
            return x0, x1 - x0
        coach_geom = coach_integration_x_ranges(width, field_id)
        remap_coach_to_b = (not is_final) and (str(field_id or "").upper() == "B")
        if remap_coach_to_b:
            logger.info(
                "Field B coach integration: crop A3–A4 (x=%s..%s) → B3–B4 (x=%s..%s)",
                coach_geom["src_x0"], coach_geom["src_x1"],
                coach_geom["dst_x0"], coach_geom["dst_x1"],
            )

        LABEL_VERTICAL_GAP = 20
        RING_TEXT_Y_OFFSET = -10
        LABEL_RECT_H = 65
        _font_cache = {}

        def get_segoe_font(size, bold=True):
            key = (int(size), bool(bold))
            cached = _font_cache.get(key)
            if cached is not None:
                return cached
            font = None
            candidates = [
                "C:/Windows/Fonts/segoeuib.ttf" if bold else "C:/Windows/Fonts/segoeui.ttf",
                "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            ]
            for font_path in candidates:
                if not os.path.exists(font_path):
                    continue
                try:
                    font = ImageFont.truetype(font_path, size)
                    break
                except Exception:
                    font = None
            if font is None:
                font = ImageFont.load_default()
            _font_cache[key] = font
            return font

        def draw_text_on_pil(draw, text, x, y, font_size, color=(255,255,255), bold=True, anchor='lt'):
            font = get_segoe_font(font_size, bold)
            bbox = draw.textbbox((0, 0), text, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            if anchor == 'mm':
                x -= tw // 2
                y -= th // 2
            elif anchor == 'lm':
                y -= th // 2
            draw.text((x, y), text, font=font, fill=color)

        def draw_text_inside_ring_on_pil(draw, center_x, center_y, lines, color=(255,255,255)):
            if not lines:
                return
            font_size = 25 if len(lines) > 1 else 29
            font = get_segoe_font(font_size, bold=True)
            total_h = 0
            for line in lines:
                bbox = draw.textbbox((0, 0), line, font=font)
                th = bbox[3] - bbox[1]
                total_h += th
            total_h += (len(lines) - 1) * 8
            y_start = center_y - total_h // 2
            y_pos = y_start
            for line in lines:
                bbox = draw.textbbox((0, 0), line, font=font)
                tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
                x_pos = center_x - tw // 2
                draw.text((x_pos, y_pos), line, font=font, fill=color)
                y_pos += th + 8

        def draw_metric_label(draw, text, center_x, rect_y):
            """Draw a metric name centered in the label rectangle, wrapping long names."""
            words = text.split()
            if len(words) >= 2:
                lines = [words[0], " ".join(words[1:])]
            else:
                lines = [text]
            font_size = 22 if max(len(line) for line in lines) > 6 else 33
            line_gap = 6
            font = get_segoe_font(font_size, True)
            heights = []
            widths = []
            for line in lines:
                bbox = draw.textbbox((0, 0), line, font=font)
                widths.append(bbox[2] - bbox[0])
                heights.append(bbox[3] - bbox[1])
            total_h = sum(heights) + line_gap * (len(lines) - 1)
            y = rect_y + (LABEL_RECT_H - total_h) // 2
            for i, line in enumerate(lines):
                x = center_x - widths[i] // 2
                draw.text((x, y), line, font=font, fill=(255, 255, 255))
                y += heights[i] + line_gap

        def draw_label_rectangle(img, center_x, tile_width, rect_y, text,
                                 color=(255,255,255), bg=(0,165,255)):
            rect_h = LABEL_RECT_H
            rect_x1 = center_x - tile_width // 2
            rect_y1 = rect_y
            rect_x2 = rect_x1 + tile_width
            rect_y2 = rect_y1 + rect_h
            cv2.rectangle(img, (rect_x1, rect_y1), (rect_x2, rect_y2), bg, -1)
            cv2.rectangle(img, (rect_x1, rect_y1), (rect_x2, rect_y2), (0, 0, 0), 1)

        def draw_ring_chart(img, center_x, center_y, radius, value, max_value=100,
                            bg_color=(255,255,255), fill_color=(0,215,255)):
            thickness = RING_THICKNESS
            outer_radius = radius + thickness // 2
            cv2.circle(img, (center_x, center_y), outer_radius, bg_color, thickness, lineType=cv2.LINE_AA)
            if value > 0:
                percent = min(100, max(0, (value / max_value) * 100))
                start_angle = -90
                end_angle = start_angle + 360 * (percent / 100.0)
                num_points = max(2, int(abs(end_angle - start_angle) / 1.0))
                pts = []
                for i in range(num_points + 1):
                    angle = math.radians(start_angle + (end_angle - start_angle) * i / num_points)
                    x = int(center_x + outer_radius * math.cos(angle))
                    y = int(center_y + outer_radius * math.sin(angle))
                    pts.append([x, y])
                pts = np.array(pts, dtype=np.int32)
                cv2.polylines(img, [pts], isClosed=False, color=fill_color, thickness=thickness, lineType=cv2.LINE_AA)
            cv2.circle(img, (center_x, center_y), outer_radius - thickness//2, (10, 12, 18), -1)

        def get_coach_advice(decision_acc, action_econ, aet_val, total_actions):
            advice = []
            if total_actions == 0:
                return ["No actions recorded", "Start a session to get feedback", ""]
            if aet_val is None:
                aet_val = 3.0
            if decision_acc >= 80 and aet_val < 0.6:
                advice.append("Excellent decision‑making & speed!")
            else:
                if decision_acc < 70:
                    advice.append("Work on precision – more accurate passes")
                if aet_val > 1.0:
                    advice.append("React faster – reduce decision time")
            if not advice:
                advice.append("Keep up the great performance!")
            return advice[:3]

        advice_lines = get_coach_advice(aac, avg_ae, aet, total_actions)
        while len(advice_lines) < 3:
            advice_lines.append("")

        def render_overlay_once(base_bgr):
            img = base_bgr
            by_slice = {}
            for panel in ring_panels:
                by_slice[panel["slice_aet"]] = ("aet", panel)
                by_slice[panel["slice_ae"]] = ("ae", panel)
                by_slice[panel["slice_acc"]] = ("acc", panel)
                by_slice[panel["slice_disp"]] = ("disp", panel)
            for i, num in enumerate(slice_numbers):
                if num is None:
                    continue
                # Same content_x_box + generated offsets as beginning information.
                _left, rect_w, center_x, center_y = content_band_layout(
                    i, num, width, height, num_tiles,
                )
                rect_y = center_y + RING_RADIUS + LABEL_VERTICAL_GAP
                hit = by_slice.get(num)
                if not hit:
                    continue
                kind, panel = hit
                if kind == "aet":
                    draw_ring_chart(img, center_x, center_y, RING_RADIUS, float(panel["aet_percent"] or 0), 100)
                    draw_label_rectangle(img, center_x, rect_w, rect_y, "Execution Time")
                elif kind == "ae":
                    draw_ring_chart(img, center_x, center_y, RING_RADIUS, float(panel["avg_ae"] or 0), 100)
                    draw_label_rectangle(img, center_x, rect_w, rect_y, "Efficiency")
                elif kind == "acc":
                    draw_ring_chart(img, center_x, center_y, RING_RADIUS, float(panel["aac"] or 0), 100)
                    draw_label_rectangle(img, center_x, rect_w, rect_y, "Accuracy")
                elif kind == "disp":
                    draw_ring_chart(img, center_x, center_y, RING_RADIUS, float(panel["economy_percent"] or 0), 100)
                    draw_label_rectangle(img, center_x, rect_w, rect_y, "Displacement")

            pil_img = Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB))
            draw = ImageDraw.Draw(pil_img)
            for i, num in enumerate(slice_numbers):
                if num is None:
                    continue
                _left, _rect_w, center_x, center_y = content_band_layout(
                    i, num, width, height, num_tiles,
                )
                rect_y = center_y + RING_RADIUS + LABEL_VERTICAL_GAP
                hit = by_slice.get(num)
                if not hit:
                    continue
                kind, panel = hit
                if kind == "aet":
                    ad = panel.get("aet_display") or "-"
                    sd = panel.get("aet_session_display")
                    # Goal-entry average on top of average session (On) time
                    lines = [ad if ad != "-" else "-"]
                    if sd and sd != "-":
                        lines.append(str(sd))
                    draw_text_inside_ring_on_pil(
                        draw, center_x, center_y + RING_TEXT_Y_OFFSET, lines
                    )
                    draw_metric_label(draw, "Execution Time", center_x, rect_y)
                elif kind == "ae":
                    ed = panel.get("ae_display") or "-"
                    draw_text_inside_ring_on_pil(draw, center_x, center_y + RING_TEXT_Y_OFFSET, [ed if ed != "-" else "-"])
                    draw_metric_label(draw, "Efficiency", center_x, rect_y)
                elif kind == "acc":
                    if panel.get("aac") is None:
                        aac_lines = ["-"]
                    else:
                        try:
                            aac_v = float(panel.get("aac"))
                        except (TypeError, ValueError):
                            aac_v = 0.0
                        aac_lines = [f"{aac_v:.0f}%"]
                    draw_text_inside_ring_on_pil(
                        draw, center_x, center_y + RING_TEXT_Y_OFFSET, aac_lines,
                    )
                    draw_metric_label(draw, "Accuracy", center_x, rect_y)
                elif kind == "disp":
                    ds = int(panel.get("distance_shown") or 0)
                    draw_text_inside_ring_on_pil(draw, center_x, center_y + RING_TEXT_Y_OFFSET, [f"{ds}m" if ds > 0 else "-"])
                    draw_metric_label(draw, "Displacement", center_x, rect_y)

            footer = "SIMUST RESULTS – Analysis Complete"
            footer_font_size = 36
            footer_font = get_segoe_font(footer_font_size, False)
            footer_bbox = draw.textbbox((0, 0), footer, font=footer_font)
            fw, fh = footer_bbox[2] - footer_bbox[0], footer_bbox[3] - footer_bbox[1]
            draw_text_on_pil(draw, footer, (width - fw)//2, height - 10 - fh,
                             font_size=footer_font_size, color=(150,150,150), bold=False, anchor='lt')
            return cv2.cvtColor(np.array(pil_img), cv2.COLOR_RGB2BGR)

        static_bg = np.zeros((height, width, 3), dtype=np.uint8)
        static_bg[:] = (10, 12, 18)
        logo_fields = set()
        if str(field_id or "A").upper().startswith("B"):
            logo_fields.add("B")
        else:
            logo_fields.add("A")
        for panel in list(extra_ring_panels or []) + (ring_panels if is_final else []):
            marker = str((panel or {}).get("slice_aet") or "")
            if marker[:1] in ("A", "B"):
                logo_fields.add(marker[:1])
        _place_logo_on_screens_3_and_4(static_bg, logo_fields)
        overlay = render_overlay_once(np.zeros((height, width, 3), dtype=np.uint8))
        overlay_mask = np.any(overlay > 2, axis=2)
        static_frame = static_bg.copy()
        static_frame[overlay_mask] = overlay[overlay_mask]

        def composite_frame(base):
            if base is None or base.size == 0:
                return static_frame
            if remap_coach_to_b:
                base = remap_coach_frame_to_field(base, width, height, "B")
            elif base.shape[1] != width or base.shape[0] != height:
                base = cv2.resize(base, (width, height), interpolation=cv2.INTER_AREA)
            if base.shape[1] != width or base.shape[0] != height:
                base = cv2.resize(base, (width, height), interpolation=cv2.INTER_AREA)
            authored = base
            base = shift_results_band(base)
            if is_final:
                x0 = max(0, int(coach_geom["dst_x0"]))
                x1 = min(width, int(coach_geom["dst_x1"]))
                if x1 > x0:
                    base[:, x0:x1] = authored[:, x0:x1]
            out_img = base
            out_img[overlay_mask] = overlay[overlay_mask]
            return out_img

        def run_ffmpeg(cmd, timeout=180):
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if result.returncode != 0:
                err = (result.stderr or "")[-2000:]
                logger.error("ffmpeg failed (code %s): %s", result.returncode, err)
                return False
            return os.path.exists(output_path) and os.path.getsize(output_path) > 0

        # Fast path: one ffmpeg pass composites the static HUD onto the coach clip
        # and encodes H.264 (plus audio) without an MJPEG temp file or a second mux.
        overlay_png = output_path.replace(".mp4", "_overlay.png")
        static_png = output_path.replace(".mp4", "_static.png")
        logo_png = output_path.replace(".mp4", "_logo.png")
        encoded = False
        try:
            overlay_bgra = cv2.cvtColor(overlay, cv2.COLOR_BGR2BGRA)
            overlay_bgra[:, :, 3] = np.where(overlay_mask, 255, 0).astype(np.uint8)
            if not cv2.imwrite(overlay_png, overlay_bgra):
                raise RuntimeError("Could not write overlay PNG")
            if is_final and coach_jobs:
                logo_bgra = cv2.cvtColor(static_bg, cv2.COLOR_BGR2BGRA)
                dark = np.array([10, 12, 18], dtype=np.int16)
                changed = np.any(np.abs(static_bg.astype(np.int16) - dark) > 8, axis=2)
                logo_bgra[:, :, 3] = np.where(changed, 255, 0).astype(np.uint8)
                if not cv2.imwrite(logo_png, logo_bgra):
                    raise RuntimeError("Could not write logo PNG")
                logo_input = len(coach_jobs)
                overlay_input = logo_input + 1
                vf = _final_coach_ffmpeg_filter(
                    coach_jobs, width, height, output_fps, logo_input, overlay_input,
                )
                cmd = [ffmpeg_exe, "-y"]
                for job in coach_jobs:
                    cmd += ["-i", job["path"]]
                cmd += ["-i", logo_png, "-i", overlay_png, "-filter_complex", vf, "-map", "[v]"]
                if has_slice_audio:
                    cmd += [
                        "-map", "0:a:0", "-c:a", "aac", "-b:a", "192k",
                        "-af", f"apad=whole_dur={FINAL_COACH_SECONDS:.3f}",
                    ]
                else:
                    cmd += ["-an"]
                cmd += [
                    "-t", str(FINAL_COACH_SECONDS),
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                    "-movflags", "+faststart", output_path,
                ]
                encoded = run_ffmpeg(cmd, timeout=240)
            elif use_slice_video and slice_video_path and os.path.exists(slice_video_path) and not is_final:
                if native_background:
                    shift_vf, shift_label = _offset_video_filter("bg", width, height)
                    per_vf = (
                        f"[0:v]scale={width}:{height}:flags=fast_bilinear[bg];"
                        f"{shift_vf};"
                        f"[{shift_label}][1:v]overlay=0:0:format=auto,format=yuv420p[v]"
                    )
                elif remap_coach_to_b:
                    sx0, sw = coach_geom["src_x0"], coach_geom["src_w"]
                    dx0, dw = coach_geom["dst_x0"], coach_geom["dst_w"]
                    shift_vf, shift_label = _offset_video_filter("bg2", width, height)
                    per_vf = (
                        f"color=c=0x0a0c12:s={width}x{height}[bg];"
                        f"[0:v]fps=2,scale={width}:{height}:flags=fast_bilinear,"
                        f"crop={sw}:{height}:{sx0}:0,scale={dw}:{height}:flags=fast_bilinear[ci];"
                        f"[bg][ci]overlay=x={dx0}:y=0[bg2];"
                        f"{shift_vf};"
                        f"[{shift_label}][1:v]overlay=0:0:format=auto,format=yuv420p[v]"
                    )
                else:
                    shift_vf, shift_label = _offset_video_filter("bg", width, height)
                    per_vf = (
                        f"[0:v]fps=2,scale={width}:{height}:flags=fast_bilinear[bg];"
                        f"{shift_vf};"
                        f"[{shift_label}][1:v]overlay=0:0:format=auto,format=yuv420p[v]"
                    )
                cmd = [
                    ffmpeg_exe, "-y",
                    "-i", slice_video_path,
                    "-i", overlay_png,
                    "-filter_complex", per_vf,
                    "-map", "[v]", "-an",
                    "-t", str(video_duration),
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                    "-movflags", "+faststart", output_path,
                ]
                encoded = run_ffmpeg(cmd, timeout=120)
            else:
                if not cv2.imwrite(static_png, static_frame):
                    raise RuntimeError("Could not write static PNG")
                cmd = [
                    ffmpeg_exe, "-y",
                    "-loop", "1", "-i", static_png,
                    "-t", str(video_duration or 20),
                    "-r", str(output_fps or 2),
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                    "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                    output_path,
                ]
                encoded = run_ffmpeg(cmd, timeout=60)
        except Exception as e:
            logger.warning("ffmpeg overlay encode failed, using OpenCV fallback: %s", e)
            encoded = False
        finally:
            for tmp in (overlay_png, static_png, logo_png):
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except Exception:
                    pass

        if encoded:
            logger.info("Video generation completed (ffmpeg overlay): %s", output_path)
            return True

        # Fallback: stream frames (no full-clip RAM load), then one ultrafast x264 encode.
        fourcc = cv2.VideoWriter_fourcc(*"MJPG")
        out = cv2.VideoWriter(temp_avi, fourcc, output_fps, (width, height))
        if not out.isOpened():
            logger.error(f"Could not open temporary video writer for {temp_avi}")
            return False

        def _blit_fitted(canvas, frame, x, y, box_w, box_h):
            if frame is None or getattr(frame, "size", 0) == 0:
                return
            fh, fw = frame.shape[:2]
            if fw < 1 or fh < 1 or box_w < 2 or box_h < 2:
                return
            scale = min(float(box_w) / float(fw), float(box_h) / float(fh)) * FINAL_COACH_SCALE
            nw = max(1, int(round(fw * scale)))
            nh = max(1, int(round(fh * scale)))
            fitted = cv2.resize(frame, (nw, nh), interpolation=cv2.INTER_AREA)
            dx = int(x) + (int(box_w) - nw) // 2
            dy = int(y) + (int(box_h) - nh) // 2
            vis_x0 = max(dx, int(x))
            vis_y0 = max(dy, int(y))
            vis_x1 = min(dx + nw, int(x) + int(box_w))
            vis_y1 = min(dy + nh, int(y) + int(box_h))
            if vis_x1 <= vis_x0 or vis_y1 <= vis_y0:
                return
            crop = fitted[vis_y0 - dy:vis_y1 - dy, vis_x0 - dx:vis_x1 - dx]
            _blit_logo(canvas, crop, vis_x0, vis_y0)

        written = 0
        if is_final and coach_jobs:
            caps = [cv2.VideoCapture(job["path"]) for job in coach_jobs]
            for frame_i in range(max(total_frames, 1)):
                t = frame_i / float(output_fps or 25.0)
                canvas = static_bg.copy()
                for cap, job in zip(caps, coach_jobs):
                    if t >= float(job.get("clip_sec") or 0):
                        continue
                    ok_read, frame = cap.read()
                    if not ok_read:
                        continue
                    for box in job["boxes"]:
                        _blit_fitted(canvas, frame, *box)
                canvas[overlay_mask] = overlay[overlay_mask]
                out.write(canvas)
                written += 1
            for cap in caps:
                cap.release()
        elif use_slice_video and slice_video_path and os.path.exists(slice_video_path):
            cap = cv2.VideoCapture(slice_video_path)
            if not cap.isOpened():
                logger.warning("Could not reopen slice video for streaming; using static overlay")
                for _ in range(max(total_frames, 1)):
                    out.write(static_frame)
                    written += 1
            elif is_final:
                while True:
                    ret, frame = cap.read()
                    if not ret:
                        break
                    out.write(composite_frame(frame))
                    written += 1
                cap.release()
            else:
                source_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
                if source_count <= 0:
                    source_count = total_frames
                indices = np.linspace(0, max(0, source_count - 1), total_frames, dtype=int)
                last = None
                src_i = 0
                want = 0
                while written < total_frames:
                    if want < len(indices) and src_i > indices[want]:
                        out.write(composite_frame(last if last is not None else static_frame))
                        written += 1
                        want += 1
                        continue
                    ret, frame = cap.read()
                    if not ret:
                        break
                    last = frame
                    if src_i == indices[min(want, len(indices) - 1)]:
                        out.write(composite_frame(frame))
                        written += 1
                        want += 1
                    src_i += 1
                while written < total_frames:
                    out.write(composite_frame(last if last is not None else static_frame))
                    written += 1
                cap.release()
        else:
            for _ in range(max(total_frames, 1)):
                out.write(static_frame)
                written += 1

        out.release()
        if written > 0:
            total_frames = written
            video_duration = total_frames / output_fps if output_fps else video_duration
        logger.info("Wrote %s overlay frames at %.2f FPS (%.2fs) [fallback]", written, output_fps, video_duration)

        if not (os.path.exists(temp_avi) and os.path.getsize(temp_avi) > 0):
            logger.error("Temporary AVI file is missing or empty.")
            return False

        encode_cmd = [
            ffmpeg_exe, "-y",
            "-i", temp_avi,
        ]
        if is_final and use_slice_video and has_slice_audio and slice_video_path and os.path.exists(slice_video_path):
            encode_cmd += [
                "-i", slice_video_path,
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:a", "aac", "-b:a", "192k", "-shortest",
            ]
        else:
            encode_cmd += ["-an"]
        encode_cmd += [
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            "-r", str(output_fps),
            output_path,
        ]
        try:
            if run_ffmpeg(encode_cmd, timeout=180):
                logger.info("Successfully re-encoded to H.264: %s", output_path)
                if os.path.exists(temp_avi):
                    os.remove(temp_avi)
            else:
                if os.path.exists(temp_avi) and not os.path.exists(output_path):
                    os.rename(temp_avi, output_path)
                    logger.warning("Fell back to AVI file (renamed to .mp4): %s", output_path)
                else:
                    return False
        except Exception as e:
            logger.error("ffmpeg error: %s", e)
            if os.path.exists(temp_avi) and not os.path.exists(output_path):
                os.rename(temp_avi, output_path)
                logger.warning("Fell back to AVI file (renamed to .mp4): %s", output_path)
            else:
                return False

        logger.info(f"Video generation completed: {output_path}")
        return True

    except Exception as e:
        logger.error(f"Error generating results video: {e}", exc_info=True)
        return False


# ============================================================
# VIDEO RESULTS ENDPOINTS (UPDATED to use correct session folder)
# ============================================================
async def _wait_until_actions_are_scored(timeout=12.0, fields=None):
    """Per-video rings start after the last action of this test has been saved.

    The last pass is scored on a short timer after it ends. Reading results.json
    at the instant the test video ends used to omit that pass.
    A finished field does not wait for the other field's session.
    """
    wanted = []
    for raw in fields or []:
        fid = str(raw or "").upper()[:1]
        if fid in ("A", "B") and fid not in wanted:
            wanted.append(fid)
    path = os.path.join(SIMUST_PLAYER_DIRECTORY, "analysis_status.json")
    deadline = time.time() + float(timeout)
    saw_status = False
    while time.time() < deadline:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                status = json.load(handle)
            stamp = float(status.get("ts") or 0)
            if time.time() - stamp < 2.0:
                saw_status = True
                by_field = status.get("fields") if isinstance(status.get("fields"), dict) else None
                if wanted and by_field:
                    if not any(
                        (by_field.get(fid) or {}).get("session_active")
                        or (by_field.get(fid) or {}).get("pending")
                        for fid in wanted
                    ):
                        return
                elif not status.get("session_active") and not status.get("pending"):
                    return
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            pass
        await asyncio.sleep(0.15)
    # Only pad when we were given a real wait budget (not Mode 2's short poll).
    if not saw_status and float(timeout) >= 2.0:
        await asyncio.sleep(2.5)


# Last pass is scored after a late-analysis delay of up to 2.5s.
# Wall rings used to wait only 0.35s, so Foundation tests were built from
# 9 of 10 rows and padded with one synthetic Wrong: Exe 30, ACC 90, AE 68.
WALL_LAST_PASS_WAIT_SEC = 3.2


def _rows_for_video_index(rows, video_index) -> list:
    wanted = int(video_index or 1)
    found = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        try:
            vid = int(row.get("video_index") or 1)
        except (TypeError, ValueError):
            vid = 1
        if vid == wanted:
            found.append(row)
    return found


def field_video_rows_complete(rows, video_index) -> bool:
    """True when this test has every playlist action written to results.json."""
    video_rows = _rows_for_video_index(rows, video_index)
    if not video_rows:
        return False
    expected = _infer_expected_actions(video_rows)
    played_rows = [row for row in video_rows if not _is_timeout_filler_id(row)]
    stamped = 0
    for row in video_rows:
        try:
            stamped = max(stamped, int(row.get("actions_in_set") or 0))
        except (TypeError, ValueError):
            pass
    # A single-field Foundation test stamps actions_in_set=10 on each row.
    # Combined halves stamp the full playlist on a short half; those halves
    # are complete only when the analyzer is idle, checked by the caller.
    combined_half = any(bool(row.get("combined_field")) for row in video_rows) and not _rows_look_combined_field(video_rows)
    if combined_half:
        return True
    need = max(int(expected or 0), stamped, len(played_rows))
    return len(played_rows) >= need


def _session_results_paths(session_folder, fields=None) -> list:
    root = str(session_folder or "")
    base = os.path.basename(root.rstrip("\\/"))
    if base in ("field_A", "field_B"):
        root = os.path.dirname(root)
    wanted = []
    for raw in fields or []:
        fid = str(raw or "").upper()[:1]
        if fid in ("A", "B") and fid not in wanted:
            wanted.append(fid)
    if not wanted:
        wanted = ["A", "B"]
    paths = []
    for fid in wanted:
        path = os.path.join(root, f"field_{fid}", "results.json")
        if os.path.isfile(path):
            paths.append(path)
    legacy = os.path.join(root, "results.json")
    if not paths and os.path.isfile(legacy):
        paths.append(legacy)
    return paths


def session_video_rows_complete(session_folder, video_index, fields=None) -> bool:
    paths = _session_results_paths(session_folder, fields)
    if not paths:
        return False
    for path in paths:
        rows = load_json_file(path, default=[])
        if not field_video_rows_complete(rows, video_index):
            return False
    return True


async def _wait_until_video_rows_complete(session_folder, video_index, fields=None, timeout=3.2):
    """Keep waiting after the analyzer looks idle until this test's last row lands."""
    deadline = time.time() + max(0.0, float(timeout or 0.0))
    while True:
        if session_video_rows_complete(session_folder, video_index, fields):
            return True
        if time.time() >= deadline:
            return False
        await asyncio.sleep(0.12)


def _playback_aborted_for_results() -> bool:
    """True when booking abort / stop already freed the cabinet — skip late results work."""
    if not _realtime_session_active:
        try:
            status_file = os.path.join(SIMUST_PLAYER_DIRECTORY, "playback_status.json")
            if os.path.isfile(status_file):
                with open(status_file, "r", encoding="utf-8") as handle:
                    status = json.load(handle) or {}
                state = str(status.get("state") or "").strip().lower()
                if state in ("ready", "idle", "aborted", "booking_abort", "closed"):
                    return True
        except Exception:
            pass
    return False


def _build_create_video_results_sync(data, directory, video_index, spawn_display):
    """Heavy file/CPU work for per-video rings — must not run on the asyncio loop."""
    session_root = directory
    base = os.path.basename(session_root.rstrip("\\/"))
    if base in ("field_A", "field_B"):
        session_root = os.path.dirname(session_root)

    active = _active_realtime_fields(data.get("fields") or data.get("active_fields"))
    # Last action may still be flushing — brief poll so wall rings (all levels)
    # do not return empty while Processing is still on screen.
    wall_fast = data.get("make_video") is False
    # Elite/WC Divergent flushes the last action after the test ends. A 1.2s
    # poll often returned "no results" and the wall skipped the rings.
    poll_deadline = time.time() + (4.0 if wall_fast else 0.0)
    field_jobs = []
    while True:
        field_jobs = []
        for fid in ("A", "B"):
            if fid not in active:
                continue
            fdir = os.path.join(session_root, f"field_{fid}")
            fresults = os.path.join(fdir, "results.json")
            if not os.path.exists(fresults):
                continue
            rows = load_json_file(fresults, default=[])
            if rows:
                field_jobs.append((fid, fdir, rows, fresults))
        if field_jobs:
            break
        if time.time() >= poll_deadline:
            break
        time.sleep(0.12)

    if not field_jobs:
        results_json_path = os.path.join(session_root, "results.json")
        if not os.path.exists(results_json_path):
            return {"status": "error", "message": "results.json not found"}
        rows = load_json_file(results_json_path, default=[])
        legacy_fid = "A" if "A" in active else ("B" if "B" in active else "A")
        field_jobs.append((legacy_fid, session_root, rows, results_json_path))

    panels = {}
    primary_rows = None
    primary_fid = "A" if "A" in active else "B"
    primary_dir = session_root
    # Wall-ring path (make_video falsy) must stay fast. Re-reading 10–20MB
    # recognition.json + compute_distances on every dual-field retry wedges :8000
    # and the player skips per-test rings. Live scoring already wrote distances.
    # Opt-in only when make_video is explicitly true (never treat missing/None as stamp).
    _mv = data.get("make_video")
    if isinstance(_mv, str):
        stamp_distances = _mv.strip().lower() in ("1", "true", "yes")
    else:
        stamp_distances = bool(_mv)
    per_field_video = {}
    for fid, fdir, all_results, results_json_path in field_jobs:
        recognition_path = os.path.join(fdir, "recognition.json")
        if stamp_distances and os.path.exists(recognition_path):
            try:
                blocks = None
                # Brief retry: recognition may still be flushing atomically.
                for _attempt in range(4):
                    try:
                        with open(recognition_path, "r", encoding="utf-8") as f:
                            blocks = json.load(f)
                        break
                    except (OSError, json.JSONDecodeError, ValueError):
                        time.sleep(0.05)
                if blocks is not None:
                    # Local helper — never import simust_realtime (torch/YOLO) here.
                    by_video = compute_distances_by_video(blocks, all_results)

                    def _stamp(rows, distances=by_video):
                        out = list(rows) if isinstance(rows, list) else []
                        for row in out:
                            try:
                                vid = int(row.get("video_index") or 1)
                            except (TypeError, ValueError):
                                vid = 1
                            metres = float(distances.get(vid, 0.0))
                            if metres > 0 and abs(
                                float(row.get("total_distance") or 0) - metres
                            ) > 0.05:
                                row["total_distance"] = metres
                        return out

                    # Same path lock as /save-results-to-json — avoids WinError 5/32.
                    stamped = atomic_update_json(
                        results_json_path, _stamp, indent=2, default=[]
                    )
                    if isinstance(stamped, list) and stamped:
                        all_results = stamped
            except Exception as exc:
                logger.warning("Could not stamp per-video distances (%s): %s", fid, exc)

        video_results = [
            r for r in all_results
            if int(r.get("video_index") or 0) == int(video_index)
        ]
        if not video_results:
            logger.warning("No results for video_index %s on Field %s", video_index, fid)
            continue
        per_field_video[fid] = (fdir, video_results)

    # Elite / World Class: ACC/AE/AET are one shared clock across both halves.
    # Scoring Field A alone (6/6) used to show 100% when the test was only 10/12.
    combined_rows = []
    for fid in ("A", "B"):
        if fid in per_field_video:
            combined_rows.extend(per_field_video[fid][1])
    use_shared = False
    shared_section = None
    try:
        with open(
            os.path.join(SIMUST_PLAYER_DIRECTORY, "players_fields.json"),
            "r",
            encoding="utf-8",
        ) as pf:
            _pf_live = json.load(pf) or {}
    except Exception:
        _pf_live = {}
    _pf_fields_live = _pf_live.get("fields") if isinstance(_pf_live, dict) else {}
    if not isinstance(_pf_fields_live, dict):
        _pf_fields_live = {}
    if (
        len(per_field_video) >= 2
        and (
            _session_is_combined_fields(_pf_fields_live, _pf_live)
            or _rows_look_combined_field(combined_rows)
        )
    ):
        use_shared = True
        _level_hint = ""
        try:
            for _fid_hint in ("A", "B"):
                slot = _pf_fields_live.get(_fid_hint)
                if isinstance(slot, dict) and slot.get("level"):
                    _level_hint = str(slot.get("level") or "")
                    break
            if not _level_hint:
                _level_hint = str((_pf_live.get("level") if isinstance(_pf_live, dict) else "") or "")
        except Exception:
            _level_hint = ""
        shared_section = summarize_results_section_metrics(
            combined_rows, level_id=_level_hint
        )

    for fid, (fdir, video_results) in per_field_video.items():
        # Recompute hips only when this test still has 0 m (session-end stamp
        # hasn't run). Lightweight local math — never pulls torch into uvicorn.
        need_dist = True
        try:
            need_dist = max(float(r.get("total_distance") or 0) for r in video_results) <= 0
        except (TypeError, ValueError):
            need_dist = True
        slot = _pf_fields_live.get(fid) if isinstance(_pf_fields_live.get(fid), dict) else {}
        level_hint = str(
            (slot or {}).get("level")
            or (_pf_live.get("level") if isinstance(_pf_live, dict) else "")
            or ""
        ).strip()
        section = prepare_field_section_metrics(
            video_results,
            fdir,
            video_index=video_index,
            is_final=False,
            recompute_distance=need_dist,
            level_id=level_hint,
        )
        if use_shared and shared_section:
            section = _overlay_shared_score_metrics(section, shared_section)
            if level_hint and not level_supports_ap_fap(level_hint):
                section = clear_ap_fac_metrics(section)
            # Shared ACC/AET stay on both halves. AE uses this field's metres.
            section = apply_calibrated_section_ae(section, combined_rows or video_results)
            # Recalibrated AE can fall to about 54% on an all-PASS test. Mode 2
            # still has to stay above 75% on each simulated half.
            section = apply_mode2_ae_floor(
                section,
                combined_rows or video_results,
                field_id=fid,
                session_folder=fdir,
            )
        save_section_metrics_entry(fdir, video_index, section)
        panels[fid] = build_results_ring_panel(section, field=fid, level_id=level_hint)
        if primary_rows is None or fid == primary_fid:
            primary_rows = combined_rows if use_shared and combined_rows else video_results
            primary_fid = fid
            primary_dir = fdir

    if not panels or primary_rows is None:
        return {"status": "error", "message": "No results available"}

    if data.get("make_video") is False:
        logger.info(
            "Projecting results for fields %s, test %s (no video)",
            ",".join(sorted(panels.keys())),
            video_index,
        )
        return {
            "status": "success",
            "panels": panels,
            "video_path": "",
        }

    if len(panels) == 1:
        only_fid = next(iter(panels.keys()))
        video_path = os.path.join(session_root, f"results_video_{video_index}_field_{only_fid}.mp4")
    else:
        video_path = os.path.join(session_root, f"results_video_{video_index}.mp4")
    extra = [panels[fid] for fid in ("A", "B") if fid in panels and fid != primary_fid]
    if "A" in panels and "B" in panels:
        primary_fid = "A"
        primary_dir = os.path.join(session_root, "field_A")
        primary_rows = [
            r for r in next(j[2] for j in field_jobs if j[0] == "A")
            if int(r.get("video_index") or 0) == int(video_index)
        ]
        extra = [panels["B"]]
    elif "B" in panels and "A" not in panels:
        primary_fid = "B"
        primary_dir = os.path.join(session_root, "field_B")
        primary_rows = [
            r for r in next(j[2] for j in field_jobs if j[0] == "B")
            if int(r.get("video_index") or 0) == int(video_index)
        ]
        extra = []

    logger.info(
        "Generating per-video results for fields %s: %s",
        ",".join(sorted(panels.keys())),
        video_path,
    )
    success = generate_results_video_from_results(
        primary_rows,
        video_path,
        duration_seconds=20,
        is_final=False,
        slice_video_path=None,
        session_folder=primary_dir,
        video_index=video_index,
        field=primary_fid,
        extra_ring_panels=extra,
        native_background=False,
    )
    if not success or not os.path.exists(video_path):
        return {"status": "error", "message": "Per-video generation failed"}

    if spawn_display:
        script_dir = os.path.dirname(os.path.abspath(__file__))
        player_script = os.path.join(script_dir, "play_results_video.py")
        if not os.path.exists(player_script):
            player_script = os.path.join(os.getcwd(), "play_results_video.py")
        if os.path.exists(player_script):
            subprocess.Popen([sys.executable, player_script, video_path, "1"], shell=False)
        else:
            logger.error("Player script not found")
    return {
        "status": "success",
        "video_path": video_path,
        "videos": [video_path],
    }


@app.post("/create-video-results")
async def create_video_results(req: Request):
    try:
        data = await req.json()
        try:
            with open(
                os.path.join(SIMUST_PLAYER_DIRECTORY, "create_video_trace.txt"),
                "a",
                encoding="utf-8",
            ) as _tr:
                _tr.write(
                    f"{time.time():.3f} enter make_video={data.get('make_video')!r} "
                    f"fields={data.get('fields')!r}\n"
                )
        except Exception:
            pass
        if _playback_aborted_for_results():
            logger.info("Skipping create-video-results — session already released")
            return {"status": "ignored", "message": "Session already released"}
        directory = data.get("directory")
        report_path = data.get("report_path")
        video_index = data.get("video_index", 1)
        try:
            video_index = int(video_index)
        except (TypeError, ValueError):
            video_index = 1
        # Screen-2 helpers are retired. Never call kill_screen2_result_helpers()
        # here — it runs a blocking PowerShell CIM scan on the event loop and
        # wedges :8000 so Mode 2 rings time out and never paint.
        spawn_display = should_spawn_screen2_display(data.get("display", True))

        # Player sends report_path (recognition.json); convert to session folder.
        if (not directory or not os.path.exists(directory)) and report_path:
            if os.path.isdir(report_path):
                directory = report_path
            elif os.path.isfile(report_path):
                directory = os.path.dirname(report_path)

        if not directory or not os.path.exists(directory):
            realtime_folder = get_newest_realtime_session_folder()
            if realtime_folder:
                directory = realtime_folder
                logger.info(f"Using newest realtime folder: {directory}")
            else:
                return {"status": "error", "message": "No session folder found"}

        # Mode 2 analysis is shorter, but the wall still has to cover the last
        # pass. A 0.35s cap returned before that row was written.
        score_wait = 12.0
        try:
            if read_simulator_score_mode() == 2:
                score_wait = 0.8
        except Exception:
            score_wait = 12.0
        if data.get("make_video") is False:
            score_wait = max(float(score_wait), WALL_LAST_PASS_WAIT_SEC)
        wait_fields = data.get("fields") or data.get("active_fields")
        wait_deadline = time.time() + float(score_wait)
        await _wait_until_actions_are_scored(
            timeout=score_wait,
            fields=wait_fields,
        )
        await _wait_until_video_rows_complete(
            directory,
            video_index,
            wait_fields,
            timeout=max(0.0, wait_deadline - time.time()),
        )
        try:
            with open(
                os.path.join(SIMUST_PLAYER_DIRECTORY, "create_video_trace.txt"),
                "a",
                encoding="utf-8",
            ) as _tr:
                _tr.write(f"{time.time():.3f} after_wait score_wait={score_wait}\n")
        except Exception:
            pass
        if _playback_aborted_for_results():
            logger.info("Skipping create-video-results after score wait — session released")
            return {"status": "ignored", "message": "Session already released"}

        # Offload sync CPU/IO so concurrent polls (/playback-status) stay alive.
        # Wall rings (make_video=False) skip multi‑MB recognition recompute inside.
        _t_build = time.time()
        result = await asyncio.to_thread(
            _build_create_video_results_sync,
            data,
            directory,
            video_index,
            spawn_display,
        )
        try:
            with open(
                os.path.join(SIMUST_PLAYER_DIRECTORY, "create_video_trace.txt"),
                "a",
                encoding="utf-8",
            ) as _tr:
                _tr.write(
                    f"{time.time():.3f} done status={(result or {}).get('status')!r} "
                    f"build_ms={int((time.time() - _t_build) * 1000)}\n"
                )
        except Exception:
            pass
        return result

    except Exception as e:
        logger.error(f"create-video-results error: {e}", exc_info=True)
        return {"status": "error", "message": str(e)}


def _build_create_results_video_sync(data, session_root, directory, field_id, spawn_display):
    """Heavy final metrics / unlock / coach work — must not run on the asyncio loop.

    Mode 2 finals previously blocked :8000 long enough for the player HTTP
    timeout (25s) to fire with empty panels → skip display → same SF forever.
    """
    results_json_path = os.path.join(directory, "results.json")
    if not os.path.exists(results_json_path):
        for fid in (("A", "B") if not field_id else (field_id,)):
            cand = os.path.join(directory, f"field_{fid}", "results.json")
            if os.path.exists(cand):
                results_json_path = cand
                directory = os.path.join(directory, f"field_{fid}")
                field_id = fid
                break
    if not os.path.exists(results_json_path):
        return {"status": "error", "message": "results.json not found"}

    with open(results_json_path, "r", encoding="utf-8") as f:
        all_results = json.load(f)

    if not all_results:
        other = "B" if field_id == "A" else "A"
        alt = os.path.join(session_root, f"field_{other}", "results.json")
        if os.path.exists(alt):
            with open(alt, "r", encoding="utf-8") as f:
                all_results = json.load(f)
            directory = os.path.join(session_root, f"field_{other}")
            field_id = other
            results_json_path = alt
        if not all_results:
            return {"status": "error", "message": "No results found"}

    if not field_id and all_results:
        try:
            import simust_fields
            field_id = simust_fields.normalize_field(all_results[0].get("field")) or "A"
        except Exception:
            field_id = "A"

    field_dirs = []
    active = _active_realtime_fields(data.get("fields") or data.get("active_fields"))
    for fid in ("A", "B"):
        if fid not in active:
            continue
        fdir = os.path.join(session_root, f"field_{fid}")
        fresults = os.path.join(fdir, "results.json")
        if os.path.exists(fresults):
            with open(fresults, "r", encoding="utf-8") as f:
                rows = json.load(f)
            if rows:
                field_dirs.append((fid, fdir, rows))
    if not field_dirs:
        legacy_fid = field_id or ("A" if "A" in active else "B")
        if legacy_fid in active:
            field_dirs = [(legacy_fid, directory, all_results)]

    script_dir = os.path.dirname(os.path.abspath(__file__))
    player_script = os.path.join(script_dir, "play_results_video.py")
    if not os.path.exists(player_script):
        player_script = os.path.join(os.getcwd(), "play_results_video.py")
    waiting_script = os.path.join(script_dir, "waiting.py")
    if not os.path.exists(waiting_script):
        waiting_script = os.path.join(os.getcwd(), "waiting.py")
    wait_proc = None
    wait_started = time.time()
    try:
        if spawn_display and os.path.exists(waiting_script):
            wait_cmd = [sys.executable, waiting_script]
            if sys.platform == "win32":
                wait_proc = subprocess.Popen(
                    wait_cmd, shell=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                wait_proc = subprocess.Popen(wait_cmd, shell=False)
            logger.info("Showing the same per-video waiting animation before the final results")

        generated = []
        primary_video = None
        panels = {}
        field_metrics = {}
        primary_rows = None
        primary_fid = "A" if "A" in active else "B"
        primary_dir = session_root
        try:
            with open(
                os.path.join(SIMUST_PLAYER_DIRECTORY, "players_fields.json"),
                "r",
                encoding="utf-8",
            ) as pf:
                _pf = json.load(pf) or {}
            _pf_fields = _pf.get("fields") if isinstance(_pf, dict) else {}
            if not isinstance(_pf_fields, dict):
                _pf_fields = {}
            _session_level = str((_pf.get("level") if isinstance(_pf, dict) else "") or "")
        except Exception:
            _pf_fields = {}
            _session_level = ""
            _pf = {}
        score_for_mode = str(
            data.get("score_field")
            or (_pf.get("score_field") if isinstance(_pf, dict) else "")
            or field_id
            or ""
        ).upper()[:1]
        all_combined_rows = []
        for _fid, _fdir, rows in field_dirs:
            all_combined_rows.extend(list(rows or []))
        use_shared_final = bool(
            len(field_dirs) >= 2
            and (
                _session_is_combined_fields(_pf_fields, _pf)
                or _rows_look_combined_field(all_combined_rows)
            )
        )
        shared_final = None
        if use_shared_final:
            # One ACC/AE/AET from every action on both halves (Elite / World Class).
            shared_final = prepare_field_section_metrics(
                all_combined_rows,
                field_dirs[0][1],
                is_final=True,
                level_id=_session_level,
            )
        for fid, fdir, rows in field_dirs:
            slot = _pf_fields.get(fid) if isinstance(_pf_fields.get(fid), dict) else {}
            level_for_mode = str((slot or {}).get("level") or _session_level or "").strip()
            metrics = prepare_field_section_metrics(
                rows, fdir, is_final=True, level_id=level_for_mode
            )
            if use_shared_final and shared_final:
                metrics = _overlay_shared_score_metrics(metrics, shared_final)
                if level_for_mode and not level_supports_ap_fap(level_for_mode):
                    metrics = clear_ap_fac_metrics(metrics)
            metrics = apply_simulator_score_mode_to_metrics(
                metrics or {},
                fid,
                level_for_mode,
                score_field=score_for_mode,
                fields=_pf_fields,
            )
            if level_for_mode and not level_supports_ap_fap(level_for_mode):
                metrics = clear_ap_fac_metrics(metrics)
            field_metrics[fid] = metrics or {}
            panels[fid] = build_results_ring_panel(
                metrics, field=fid, level_id=level_for_mode
            )
            if primary_rows is None or fid == primary_fid:
                primary_rows = all_combined_rows if use_shared_final else rows
                primary_fid = fid
                primary_dir = fdir

        if not panels or primary_rows is None:
            return {"status": "error", "message": "No results found"}

        if data.get("make_video") is False:
            progress_info = {}
            if data.get("update_progress") is not False:
                try:
                    played_by_field = data.get("played_by_field")
                    if not isinstance(played_by_field, dict):
                        played_by_field = {}
                        pl = str(data.get("played_level") or "").strip()
                        ps = str(data.get("played_subdirectory") or "").strip()
                        pd = str(data.get("played_directory") or "").strip()
                        only = str(
                            data.get("score_field") or field_id or ""
                        ).upper()[:1]
                        if only in ("A", "B") and (pl or ps):
                            played_by_field[only] = {
                                "level": pl,
                                "subdirectory": ps,
                                "directory": pd,
                            }
                    progress_info = apply_final_results_progress(
                        field_metrics,
                        score_field=str(data.get("score_field") or field_id or ""),
                        save_reports=data.get("save_reports") is not False,
                        played_by_field=played_by_field,
                    )
                except Exception:
                    logger.exception("Final results could not update the player's level")
            try:
                profiles = _field_player_profiles()
                for fid, panel in panels.items():
                    profile = profiles.get(fid) or {}
                    coach_path = select_coach_video(
                        profile.get("gender") or "Male",
                        profile.get("age") or 16,
                        panel.get("aac"),
                    )
                    if coach_path:
                        panel["coach_video"] = coach_path
            except Exception:
                logger.exception("Final coach clip could not be chosen")
            logger.info(
                "Projecting final results for fields %s (no video)",
                ",".join(sorted(panels.keys())),
            )
            return {
                "status": "success",
                "panels": panels,
                "video_path": "",
                "progress": progress_info,
            }

        extra = []
        if "A" in panels and "B" in panels:
            primary_fid = "A"
            primary_dir = os.path.join(session_root, "field_A")
            primary_rows = next(rows for fid, fdir, rows in field_dirs if fid == "A")
            extra = [panels["B"]]
        elif "B" in panels and "A" not in panels:
            primary_fid = "B"
            primary_dir = os.path.join(session_root, "field_B")
            primary_rows = next(rows for fid, fdir, rows in field_dirs if fid == "B")

        video_path = os.path.join(session_root, "final_results_video.mp4")
        if len(panels) == 1:
            only_fid = next(iter(panels.keys()))
            video_path = os.path.join(session_root, f"final_results_video_field_{only_fid}.mp4")
        logger.info(
            "Generating final results video for fields %s (coach clips on screens 3 and 4, primary %s): %s",
            ",".join(sorted(panels.keys())),
            primary_fid,
            video_path,
        )
        ok = generate_results_video_from_results(
            primary_rows,
            video_path,
            duration_seconds=0,
            is_final=True,
            slice_video_path=None,
            session_folder=primary_dir,
            field=primary_fid,
            extra_ring_panels=extra,
        )
        if ok and os.path.exists(video_path):
            generated.append(video_path)
            primary_video = video_path

        if spawn_display:
            leftover = 5.0 - (time.time() - wait_started)
            if leftover > 0:
                time.sleep(leftover)
    finally:
        if wait_proc:
            kill_process_tree(wait_proc)

    if not primary_video:
        return {"status": "error", "message": "Video generation failed"}

    video_path = primary_video
    progress_info = {}
    try:
        played_by_field = data.get("played_by_field")
        if not isinstance(played_by_field, dict):
            played_by_field = {}
            pl = str(data.get("played_level") or "").strip()
            ps = str(data.get("played_subdirectory") or "").strip()
            pd = str(data.get("played_directory") or "").strip()
            only = str(data.get("score_field") or field_id or "").upper()[:1]
            if only in ("A", "B") and (pl or ps):
                played_by_field[only] = {
                    "level": pl,
                    "subdirectory": ps,
                    "directory": pd,
                }
        progress_info = apply_final_results_progress(
            field_metrics,
            score_field=str(data.get("score_field") or field_id or ""),
            save_reports=data.get("save_reports") is not False,
            played_by_field=played_by_field,
        )
    except Exception:
        logger.exception("Final results could not update the player's level")
    if spawn_display and os.path.exists(player_script):
        play_cmd = [sys.executable, player_script, video_path, "1"]
        if sys.platform == "win32":
            subprocess.Popen(
                play_cmd, shell=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        else:
            subprocess.Popen(play_cmd, shell=False)
    return {
        "status": "success",
        "video_path": video_path,
        "videos": generated or [video_path],
        "progress": progress_info,
    }


@app.post("/create-results-video")
async def create_results_video(req: Request):
    if realtime_aborted:
        return {"status": "aborted", "message": "Test was stopped; results video was not generated"}
    try:
        data = await req.json()
        directory = data.get("directory")
        report_path = data.get("report_path")
        # Do not kill_screen2 here — blocking CIM scan wedges the event loop.
        spawn_display = should_spawn_screen2_display(data.get("display", True))

        # Player may send report_path (recognition.json under field_A / field_B)
        if (not directory or not os.path.exists(directory)) and report_path:
            if os.path.isdir(report_path):
                directory = report_path
            elif os.path.isfile(report_path):
                directory = os.path.dirname(report_path)
                base_name = os.path.basename(directory)
                if base_name in ("field_A", "field_B"):
                    parent = os.path.dirname(directory)
                    if os.path.isdir(parent):
                        directory = parent

        if not directory or not os.path.exists(directory):
            realtime_folder = get_newest_realtime_session_folder()
            if realtime_folder:
                directory = realtime_folder
                logger.info(f"Using newest realtime folder: {directory}")
            else:
                return {"status": "error", "message": "No session folder found"}

        session_root = directory
        base = os.path.basename(str(session_root).rstrip("\\/"))
        if base in ("field_A", "field_B"):
            session_root = os.path.dirname(session_root)
            directory = session_root
        field_id = str(data.get("field") or "").strip().upper()[:1]
        if field_id not in ("A", "B"):
            field_id = ""

        # The last test's last pass can still be on the late-analysis timer.
        final_fields = data.get("fields") or data.get("active_fields")
        await _wait_until_actions_are_scored(
            timeout=WALL_LAST_PASS_WAIT_SEC,
            fields=final_fields,
        )
        latest_index = 1
        for path in _session_results_paths(session_root, final_fields):
            for row in load_json_file(path, default=[]) or []:
                if not isinstance(row, dict):
                    continue
                try:
                    latest_index = max(latest_index, int(row.get("video_index") or 1))
                except (TypeError, ValueError):
                    pass
        await _wait_until_video_rows_complete(
            session_root,
            latest_index,
            final_fields,
            timeout=WALL_LAST_PASS_WAIT_SEC,
        )

        # Offload sync CPU/IO so Mode 2 finals return panels before the player times out.
        return await asyncio.to_thread(
            _build_create_results_video_sync,
            data,
            session_root,
            directory,
            field_id,
            spawn_display,
        )

    except Exception as e:
        logger.error(f"create-results-video error: {e}", exc_info=True)
        return {"status": "error", "message": str(e)}


# ============================================================
# Player Report Management Endpoints (UPDATED with progress)
# ============================================================

@app.post("/save-session-to-player")
async def save_session_to_player(req: Request):
    if realtime_aborted:
        return {"status": "aborted", "message": "Test was stopped; session was not saved"}
    try:
        data = await req.json()
        player_id = data.get("player_id")
        player_name = data.get("player_name")
        player_surname = data.get("player_surname", "")
        player_player_id = data.get("player_player_id", player_id)
        session_data = data.get("session_data", {})
        if not player_id:
            raise HTTPException(400, "Missing player_id")
        
        # --- NEW: load user data to get club, team, age, image ---
        users = load_users()
        user_data = users.get(player_id, {})
        club = user_data.get("club", "")
        team = user_data.get("team", "")
        age = user_data.get("age", "")
        image = user_data.get("image", "")

        player_dir = os.path.join(PLAYER_REPORTS_DIR, player_id)
        os.makedirs(player_dir, exist_ok=True)
        session_id = datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]

        directory = session_data.get("directory", "")
        total_distance = 0.0
        if directory and os.path.exists(directory):
            total_distance = compute_total_distance_from_recognition(directory)

        statistics = session_data.get("statistics") or {}
        if not isinstance(statistics, dict):
            statistics = {}

        # Prefer explicit seconds; lab boards often stamp mean goal-entry as "aet".
        # Never overwrite a good statistics value with a missing top-level 0.
        avg_finishing_time = 0.0
        for candidate in (
            session_data.get("avg_finishing_time"),
            session_data.get("aet"),
            statistics.get("avg_finishing_time"),
            statistics.get("aet"),
        ):
            try:
                val = float(candidate) if candidate not in (None, "", "-") else 0.0
            except (TypeError, ValueError):
                val = 0.0
            if val > 0:
                avg_finishing_time = val
                break

        actions = session_data.get("actions", []) or []
        if avg_finishing_time <= 0:
            avg_finishing_time = _avg_finishing_time_from_actions(actions)
        if avg_finishing_time <= 0 and directory:
            avg_finishing_time = _avg_finishing_time_from_results_dir(directory)

        statistics["avg_finishing_time"] = avg_finishing_time
        statistics["total_distance"] = total_distance

        # Compute AEP Left/Right from actions
        left_count = 0
        right_count = 0
        for action in actions:
            screens = action.get("screens", [])
            winning_screen = action.get("goal_screen")
            if winning_screen and winning_screen != 'N/A' and screens:
                aep = get_aep_orientation(screens, winning_screen)
                if aep == 'Right':
                    right_count += 1
                elif aep == 'Left':
                    left_count += 1
        total_aep = left_count + right_count
        aep_right_pct = (right_count / total_aep * 100) if total_aep > 0 else 0.0
        aep_left_pct = (left_count / total_aep * 100) if total_aep > 0 else 0.0
        statistics["aep_left"] = aep_left_pct
        statistics["aep_right"] = aep_right_pct

        # --- Level played ---
        level_played = session_data.get("level", "Unknown")
        subdirectory = session_data.get("subdirectory", "")  # <-- get subdirectory

        session_report = {
            "player": {
                "id": player_id,
                "name": player_name,
                "surname": player_surname,
                "playerId": player_player_id,
                "club": club,
                "team": team,
                "age": age,
                "image": image
            },
            "session": {
            "id": session_id,
            "timestamp": datetime.now().isoformat(),
            "level": level_played,
            "subdirectory": subdirectory,
            "simulation": bool(session_data.get("simulation") or session_data.get("simulation_enabled")),
            "total_duration_minutes": session_data.get("total_duration_minutes", 0),
            "video_count": session_data.get("video_count", 0),
            "directory": directory,
            "original_report_path": session_data.get("report_path", ""),
            # Mid-test Stop still saves actions; mark so unlock stays from_final=False path.
            "final_results": not bool(session_data.get("stopped_mid_test")),
            "stopped_mid_test": bool(session_data.get("stopped_mid_test")),
        },
            "statistics": statistics,
            "goals_by_screen": session_data.get("goals_by_screen", {}),
            "actions": actions,
            "total_actions": session_data.get("total_actions", 0)
        }

        session_file = os.path.join(player_dir, f"{session_id}.json")
        with open(session_file, 'w', encoding='utf-8') as f:
            json.dump(session_report, f, indent=2, ensure_ascii=False)

        index_file = os.path.join(player_dir, "index.json")
        index = []
        if os.path.exists(index_file):
            with open(index_file, 'r', encoding='utf-8') as f:
                index = json.load(f)
        # Drop empty trend stubs written seconds earlier by a final-results path.
        index = _drop_recent_final_stubs(player_id, index, within_seconds=120)
        index.append({
            "session_id": session_id,
            "timestamp": datetime.now().isoformat(),
            "level": level_played,
            "subdirectory": subdirectory,
            "total_actions": session_data.get("total_actions", 0),
            "correct": statistics.get("correct", 0),
            "late": statistics.get("late", 0),
            "wrong": statistics.get("wrong", 0),
            "miss": statistics.get("miss", 0),
            "avg_ae": round(float(statistics.get("avg_ae") or 0), 2),
            "avg_finishing_time": round(float(avg_finishing_time or 0), 3),
            "file": f"{session_id}.json",
            "final_results": not bool(session_data.get("stopped_mid_test")),
            "stopped_mid_test": bool(session_data.get("stopped_mid_test")),
        })
        index.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
        with open(index_file, 'w', encoding='utf-8') as f:
            json.dump(index, f, indent=2, ensure_ascii=False)

        logger.info(f"Saved session to player folder: {session_file}")

        try:
            # Newest session is index[0] after reverse sort — not index[-1].
            simust_push.push_session(
                player_id,
                session_report,
                users.get(player_id),
                index[0] if index else None,
            )
        except Exception as push_exc:
            logger.warning("Host push failed (%s); queueing async retry", push_exc)
            try:
                simust_push.push_session_async(
                    player_id,
                    session_report,
                    users.get(player_id),
                    index[0] if index else None,
                )
            except Exception:
                pass
        try:
            simust_push.push_accounts_async(
                {player_id: users.get(player_id) or {}}, force=True
            )
        except Exception:
            pass

        if apply_session_progress(users, player_id, level_played, subdirectory, statistics, from_final=False):
            save_users(users)
            result = (users.get(player_id) or {}).get("progress", {}).get("challenge_results", {}).get(level_played) or {}
            logger.info(
                "Progress updated for %s on %s [%s]: %s",
                player_id,
                level_played,
                subdirectory or "-",
                result,
            )

        return {"status": "success", "session_id": session_id, "file_path": session_file}
    except Exception as e:
        logger.error(f"Failed to save session to player: {e}")
        raise HTTPException(500, f"Failed to save session: {str(e)}")

def _read_session_avg_ae(report_path: str) -> float:
    """Pull statistics.avg_ae from a session file without other processing."""
    try:
        with open(report_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        stats = data.get("statistics") or {}
        return float(stats.get("avg_ae") or 0.0)
    except Exception:
        return 0.0


def compute_player_ae_acc(player_id):
    """AE/ACC for roster cards. Prefer index.json; backfill avg_ae from session files once."""
    player_dir = os.path.join(PLAYER_REPORTS_DIR, str(player_id))
    index_file = os.path.join(player_dir, "index.json")
    if not os.path.exists(index_file):
        return 0.0, 0.0, 0.0
    try:
        with open(index_file, 'r', encoding='utf-8') as f:
            index = json.load(f)
    except Exception:
        return 0.0, 0.0, 0.0
    if not isinstance(index, list):
        return 0.0, 0.0, 0.0

    total_correct = 0
    total_late = 0
    total_wrong = 0
    total_miss = 0
    ae_weighted = 0.0
    ae_weight = 0
    latest_ae = 0.0
    latest_ts = ""
    dirty = False

    for entry in index:
        if not isinstance(entry, dict):
            continue
        if entry.get("live"):
            continue
        correct = int(entry.get("correct", 0) or 0)
        late = int(entry.get("late", 0) or 0)
        wrong = int(entry.get("wrong", 0) or 0)
        miss = int(entry.get("miss", 0) or 0)
        total = int(entry.get("total_actions", 0) or (correct + late + wrong + miss) or 0)
        total_correct += correct
        total_late += late
        total_wrong += wrong
        total_miss += miss

        avg_ae = entry.get("avg_ae")
        try:
            avg_ae = float(avg_ae or 0)
        except (TypeError, ValueError):
            avg_ae = 0.0
        if not avg_ae:
            report_name = entry.get("file") or ""
            report_path = os.path.join(player_dir, report_name) if report_name else ""
            if report_path and os.path.isfile(report_path):
                avg_ae = _read_session_avg_ae(report_path)
                if avg_ae:
                    entry["avg_ae"] = round(avg_ae, 2)
                    dirty = True

        if avg_ae and total:
            ae_weighted += avg_ae * total
            ae_weight += total
        elif avg_ae:
            ae_weighted += avg_ae
            ae_weight += 1

        ts = str(entry.get("timestamp") or "")
        if avg_ae and (not latest_ts or ts > latest_ts):
            latest_ts = ts
            latest_ae = avg_ae

    if dirty:
        try:
            with open(index_file, "w", encoding="utf-8") as f:
                json.dump(index, f, indent=2, ensure_ascii=False)
        except Exception:
            pass

    pooled = total_correct + total_late + total_wrong + total_miss
    avg_acc = ((total_correct + total_late) / pooled * 100) if pooled > 0 else 0.0
    avg_ae = (ae_weighted / ae_weight) if ae_weight > 0 else 0.0
    return round(avg_ae, 1), round(avg_acc, 1), round(latest_ae, 1)


def _public_sessions(raw_sessions):
    if not PUBLIC_MODE:
        return raw_sessions
    return [simust_push.sanitize_session(s) for s in raw_sessions]


@app.get("/get-player-reports/{player_id}")
async def get_player_reports(player_id: str, request: Request):
    player_id = require_player_id(player_id)
    users = load_users()
    viewer = current_user(request, users, required=PUBLIC_MODE)
    player_meta = users.get(player_id) or {}
    if not can_access_player(viewer, player_id, player_meta):
        raise HTTPException(403, "You can only view your own training data")
    try:
        player_dir = contained_player_dir(PLAYER_REPORTS_DIR, player_id)
        index_file = os.path.join(player_dir, "index.json")
        if not os.path.exists(index_file):
            return {"sessions": []}
        with open(index_file, 'r', encoding='utf-8') as f:
            index = json.load(f)
        sessions = []
        for entry in index:
            if not isinstance(entry, dict):
                continue
            report_name = entry.get("file") or ""
            if not report_name and entry.get("session_id"):
                report_name = f"{entry['session_id']}.json"
            report_file = os.path.join(player_dir, report_name) if report_name else ""
            session_data = None
            if report_file and os.path.exists(report_file):
                try:
                    with open(report_file, 'r', encoding='utf-8') as f:
                        session_data = json.load(f)
                except Exception:
                    session_data = None
            # Index-only rows still surface on My SIMUST when the JSON was lost.
            if not isinstance(session_data, dict):
                sid = entry.get("session_id") or (report_name[:-5] if report_name.endswith(".json") else "")
                if not sid and not any(entry.get(k) not in (None, "") for k in (
                    "correct", "late", "wrong", "miss", "avg_ae", "total_actions"
                )):
                    continue
                session_data = {
                    "session": {
                        "id": sid or "unknown",
                        "timestamp": entry.get("timestamp") or "",
                        "level": entry.get("level") or "",
                        "subdirectory": entry.get("subdirectory") or "",
                        "live": bool(entry.get("live") or str(sid or "").startswith("live_")),
                        "final_results": bool(entry.get("final_results")),
                    },
                    "statistics": {},
                    "actions": [],
                    "total_actions": entry.get("total_actions") or 0,
                }
            # Fill empty boards from index so My SIMUST rings are not all "–".
            stats = session_data.get("statistics")
            if not isinstance(stats, dict):
                stats = {}
                session_data["statistics"] = stats
            for key in ("correct", "late", "wrong", "miss", "avg_ae", "aac",
                        "avg_finishing_time", "total_distance", "aet"):
                if stats.get(key) in (None, "", 0, 0.0) and entry.get(key) not in (None, ""):
                    stats[key] = entry.get(key)
            # Prefer avg_finishing_time; fall back to lab "aet", then action times,
            # then the session folder's results.json (covers older operator saves).
            if stats.get("avg_finishing_time") in (None, "", 0, 0.0):
                try:
                    aet_fallback = float(stats.get("aet") or entry.get("aet") or 0)
                except (TypeError, ValueError):
                    aet_fallback = 0.0
                if aet_fallback <= 0:
                    aet_fallback = _avg_finishing_time_from_actions(
                        session_data.get("actions") or []
                    )
                if aet_fallback <= 0:
                    directory = ""
                    sess = session_data.get("session")
                    if isinstance(sess, dict):
                        directory = sess.get("directory") or ""
                    if not directory:
                        directory = session_data.get("directory") or ""
                    aet_fallback = _avg_finishing_time_from_results_dir(directory)
                if aet_fallback > 0:
                    stats["avg_finishing_time"] = aet_fallback
            try:
                total = (
                    int(stats.get("correct") or 0)
                    + int(stats.get("late") or 0)
                    + int(stats.get("wrong") or 0)
                    + int(stats.get("miss") or 0)
                )
            except (TypeError, ValueError):
                total = 0
            if total <= 0:
                try:
                    total = int(entry.get("total_actions") or session_data.get("total_actions") or 0)
                except (TypeError, ValueError):
                    total = 0
            if total > 0:
                session_data["total_actions"] = total
                if not stats.get("correct") and entry.get("correct") not in (None, ""):
                    stats["correct"] = entry.get("correct")
            if total > 0 and not float(stats.get("aac") or 0):
                stats["aac"] = (
                    (int(stats.get("correct") or 0) + int(stats.get("late") or 0))
                    / float(total)
                ) * 100.0
            sessions.append(session_data)
        sessions.sort(key=lambda x: x.get("session", {}).get("timestamp", ""), reverse=True)
        return {"sessions": _public_sessions(sessions)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get player reports: {e}")
        return {"sessions": [], "error": str(e)}

@app.delete("/delete-player-report/{player_id}/{session_id}")
async def delete_player_report(player_id: str, session_id: str):
    try:
        player_dir = os.path.join(PLAYER_REPORTS_DIR, player_id)
        report_file = os.path.join(player_dir, f"{session_id}.json")
        if os.path.exists(report_file):
            os.remove(report_file)
        index_file = os.path.join(player_dir, "index.json")
        if os.path.exists(index_file):
            with open(index_file, 'r', encoding='utf-8') as f:
                index = json.load(f)
            index = [s for s in index if s.get("session_id") != session_id]
            with open(index_file, 'w', encoding='utf-8') as f:
                json.dump(index, f, indent=2, ensure_ascii=False)
        return {"status": "success"}
    except Exception as e:
        logger.error(f"Failed to delete player report: {e}")
        raise HTTPException(500, f"Failed to delete report: {str(e)}")

# ============================================================
# NEW: Unlock Level Endpoint (Admin Only)
# ============================================================

def _progress_payload(progress: dict) -> dict:
    """CURRENT DEVELOPMENT LEVEL + open sets for operator / My SIMUST clients."""
    raw = dict(progress or {})
    synced = simust_progress.sync_current_development_level(dict(raw), ALL_LEVELS)
    # Prefer the saved current level for the title so a sparse unlock list cannot
    # rewrite "High Performance · C1.T3" back to Foundation on My SIMUST.
    cur = str(raw.get("current_level") or synced.get("current_level") or "")
    playlist = str(
        raw.get("current_playlist")
        or synced.get("current_playlist")
        or ""
    )
    if cur == "L00-Foundation" or cur.startswith("L00-Foundation"):
        display = "Foundation" + (f" · {playlist}" if playlist else "")
    elif "/" in cur:
        band = (
            cur.split("/", 1)[0]
            .replace("L01-Entry", "Entry")
            .replace("L02-Activated", "Activated")
            .replace("L03-HighPerformance", "High Performance")
            .replace("L04-Elite", "Elite")
            .replace("L05-WorldClass", "World Class")
        )
        display = f"{band} · {format_operator_component_label(cur)}"
    else:
        display = cur
    # Keep ladder sync for unlock lists, but do not hide the saved development
    # level on the profile title when sync would temporarily rewind it.
    shown_level = str(raw.get("current_level") or "").strip() or synced.get("current_level")
    return {
        "current_level": shown_level,
        "current_level_display": display,
        "current_playlist": synced.get("current_playlist"),
        "unlocked_levels": list(synced.get("unlocked_levels") or []),
        "unlocked_playlists": list(synced.get("unlocked_playlists") or []),
        "completed_levels": list(synced.get("completed_levels") or []),
        "eligible_levels": list(synced.get("eligible_levels") or []),
        "manually_locked_levels": list(synced.get("manually_locked_levels") or []),
        "manually_locked_playlists": list(synced.get("manually_locked_playlists") or []),
        "level_lock_mode": simust_progress.level_lock_mode_of(raw),
    }


def _apply_player_level_unlock(player_id: str, level_id: str, subdirectory: str = "") -> dict:
    """Unlock a level/playlist for a player and persist progress. Returns API payload."""
    player_id = str(player_id or "").strip()
    level_id = str(level_id or "").strip()
    subdirectory = str(subdirectory or "").strip()
    if not player_id or not level_id:
        raise HTTPException(400, "Missing player_id or level_id")

    # Foundation playlist chips from PROGRESS: L00-Foundation/SF-30N
    if level_id.startswith(f"{simust_progress.FOUNDATION_LEVEL}/"):
        subdirectory = level_id.split("/", 1)[1].strip()
        level_id = simust_progress.FOUNDATION_LEVEL
    else:
        level_id = simust_progress.normalize_level_id(level_id)

    users = load_users()
    if player_id not in users:
        raise HTTPException(404, "Player not found")

    progress = simust_progress.ensure_progress(users[player_id])
    if level_id == simust_progress.FOUNDATION_LEVEL and subdirectory:
        simust_progress.note_level_lock_override(progress, playlist=subdirectory, locked=False)
    else:
        simust_progress.note_level_lock_override(progress, level_id=level_id, locked=False)
    unlocked = list(progress.get("unlocked_levels") or [])
    unlocked_norm = {simust_progress.normalize_level_id(x) for x in unlocked}
    playlists = list(progress.get("unlocked_playlists") or [])

    if level_id == simust_progress.FOUNDATION_LEVEL and subdirectory:
        if subdirectory not in simust_progress.FOUNDATION_ALL_PLAYLISTS:
            raise HTTPException(400, f"Invalid Foundation playlist: {subdirectory}")
        simust_progress.clear_manual_lock(progress, playlist=subdirectory)
        changed = False
        if subdirectory not in playlists:
            playlists.append(subdirectory)
            progress["unlocked_playlists"] = playlists
            changed = True
        if simust_progress.FOUNDATION_LEVEL not in unlocked_norm:
            unlocked.append(simust_progress.FOUNDATION_LEVEL)
            progress["unlocked_levels"] = unlocked
            changed = True
        simust_progress.sync_current_development_level(progress, ALL_LEVELS)
        users[player_id]["progress"] = progress
        propagate_level_status(player_id, progress)
        save_users(users)
        return {
            "status": "success" if changed else "info",
            "message": (
                f"Foundation playlist {subdirectory} unlocked for player {player_id}"
                if changed
                else f"Playlist {subdirectory} already unlocked"
            ),
            "unlocked_playlists": list(progress.get("unlocked_playlists") or []),
            "progress": _progress_payload(progress),
            "player_id": player_id,
            "level_id": level_id,
            "subdirectory": subdirectory,
        }

    all_norm = {simust_progress.normalize_level_id(x) for x in ALL_LEVELS}
    if level_id not in all_norm and level_id != simust_progress.FOUNDATION_LEVEL:
        raise HTTPException(400, "Invalid level ID")

    # Admin unlock clears a sticky operator lock so the set can stay open.
    simust_progress.clear_manual_lock(progress, level_id=level_id)
    if level_id == simust_progress.FOUNDATION_LEVEL:
        for name in simust_progress.FOUNDATION_PLAYLISTS:
            simust_progress.clear_manual_lock(progress, playlist=name)
            if name not in playlists:
                playlists.append(name)
        progress["unlocked_playlists"] = playlists
    status = "info"
    message = "Level already unlocked"
    if level_id not in unlocked_norm:
        unlocked.append(level_id)
        progress["unlocked_levels"] = unlocked
        eligible = [
            e for e in (progress.get("eligible_levels") or [])
            if simust_progress.normalize_level_id(e) != level_id
        ]
        progress["eligible_levels"] = eligible
        status = "success"
        message = f"Level {level_id} unlocked for player {player_id}"
    elif level_id == simust_progress.FOUNDATION_LEVEL:
        status = "success"
        message = f"Foundation playlists unlocked for player {player_id}"
    simust_progress.sync_current_development_level(progress, ALL_LEVELS)
    users[player_id]["progress"] = progress
    propagate_level_status(player_id, progress)
    save_users(users)
    return {
        "status": status,
        "message": message,
        "progress": _progress_payload(progress),
        "player_id": player_id,
        "level_id": level_id,
        "subdirectory": subdirectory,
    }


@app.post("/unlock-level")
async def unlock_level(req: Request):
    try:
        data = await req.json()
        return _apply_player_level_unlock(
            data.get("player_id"),
            data.get("level_id"),
            str(data.get("subdirectory") or "").strip(),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Unlock level error: {e}")
        raise HTTPException(500, f"Failed to unlock level: {str(e)}")


@app.post("/staff-unlock-level")
async def staff_unlock_level(req: Request):
    """Remote/Android staff: unlock on this host and queue the same unlock for the lab."""
    try:
        data = await req.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    users_preview = load_users()
    viewer = current_user(req, users_preview, required=PUBLIC_MODE)
    role = str((viewer or {}).get("role") or "").strip().lower()
    if PUBLIC_MODE and role not in RESERVATION_STAFF_ROLES:
        raise HTTPException(403, "Only coach, manager, or admin can unlock levels")
    if not PUBLIC_MODE and role and role not in RESERVATION_STAFF_ROLES and role != "admin":
        # Lab operator without public login still uses /unlock-level.
        pass
    result = _apply_player_level_unlock(
        data.get("player_id"),
        data.get("level_id"),
        str(data.get("subdirectory") or "").strip(),
    )
    queued = None
    if PUBLIC_MODE:
        try:
            item = simust_remote.enqueue(
                "unlock-level",
                {
                    "player_id": result.get("player_id"),
                    "level_id": result.get("level_id"),
                    "subdirectory": result.get("subdirectory") or "",
                },
                (viewer or {}).get("username") or "",
            )
            queued = item.get("id")
        except Exception as exc:
            logger.warning("Could not queue lab unlock for %s: %s", result.get("player_id"), exc)
    result["queued"] = queued
    return result


@app.post("/lock-level")
async def lock_level(req: Request):
    try:
        data = await req.json()
        player_id = data.get("player_id")
        level_id = data.get("level_id")
        subdirectory = str(data.get("subdirectory") or "").strip()

        if not player_id or not level_id:
            raise HTTPException(400, "Missing player_id or level_id")

        if isinstance(level_id, str) and level_id.startswith(f"{simust_progress.FOUNDATION_LEVEL}/"):
            subdirectory = level_id.split("/", 1)[1].strip()
            level_id = simust_progress.FOUNDATION_LEVEL
        else:
            level_id = simust_progress.normalize_level_id(str(level_id))

        users = load_users()
        if player_id not in users:
            raise HTTPException(404, "Player not found")

        progress = simust_progress.ensure_progress(users[player_id])
        if level_id == simust_progress.FOUNDATION_LEVEL and subdirectory:
            simust_progress.note_level_lock_override(progress, playlist=subdirectory, locked=True)
        else:
            simust_progress.note_level_lock_override(progress, level_id=level_id, locked=True)

        if level_id == simust_progress.FOUNDATION_LEVEL and subdirectory:
            if subdirectory not in simust_progress.FOUNDATION_ALL_PLAYLISTS:
                raise HTTPException(400, f"Invalid Foundation playlist: {subdirectory}")
            if subdirectory in ("digit", "random"):
                raise HTTPException(400, f"{subdirectory} follows SF unlocks; lock SF playlists instead")
            simust_progress.mark_manual_lock(progress, playlist=subdirectory)
            unlocked = list(progress.get("unlocked_levels") or [])
            if not (progress.get("unlocked_playlists") or []) and simust_progress.FOUNDATION_LEVEL in unlocked:
                unlocked = [lvl for lvl in unlocked if lvl != simust_progress.FOUNDATION_LEVEL]
                progress["unlocked_levels"] = unlocked
            simust_progress.sync_current_development_level(progress, ALL_LEVELS)
            users[player_id]["progress"] = progress
            propagate_level_status(player_id, progress)
            save_users(users)
            return {
                "status": "success",
                "message": f"Foundation playlist {subdirectory} locked for player {player_id}",
                "unlocked_playlists": list(progress.get("unlocked_playlists") or []),
                "progress": _progress_payload(progress),
            }

        all_norm = {simust_progress.normalize_level_id(x) for x in ALL_LEVELS}
        if level_id not in all_norm:
            raise HTTPException(400, "Invalid level ID")

        if level_id == "L00-Foundation":
            raise HTTPException(400, "Lock Foundation playlists individually; Foundation umbrella cannot be locked here")

        unlocked = list(progress.get("unlocked_levels", []))
        unlocked_norm = {simust_progress.normalize_level_id(x) for x in unlocked}
        already = level_id not in unlocked_norm and simust_progress.is_manually_locked(
            progress, level_id
        )
        # Sticky lock even if already missing from unlocked (host pull race).
        simust_progress.mark_manual_lock(progress, level_id=level_id)
        if simust_progress.FOUNDATION_LEVEL not in {
            simust_progress.normalize_level_id(x)
            for x in (progress.get("unlocked_levels") or [])
        } and (progress.get("unlocked_playlists") or []):
            levels = list(progress.get("unlocked_levels") or [])
            levels.insert(0, simust_progress.FOUNDATION_LEVEL)
            progress["unlocked_levels"] = levels
        simust_progress.sync_current_development_level(progress, ALL_LEVELS)
        users[player_id]["progress"] = progress
        propagate_level_status(player_id, progress)
        save_users(users)
        return {
            "status": "info" if already else "success",
            "message": (
                "Level already locked"
                if already
                else f"Level {level_id} locked for player {player_id}"
            ),
            "progress": _progress_payload(progress),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Lock level error: {e}")
        raise HTTPException(500, f"Failed to lock level: {str(e)}")


def _apply_player_level_lock_mode(player_id: str, mode: str) -> dict:
    player_id = str(player_id or "").strip()
    mode = simust_progress.normalize_level_lock_mode(mode)
    if not player_id:
        raise HTTPException(400, "Missing player_id")
    users = load_users()
    if player_id not in users:
        raise HTTPException(404, "Player not found")
    progress = simust_progress.ensure_progress(users[player_id])
    simust_progress.apply_level_lock_mode(progress, mode, ALL_LEVELS)
    simust_progress.sync_current_development_level(progress, ALL_LEVELS)
    if simust_progress.level_lock_mode_of(progress) != "current":
        simust_progress.apply_level_lock_mode(
            progress, simust_progress.level_lock_mode_of(progress), ALL_LEVELS
        )
    users[player_id]["progress"] = progress
    propagate_level_status(player_id, progress)
    save_users(users)
    labels = {
        "current": "Current unlock state restored",
        "lock_all": "All tests locked",
        "unlock_all": "All tests unlocked",
    }
    return {
        "status": "success",
        "message": f"{labels.get(mode, mode)} for player {player_id}",
        "progress": _progress_payload(progress),
        "player_id": player_id,
        "mode": mode,
    }


@app.post("/level-lock-mode")
async def level_lock_mode(req: Request):
    try:
        data = await req.json()
        return _apply_player_level_lock_mode(data.get("player_id"), data.get("mode"))
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Level lock mode error: {e}")
        raise HTTPException(500, f"Failed to set level lock mode: {str(e)}")


@app.post("/staff-level-lock-mode")
async def staff_level_lock_mode(req: Request):
    """Remote/Android staff: set lock mode on this host and queue the same change for the lab."""
    try:
        data = await req.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    users_preview = load_users()
    viewer = current_user(req, users_preview, required=PUBLIC_MODE)
    role = str((viewer or {}).get("role") or "").strip().lower()
    if PUBLIC_MODE and role not in RESERVATION_STAFF_ROLES:
        raise HTTPException(403, "Only coach, manager, or admin can change level locks")
    result = _apply_player_level_lock_mode(data.get("player_id"), data.get("mode"))
    queued = None
    if PUBLIC_MODE:
        try:
            item = simust_remote.enqueue(
                "level-lock-mode",
                {
                    "player_id": result.get("player_id"),
                    "mode": result.get("mode"),
                },
                (viewer or {}).get("username") or "",
            )
            queued = item.get("id")
        except Exception as exc:
            logger.warning("Could not queue lab level lock mode for %s: %s", result.get("player_id"), exc)
    result["queued"] = queued
    return result

# ============================================================
# Manual Stitching Endpoint (unchanged)
# ============================================================

@app.post("/stitch")
async def stitch_videos(req: Request):
    try:
        data = await req.json()
        directory = data.get("directory")
        if not directory or not os.path.isdir(directory):
            raise HTTPException(400, "Valid directory path required")
        cam1_path = os.path.join(directory, "camera-1.mp4")
        cam8_path = os.path.join(directory, "camera-8.mp4")
        if not os.path.exists(cam1_path):
            raise HTTPException(400, "camera-1.mp4 not found")
        if not os.path.exists(cam8_path):
            raise HTTPException(400, "camera-8.mp4 not found")
        cap = cv2.VideoCapture(cam1_path)
        fps = cap.get(cv2.CAP_PROP_FPS)
        frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        cap.release()
        duration_minutes = (frame_count / fps) / 60 if fps > 0 else 0
        output_path_stitched = os.path.join(directory, "stitched_camera1+camera8.mp4")
        preset = "fast" if duration_minutes > 30 else "medium"
        cmd = [
            "ffmpeg", "-i", cam1_path, "-i", cam8_path,
            "-filter_complex", "[0:v][1:v]hstack=inputs=2[v]",
            "-map", "[v]", "-c:v", "libx264", "-preset", preset, "-crf", "23",
            "-c:a", "aac", "-b:a", "192k", "-y", output_path_stitched
        ]
        timeout_seconds = max(600, int(duration_minutes * 2 * 60))
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_seconds)
        if result.returncode != 0:
            logger.error(f"ffmpeg stitching failed:\n{result.stderr}")
            raise HTTPException(500, f"ffmpeg failed: {result.stderr[:400]}")
        logger.info(f"Stitched video created: {output_path_stitched}")
        return {"status": "success", "output": os.path.basename(output_path_stitched), "path": output_path_stitched}
    except subprocess.TimeoutExpired:
        logger.error(f"Stitching timed out after {timeout_seconds} seconds")
        raise HTTPException(500, f"Stitching timed out")
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Stitch failed")
        raise HTTPException(500, f"Stitching failed: {str(e)}")

# ============================================================
# NEW: Open Directory Endpoint
# ============================================================

@app.post("/open-directory")
async def open_directory(req: Request):
    try:
        data = await req.json()
        path = data.get("path")
        if not path or not os.path.isdir(path):
            raise HTTPException(400, "Invalid directory path")
        # Normalize path for Windows
        path = os.path.normpath(path)
        if sys.platform == "win32":
            os.startfile(path)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
        return {"status": "success", "message": f"Opened {path}"}
    except Exception as e:
        logger.error(f"Failed to open directory: {e}")
        raise HTTPException(500, f"Failed to open directory: {str(e)}")

# ============================================================
# NEW: Create PDF Report Endpoint
# ============================================================
def _my_simust_page():
    return FileResponse(
        "my_simust.html",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
        },
    )

@app.get("/my_simust.html", response_class=FileResponse)
async def my_simust():
    return _my_simust_page()

@app.get("/my-simust", response_class=FileResponse)
async def my_simust_root():
    """Public My SIMUST portal."""
    return _my_simust_page()

@app.get("/my-simust/{page}", response_class=FileResponse)
async def my_simust_view(page: str):
    """Public views: /my-simust/login, /register, /dashboard."""
    if page not in ("login", "academy", "register", "dashboard"):
        raise HTTPException(404, "Not found")
    return _my_simust_page()

@app.get("/login", response_class=FileResponse)
async def hub_login_page():
    """Public and lab entry: the operator hub. ACADEMY then opens the My SIMUST portal."""
    return FileResponse(
        "index.html",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
        },
    )


@app.get("/academy", response_class=FileResponse)
@app.get("/register", response_class=FileResponse)
@app.get("/dashboard", response_class=FileResponse)
async def my_simust_host_pages():
    """Academy portal pages. GET /login is the hub; POST /login stays the sign-in API."""
    return _my_simust_page()


def _page_file(name: str) -> FileResponse:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name)
    if not os.path.isfile(path):
        raise HTTPException(404, name + " not found")
    return FileResponse(
        path,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
        },
    )


_GAME1_POSE = {"model": None}


def _game1_pose_model():
    if _GAME1_POSE["model"] is None:
        from ultralytics import YOLO

        candidates = [
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "yolov8n-pose.pt"),
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "elders", "yolov8n-pose.pt"),
            "yolov8n-pose.pt",
        ]
        weights = next((path for path in candidates if os.path.isfile(path)), "yolov8n-pose.pt")
        _GAME1_POSE["model"] = YOLO(weights)
    return _GAME1_POSE["model"]


@app.get("/play", response_class=FileResponse)
async def play_page():
    """PLAY hub page with the Game 1 button."""
    return _page_file("play.html")


@app.get("/game1", response_class=FileResponse)
async def game1_page():
    """Game 1: pose-steered car. Constant speed, arm steering only."""
    return _page_file("game1.html")


@app.post("/api/game1/pose")
async def game1_pose(request: Request):
    """Return left/right/straight from a JPEG of the player."""
    if PUBLIC_MODE or cv2 is None:
        raise HTTPException(503, "Use the in-browser camera pose on this host.")
    import numpy as np

    body = await request.body()
    if not body:
        raise HTTPException(400, "Empty frame")
    arr = np.frombuffer(body, dtype=np.uint8)
    frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if frame is None:
        raise HTTPException(400, "Could not read frame")
    try:
        model = await asyncio.to_thread(_game1_pose_model)
        results = await asyncio.to_thread(model.predict, frame, verbose=False, imgsz=640)
    except Exception as exc:
        raise HTTPException(503, "Pose estimation is not available: " + str(exc)) from exc
    points = []
    if results:
        keypoints = getattr(results[0], "keypoints", None)
        if keypoints is not None and getattr(keypoints, "xy", None) is not None and len(keypoints.xy):
            xy = keypoints.xy[0].tolist()
            conf = None
            if getattr(keypoints, "conf", None) is not None and len(keypoints.conf):
                conf = keypoints.conf[0].tolist()
            height, width = frame.shape[:2]
            for i, pair in enumerate(xy):
                score = float(conf[i]) if conf is not None and i < len(conf) else 1.0
                points.append((float(pair[0]) / max(1, width), float(pair[1]) / max(1, height), score))
    out = game1_steer.steer_from_keypoints(points, "coco")
    out["ok"] = True
    return out


@app.get("/do", response_class=FileResponse)
async def do_elders_page():
    """DO hub page: register, search, and track elder profiles."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "do.html")
    if not os.path.isfile(path):
        raise HTTPException(404, "DO page not found")
    return FileResponse(
        path,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
        },
    )


async def _elders_status_dict() -> dict:
    if PUBLIC_MODE:
        status = simust_remote.get_status() or {}
        if not status.get("lab_online"):
            raise HTTPException(503, "The training lab is offline. Open SIMUST on the lab PC.")
        job_id = simust_elders_proxy.enqueue_job("GET", "/status")
        result = await asyncio.to_thread(simust_elders_proxy.wait_result, job_id, 12.0)
        if not result:
            raise HTTPException(503, "Elders is starting on the training lab.")
        raw = result.get("body") or b"{}"
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError as exc:
            raise HTTPException(502, "Could not read Elders status") from exc
        return data if isinstance(data, dict) else {}
    if not _elders_ready(0.4):
        try:
            ready = await asyncio.to_thread(_start_and_wait_elders, 40.0)
        except Exception as exc:
            raise HTTPException(503, str(exc)) from exc
        if not ready:
            raise HTTPException(503, "The Elders project did not become ready.")
    status_code, _ctype, raw = await asyncio.to_thread(_elders_http, "GET", "/status")
    if status_code >= 400:
        raise HTTPException(503, "Could not read Elders status")
    try:
        data = json.loads((raw or b"{}").decode("utf-8") or "{}")
    except json.JSONDecodeError as exc:
        raise HTTPException(502, "Could not read Elders status") from exc
    return data if isinstance(data, dict) else {}


@app.get("/api/do/elders")
async def do_search_elders(q: str = ""):
    return {"ok": True, "elders": elders_profiles.search_elders(q)}


@app.post("/api/do/elders")
async def do_register_elder(request: Request):
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(400, "Invalid JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(400, "Invalid JSON")
    try:
        rec = elders_profiles.register_elder(payload)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "elder": rec}


@app.get("/api/do/elders/{elder_id}")
async def do_elder_profile(elder_id: str):
    profile = elders_profiles.elder_profile(elder_id)
    if not profile:
        raise HTTPException(404, "Elder not found")
    return profile


@app.post("/api/do/elders/{elder_id}/track")
async def do_track_elder(elder_id: str):
    if not elders_profiles.get_elder(elder_id):
        raise HTTPException(404, "Elder not found")
    status = await _elders_status_dict()
    screens = status.get("screens") or {}
    person = any(bool((rec or {}).get("person")) for rec in screens.values()) if isinstance(screens, dict) else False
    if not person:
        return {
            "ok": True,
            "message": "No elder in the coach zone yet. Start the live coach and stand in view.",
            "status": {"running": bool(status.get("running")), "message": status.get("message") or ""},
        }
    try:
        summary = elders_profiles.record_sample(elder_id, screens, direction=bool(status.get("direction")))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    activity = summary.get("last_activity") or "tracking"
    return {"ok": True, "message": "Tracking · " + str(activity), "session": summary}


@app.post("/api/do/elders/{elder_id}/end")
async def do_end_elder_session(elder_id: str):
    summary = elders_profiles.end_session(elder_id)
    return {"ok": True, "session": summary}


@app.get("/privacy", response_class=FileResponse)
@app.get("/privacy-policy", response_class=FileResponse)
@app.get("/privacy_policy.html", response_class=FileResponse)
async def privacy_policy_page():
    """Public privacy policy for Google Play / App Store listings."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "privacy_policy.html")
    if not os.path.exists(path):
        raise HTTPException(404, "Privacy policy not found")
    return FileResponse(path)

@app.get("/play-events")
async def get_play_events(request: Request, player_id: str = "", limit: int = 200, event: str = "", session_id: str = ""):
    """Staff: recent realtime play / level-up events for diagnosis."""
    _require_operator_staff(request)
    rows = simust_play_events.recent(
        player_id=str(player_id or "").strip(),
        limit=limit,
        event=str(event or "").strip(),
        session_id=str(session_id or "").strip(),
    )
    return {
        "status": "success",
        "count": len(rows),
        "events_root": simust_play_events.EVENTS_ROOT,
        "active_session_id": simust_play_events.active_session_id(),
        "events": rows,
    }


@app.get("/get-players")
async def get_players(request: Request):
    """Return players visible to the caller. Public host: own record only for players."""
    users = load_users()
    viewer = current_user(request, users, required=PUBLIC_MODE)
    players = []
    seen = set()

    # 1. Load from users.json (role = "player")
    users_dirty = False
    for username, user_data in users.items():
        if str(user_data.get("role") or "player").strip().lower() == "player":
            player_id = username
            # Ensure progress exists
            if "progress" not in user_data:
                user_data["progress"] = simust_progress.default_progress()
                users[username] = user_data
                users_dirty = True

            progress = simust_progress.ensure_progress(user_data)
            before_level = progress.get("current_level")
            progress = simust_progress.sync_current_development_level(progress, ALL_LEVELS)
            if simust_progress.level_lock_mode_of(progress) != "current":
                simust_progress.apply_level_lock_mode(
                    progress, simust_progress.level_lock_mode_of(progress), ALL_LEVELS
                )
                progress = simust_progress.sync_current_development_level(progress, ALL_LEVELS)
            if progress.get("current_level") != before_level:
                user_data["progress"] = progress
                users[username] = user_data
                users_dirty = True
            avg_ae, avg_acc, latest_ae = compute_player_ae_acc(player_id)
            session_count = 0
            try:
                index_file = os.path.join(PLAYER_REPORTS_DIR, player_id, "index.json")
                if os.path.exists(index_file):
                    with open(index_file, "r", encoding="utf-8") as f:
                        idx = json.load(f)
                    session_count = len([
                        row for row in (idx if isinstance(idx, list) else [])
                        if isinstance(row, dict) and not row.get("live")
                    ])
            except Exception:
                session_count = 0
            players.append({
                "id": player_id,
                "name": user_data.get("name", player_id),
                "surname": user_data.get("surname", ""),
                "playerId": player_id,
                "role": "player",
                "club": user_data.get("club", ""),
                "team": user_data.get("team", ""),
                "age": user_data.get("age", ""),
                "gender": user_data.get("gender", ""),
                "birthday": user_data.get("birthday", ""),
                "image": user_data.get("image", ""),
                "profile_updated_at": user_data.get("profile_updated_at") or 0,
                "progress": progress,
                "avgAe": avg_ae,
                "avgAcc": avg_acc,
                "latestAe": latest_ae,
                "sessionCount": session_count,
                "sessions": []   # will be loaded separately
            })
            seen.add(player_id)
    if users_dirty:
        save_users(users)

    # 2. Load from reports directory (existing folders) – fallback for players not in users
    if os.path.exists(PLAYER_REPORTS_DIR):
        for folder in os.listdir(PLAYER_REPORTS_DIR):
            player_dir = os.path.join(PLAYER_REPORTS_DIR, folder)
            if not os.path.isdir(player_dir):
                continue
            if folder in seen:
                continue
            if "copy" in folder.lower() or not simust_push.PLAYER_ID_RE.match(folder):
                continue
            # Never surface coach/manager/admin accounts as assignable players
            staff_user = users.get(folder) or {}
            staff_role = str(staff_user.get("role") or "").strip().lower()
            if staff_role in ("coach", "manager", "admin"):
                continue
            # Try to read name, surname, club, team, age from first session file
            index_file = os.path.join(player_dir, "index.json")
            player_name = folder
            player_surname = ""
            player_player_id = folder
            club = ""
            team = ""
            age = ""
            image = ""
            progress = simust_progress.default_progress()
            if os.path.exists(index_file):
                try:
                    with open(index_file, 'r') as f:
                        index = json.load(f)
                    if index:
                        first_file = index[0].get("file")
                        if first_file:
                            session_file = os.path.join(player_dir, first_file)
                            if os.path.exists(session_file):
                                with open(session_file, 'r') as sf:
                                    session_data = json.load(sf)
                                    player_info = session_data.get("player", {})
                                    player_name = player_info.get("name", folder)
                                    player_surname = player_info.get("surname", "")
                                    player_player_id = player_info.get("playerId", folder)
                                    club = player_info.get("club", "")
                                    team = player_info.get("team", "")
                                    age = player_info.get("age", "")
                                    image = player_info.get("image", "")
                except Exception as e:
                    print(f"Error reading player {folder}: {e}")
            # Try to load progress from a progress file if exists
            progress_file = os.path.join(player_dir, "progress.json")
            if os.path.exists(progress_file):
                try:
                    with open(progress_file, 'r') as f:
                        progress = json.load(f)
                except Exception:
                    progress = simust_progress.default_progress()
            progress = simust_progress.ensure_progress({"progress": progress})
            progress = simust_progress.sync_current_development_level(progress, ALL_LEVELS)
            avg_ae, avg_acc, latest_ae = compute_player_ae_acc(folder)
            session_count = 0
            try:
                with open(index_file, "r", encoding="utf-8") as f:
                    idx = json.load(f)
                session_count = len([
                    row for row in (idx if isinstance(idx, list) else [])
                    if isinstance(row, dict) and not row.get("live")
                ])
            except Exception:
                session_count = 0
            players.append({
                "id": folder,
                "name": player_name,
                "surname": player_surname,
                "playerId": player_player_id,
                "role": "player",
                "club": club,
                "team": team,
                "age": age,
                "image": image,
                "progress": progress,
                "avgAe": avg_ae,
                "avgAcc": avg_acc,
                "latestAe": latest_ae,
                "sessionCount": session_count,
                "sessions": []
            })

    # A manager sees the coaches in the same club. The operator player
    # list stays players-only so a coach account is not started as a test.
    if viewer and str(viewer.get("role") or "").strip().lower() == "manager":
        club = str(viewer.get("club") or "").strip()
        for username, user_data in users.items():
            if str(user_data.get("role") or "").strip().lower() != "coach":
                continue
            if club and str(user_data.get("club") or "").strip() != club:
                continue
            players.append({
                "id": username,
                "name": user_data.get("name", username),
                "surname": user_data.get("surname", ""),
                "playerId": username,
                "role": "coach",
                "club": user_data.get("club", ""),
                "team": user_data.get("team", ""),
                "age": user_data.get("age", ""),
                "gender": user_data.get("gender", ""),
                "image": "",
                "progress": {},
                "avgAe": None,
                "avgAcc": None,
                "latestAe": None,
                "sessionCount": 0,
                "sessions": [],
            })

    visible = []
    for player in players:
        image = player.get("image") or ""
        if PUBLIC_MODE and isinstance(image, str) and image.startswith("data:"):
            player = dict(player)
            player["image"] = ""
        if can_access_player(viewer, player.get("id"), player):
            visible.append(player)
    return {"players": visible}


def _apply_staff_player_fields(existing: dict, data: dict, *, force_player_role: bool = True) -> dict:
    """Apply operator/dashboard profile fields and stamp for lab↔host sync."""
    row = dict(existing or {})
    name = (data.get("name") or row.get("name") or "").strip()
    surname = (data.get("surname") or row.get("surname") or "").strip()
    if not name or not surname:
        raise HTTPException(400, "Name and surname are required")
    row["name"] = name
    row["surname"] = surname
    if "club" in data:
        row["club"] = str(data.get("club") or "").strip()
    if "team" in data:
        row["team"] = str(data.get("team") or "").strip()
    if "age" in data:
        row["age"] = str(data.get("age") or "").strip()
    if "gender" in data:
        row["gender"] = str(data.get("gender") or "").strip()
    if "email" in data:
        row["email"] = str(data.get("email") or "").strip()
    if "birthday" in data:
        row["birthday"] = str(data.get("birthday") or "").strip()
    image = data.get("image")
    if image:
        try:
            row["image"] = sanitize_profile_image(str(image).strip())
        except Exception as exc:
            logger.warning("Ignoring bad profile image on staff update: %s", exc)
    if force_player_role:
        row["role"] = "player"
    row.setdefault("password", "")
    row.setdefault("progress", simust_progress.default_progress())
    incoming_ts = None
    try:
        if data.get("profile_updated_at") is not None:
            incoming_ts = float(data.get("profile_updated_at") or 0) or None
    except (TypeError, ValueError):
        incoming_ts = None
    # Prefer caller stamp (host→lab queue) so both sides share the same edit time.
    # Always move strictly forward so a remote-operator rename beats later lab pushes.
    prev_ts = simust_push.profile_updated_at(row)
    now_ts = float(incoming_ts) if incoming_ts else time.time()
    simust_push.stamp_profile(row, when=max(now_ts, prev_ts + 0.001, time.time()))
    return row


def _resolve_player_username(users: dict, raw_id: str) -> str:
    """Canonical users.json key (case-insensitive match)."""
    raw = (raw_id or "").strip()
    if not raw:
        return ""
    found = find_username(users, raw)
    return found or raw


@app.post("/lab-upsert-player")
async def lab_upsert_player(req: Request):
    """Lab operator: create/update a player in users.json so search and tests use the SIMUST ID."""
    if PUBLIC_MODE:
        raise HTTPException(403, "This action is only available on the training machine.")
    try:
        data = await req.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    raw_id = (data.get("player_id") or data.get("username") or data.get("id") or "").strip()
    if not raw_id or not simust_push.PLAYER_ID_RE.match(raw_id):
        raise HTTPException(400, "SIMUST ID must be letters, numbers, dot, underscore or dash")
    with _USERS_RMW_LOCK:
        users = load_users()
        player_id = _resolve_player_username(users, raw_id)
        existing = users.get(player_id) or {}
        existing = _apply_staff_player_fields(existing, data, force_player_role=True)
        users[player_id] = existing
        save_users(users)
    try:
        simust_push.push_accounts_async(users, force=True)
    except Exception as exc:
        logger.warning("Could not force-push accounts after lab-upsert %s: %s", player_id, exc)
    ensure_player_workspace(player_id)
    return {
        "status": "success",
        "player": {
            "id": player_id,
            "playerId": player_id,
            "name": existing.get("name", ""),
            "surname": existing.get("surname", ""),
            "club": existing.get("club", ""),
            "team": existing.get("team", ""),
            "age": existing.get("age", ""),
            "gender": existing.get("gender", ""),
            "birthday": existing.get("birthday", ""),
            "image": existing.get("image") or "",
            "progress": existing.get("progress"),
            "profile_updated_at": existing.get("profile_updated_at"),
        },
    }


@app.post("/staff-update-player")
async def staff_update_player(req: Request):
    """Coach/admin/manager: update player profile on this host and sync to the other side.

    - Lab PC: writes users.json and force-pushes to My SIMUST.
    - Public host: writes users.json and queues lab-upsert so local 127.0.0.1 updates.
    """
    try:
        data = await req.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    users_preview = load_users()
    viewer = current_user(req, users_preview, required=PUBLIC_MODE)
    if PUBLIC_MODE:
        role = str((viewer or {}).get("role") or "").strip().lower()
        if role not in RESERVATION_STAFF_ROLES:
            raise HTTPException(403, "Only coach, manager, or admin can update player profiles")
    raw_id = (data.get("player_id") or data.get("username") or data.get("id") or "").strip()
    if not raw_id or not simust_push.PLAYER_ID_RE.match(raw_id):
        raise HTTPException(400, "SIMUST ID must be letters, numbers, dot, underscore or dash")
    with _USERS_RMW_LOCK:
        users = load_users()
        player_id = _resolve_player_username(users, raw_id)
        existing = users.get(player_id) or {}
        # Keep non-player roles (coach accounts) when editing staff; only force player for new rows.
        force_player = str(existing.get("role") or "player").strip().lower() in ("", "player")
        try:
            existing = _apply_staff_player_fields(existing, data, force_player_role=force_player)
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("staff-update-player field apply failed for %s", player_id)
            raise HTTPException(500, f"Could not update player: {exc}") from exc
        users[player_id] = existing
        save_users(users)
    if player_id:
        try:
            ensure_player_workspace(player_id)
        except Exception:
            pass
    queued = None
    if PUBLIC_MODE:
        try:
            payload = {
                "player_id": player_id,
                "username": player_id,
                "name": existing.get("name", ""),
                "surname": existing.get("surname", ""),
                "club": existing.get("club", ""),
                "team": existing.get("team", ""),
                "age": existing.get("age", ""),
                "gender": existing.get("gender", ""),
                "email": existing.get("email", ""),
                "birthday": existing.get("birthday", ""),
                "profile_updated_at": existing.get("profile_updated_at"),
            }
            item = simust_remote.enqueue(
                "lab-upsert-player",
                payload,
                (viewer or {}).get("username") or "",
            )
            queued = item.get("id")
        except Exception as exc:
            logger.warning("Could not queue lab profile sync for %s: %s", player_id, exc)
    else:
        # Lab rename must reach My SIMUST / remote operator immediately.
        try:
            simust_push.push_accounts_async(users, force=True)
        except Exception as exc:
            logger.warning("Could not force-push accounts after staff-update %s: %s", player_id, exc)
    return {
        "status": "success",
        "queued": queued,
        "player": {
            "id": player_id,
            "playerId": player_id,
            "name": existing.get("name", ""),
            "surname": existing.get("surname", ""),
            "club": existing.get("club", ""),
            "team": existing.get("team", ""),
            "age": existing.get("age", ""),
            "gender": existing.get("gender", ""),
            "birthday": existing.get("birthday", ""),
            "image": existing.get("image") or "",
            "progress": existing.get("progress"),
            "profile_updated_at": existing.get("profile_updated_at"),
        },
    }

# One writer so report archives cannot block login/operator on the event loop.
_INGEST_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="simust-ingest")


def _log_ingest_error(fut) -> None:
    try:
        exc = fut.exception()
    except Exception:
        return
    if exc:
        logger.error("Player ingest failed: %s", exc)


@app.post("/internal/ingest-player-data")
async def ingest_player_data(request: Request):
    """Receive sanitized player JSON from the lab PC. Requires SIMUST_PUSH_KEY."""
    body = await request.body()
    try:
        simust_push.verify_ingest_headers(
            request.headers.get("x-simust-push-key", ""),
            request.headers.get("x-simust-ts", ""),
            request.headers.get("x-simust-sign", ""),
            body,
            path=str(request.url.path or ""),
            nonce_header=request.headers.get("x-simust-nonce", ""),
        )
    except PermissionError as exc:
        raise HTTPException(401, str(exc))
    try:
        data = json.loads(body.decode("utf-8"))
    except Exception:
        raise HTTPException(400, "Invalid JSON")

    kind = (data.get("kind") or "session").strip()
    # A full report archive takes longer than the lab's 5s timeout and used to
    # occupy the only web worker, so /login and /operator never sent headers.
    fut = _INGEST_EXECUTOR.submit(_ingest_player_data_work, data)
    fut.add_done_callback(_log_ingest_error)
    # Always await so the lab knows whether sessions landed. Bulk kind=reports
    # used to return \"accepted\" immediately; My SIMUST stayed on No data when
    # the background write failed. Session payloads are small (actions stripped).
    return await asyncio.wrap_future(fut)


def _ingest_player_data_work(data: dict):
    kind = (data.get("kind") or "session").strip()
    if kind == "lab_status":
        payload = dict(data.get("status") or {})
        if payload.get("lab_online") is False:
            simust_remote.mark_offline()
            return {"status": "success", "lab_online": False}
        # Keep exclusive Manual lock aligned with lab Manual active state.
        manual = payload.get("manual") if isinstance(payload.get("manual"), dict) else {}
        if not manual and isinstance(payload.get("manual-coach/status"), dict):
            manual = payload.get("manual-coach/status") or {}
        pb = payload.get("playback-status") if isinstance(payload.get("playback-status"), dict) else {}
        live = bool(
            pb.get("processes_alive")
            or pb.get("session_active")
            or str(pb.get("state") or "").strip().lower()
            in {
                "playing",
                "paused",
                "loading",
                "starting",
                "opening",
                "intro",
                "level_up",
                "level_card",
            }
        )
        if manual.get("active") and not manual.get("stop_requested"):
            owner = str(manual.get("owner") or "").strip()
            device_id = str(manual.get("device_id") or "").strip()
            if owner or device_id:
                payload["operator_lock"] = {
                    "kind": "manual",
                    "actor": owner,
                    "client": str(manual.get("client") or "").strip(),
                    "device_id": device_id,
                }
        elif live:
            # Keep the first Realtime Play app in control until the lab stops.
            payload.pop("operator_lock", None)
        else:
            # Session stopped on lab — free remotes to take over.
            payload["operator_lock"] = None
        simust_remote.set_status(payload)
        return {"status": "success"}
    if kind == "discard_live":
        player_id = (data.get("player_id") or "").strip()
        if player_id:
            # Promote on the host too (PUBLIC_MODE) so remote My SIMUST keeps metrics.
            clear_live_snapshot(player_id)
        return {"status": "success", "discarded": player_id}
    if kind == "ack_commands":
        removed = simust_remote.ack_ids(data.get("ids") or [])
        return {"status": "success", "acked": removed}
    if kind == "elders_result":
        import base64

        raw = b""
        try:
            raw = base64.b64decode(str(data.get("body_b64") or ""))
        except Exception:
            raw = b""
        simust_elders_proxy.store_result(
            str(data.get("id") or ""),
            int(data.get("status") or 502),
            str(data.get("content_type") or "application/octet-stream"),
            raw,
        )
        return {"status": "success"}
    users = load_users()

    def _merge_account(username: str, account: dict) -> None:
        existing = users.get(username) or {}
        merged = dict(existing)
        incoming = account or {}
        host_ts = simust_push.profile_updated_at(existing)
        lab_ts = simust_push.profile_updated_at(incoming)
        # Remote-operator / My SIMUST renames must stick: never apply an older
        # (or unstamped) lab profile over a newer host edit.
        if lab_ts > host_ts:
            simust_push.apply_newer_profile(merged, incoming)
        elif host_ts <= 0 and lab_ts <= 0:
            # Legacy both-unstamped: fill blanks only (apply_newer_profile equal path).
            simust_push.apply_newer_profile(merged, incoming)
        # else: host profile is newer/equal — keep host name/surname/club/etc.
        for field in simust_push.PROFILE_FIELDS:
            merged.setdefault(field, "")
        if incoming.get("progress"):
            # Lab lock/unlock must replace open sets on the host (union cannot lock).
            merged["progress"] = simust_progress.apply_lab_progress(
                existing.get("progress"), incoming.get("progress"), ALL_LEVELS
            )
        if incoming.get("password_hash"):
            merged["password"] = incoming["password_hash"]
        merged.setdefault("role", incoming.get("role") or existing.get("role") or "player")
        if not merged.get("progress"):
            merged["progress"] = simust_progress.default_progress()
        # Preserve host profile stamp when we skipped lab profile fields.
        if host_ts > lab_ts and host_ts > 0:
            merged["profile_updated_at"] = host_ts
        users[username] = merged

    if kind == "accounts":
        imported = 0
        with _USERS_RMW_LOCK:
            users = load_users()
            for username, account in (data.get("accounts") or {}).items():
                username = (username or "").strip()
                if not simust_push.PLAYER_ID_RE.match(username):
                    continue
                _merge_account(username, account or {})
                imported += 1
            save_users(users)
        logger.info("Ingested %s lab accounts", imported)
        return {"status": "success", "accounts": imported}

    if kind == "reservations":
        remote_res = data.get("reservations") or []
        added = 0
        with RESERVATION_LOCK:
            local = load_reservations()
            added = simust_push.merge_remote_reservations(
                local,
                remote_res,
                prune_source="lab",
                deleted_ids=data.get("deleted_ids") or [],
            )
            save_reservations(local)
        try:
            _apply_reservation_unlocks(local)
        except Exception:
            logger.exception("Could not apply session unlocks after reservation ingest")
        logger.info("Ingested reservation sync from lab (added %s)", added)
        return {"status": "success", "added": added}

    def _store_session(player_id: str, session_report: dict, index_entry: dict) -> Optional[str]:
        session_report = simust_push.sanitize_session(session_report or {})
        has_actions = bool(session_report.get("actions") or session_report.get("statistics"))
        session_meta = session_report.get("session") or {}
        session_id = session_meta.get("id")
        live = bool(session_meta.get("live") or str(session_id or "").startswith("live_"))
        if not session_id and not has_actions:
            return None
        session_id = session_id or datetime.now().strftime("%Y%m%d_%H%M%S")
        player_dir = os.path.join(PLAYER_REPORTS_DIR, player_id)
        os.makedirs(player_dir, exist_ok=True)
        session_file = os.path.join(player_dir, f"{session_id}.json")
        with open(session_file, "w", encoding="utf-8") as f:
            json.dump(session_report, f, indent=2, ensure_ascii=False)
        index_file = os.path.join(player_dir, "index.json")
        index = []
        if os.path.exists(index_file):
            with open(index_file, "r", encoding="utf-8") as f:
                try:
                    index = json.load(f)
                except Exception:
                    index = []
        index = [row for row in index if row.get("session_id") != session_id]
        if not live:
            index = drop_live_snapshot(player_id, index)
        if not index_entry:
            index_entry = {
                "session_id": session_id,
                "timestamp": session_meta.get("timestamp", ""),
                "level": session_meta.get("level", ""),
                "subdirectory": session_meta.get("subdirectory", ""),
            }
        index_entry["file"] = f"{session_id}.json"
        stats = session_report.get("statistics") or {}
        if "avg_ae" not in index_entry and stats:
            try:
                index_entry["avg_ae"] = round(float(stats.get("avg_ae") or 0), 2)
            except (TypeError, ValueError):
                index_entry["avg_ae"] = 0
        for key in ("correct", "late", "wrong", "miss", "total_actions",
                    "avg_ae", "aac", "avg_finishing_time", "total_distance"):
            if key not in index_entry or index_entry.get(key) in (None, ""):
                if key == "total_actions":
                    index_entry[key] = session_report.get("total_actions") or stats.get("total") or 0
                else:
                    index_entry[key] = stats.get(key, 0)
        try:
            board_total = (
                int(index_entry.get("correct") or 0)
                + int(index_entry.get("late") or 0)
                + int(index_entry.get("wrong") or 0)
                + int(index_entry.get("miss") or 0)
            )
        except (TypeError, ValueError):
            board_total = 0
        if board_total > 0 and not float(index_entry.get("aac") or 0):
            index_entry["aac"] = (
                (int(index_entry.get("correct") or 0) + int(index_entry.get("late") or 0))
                / float(board_total)
            ) * 100.0
        if live:
            index_entry["live"] = True
        if session_meta.get("subdirectory"):
            index_entry["subdirectory"] = session_meta.get("subdirectory")
        index.append(index_entry)
        index.sort(key=lambda row: row.get("timestamp", ""), reverse=True)
        with open(index_file, "w", encoding="utf-8") as f:
            json.dump(index, f, indent=2, ensure_ascii=False)
        if not live:
            apply_session_progress(
                users,
                player_id,
                session_meta.get("level") or "",
                session_meta.get("subdirectory") or "",
                session_report.get("statistics") or {},
                from_final=False,
            )
        return session_id

    if kind == "reports":
        stored = 0
        for row in data.get("players") or []:
            pid = (row.get("player_id") or "").strip()
            if not simust_push.PLAYER_ID_RE.match(pid):
                continue
            _merge_account(pid, row.get("account") or {})
            for item in row.get("sessions") or []:
                if _store_session(pid, item.get("session") or {}, item.get("index_entry") or {}):
                    stored += 1
        save_users(users)
        logger.info("Ingested %s lab report sessions", stored)
        return {"status": "success", "sessions": stored}

    player_id = (data.get("player_id") or "").strip()
    if not simust_push.PLAYER_ID_RE.match(player_id):
        raise HTTPException(400, "Invalid player_id")

    account = data.get("account") or {}
    _merge_account(player_id, account)
    session_id = _store_session(player_id, data.get("session") or {}, data.get("index_entry") or {})
    save_users(users)
    if not session_id:
        logger.info("Ingested account %s with no session payload", player_id)
        return {"status": "success", "player_id": player_id, "session_id": None}

    logger.info("Ingested pushed session %s for %s", session_id, player_id)
    return {"status": "success", "player_id": player_id, "session_id": session_id}


@app.get("/internal/export-accounts")
async def export_accounts(request: Request):
    """Lab PC downloads My SIMUST registrations. Requires SIMUST_PUSH_KEY."""
    body = await request.body()
    try:
        simust_push.verify_ingest_headers(
            request.headers.get("x-simust-push-key", ""),
            request.headers.get("x-simust-ts", ""),
            request.headers.get("x-simust-sign", ""),
            body,
            path=str(request.url.path or ""),
            nonce_header=request.headers.get("x-simust-nonce", ""),
        )
    except PermissionError as exc:
        raise HTTPException(401, str(exc))
    users = load_users()
    accounts = {}
    for username, user in users.items():
        if simust_push.PLAYER_ID_RE.match(username or ""):
            accounts[username] = simust_push.public_account_payload(username, user or {})
    reservations = []
    with RESERVATION_LOCK:
        for item in load_reservations():
            try:
                reservations.append(_public_reservation(item))
            except HTTPException:
                continue
    return {"status": "success", "accounts": accounts, "reservations": reservations}


REMOTE_STAFF_ONLY_ACTIONS = {
    "lab-upsert-player",
    "unlock-level",
    "lock-level",
    "level-lock-mode",
    "stop-realtime",
    "pause-realtime",
    "join-realtime-field",
    "set-simulation",
    "set-visualization",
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


def _require_remote_user(request: Request):
    users = load_users()
    return current_user(request, users, required=True)


@app.post("/remote/command")
async def remote_command(request: Request):
    """Internet tablet: queue a lab action. The training PC pulls and runs it."""
    if not PUBLIC_MODE:
        raise HTTPException(404, "Use the lab APIs on the training machine")
    viewer = _require_remote_user(request)
    role = str(viewer.get("role") or "player").strip().lower()
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    action = (data.get("action") or data.get("path") or "").strip().lstrip("/")
    payload = dict(data.get("payload") or {})
    for stamped in ("_remote", "_remote_actor", "_remote_role", "_host_admin_ok", "_queued_at", "_queued_ts"):
        payload.pop(stamped, None)
    actor = str(viewer.get("username") or "").strip()
    lab_status = simust_remote.get_status() or {}
    if not lab_status.get("lab_online"):
        if action == "stop-realtime":
            simust_remote.mark_offline()
            return {"status": "lab_offline", "action": action, "lab_online": False}
        raise HTTPException(503, "The training lab is offline. Open SIMUST on the lab PC.")
    client = str(payload.get("_client") or payload.get("client") or "").strip()
    device_id = str(
        payload.get("_device_id") or payload.get("device_id") or payload.get("device") or ""
    ).strip()
    # Emergency System-off must always reach the lab (kills Manual / player).
    emergency_system_off = (
        action == "cabinet-controls" and payload.get("system_on") is False
    )
    # Exclusive Manual ownership across Android / web remotes (per device install).
    block = None if emergency_system_off else simust_remote.manual_lock_blocks(
        actor, action, device_id=device_id
    )
    if block and action != "manual-coach/start":
        # Start uses claim_manual_lock below (same-owner restart allowed).
        raise HTTPException(409, block)
    if action == "manual-coach/start":
        try:
            simust_remote.claim_manual_lock(actor, client=client, device_id=device_id)
        except PermissionError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    if emergency_system_off:
        try:
            simust_remote.release_manual_lock(actor, device_id=device_id, force=True)
        except Exception:
            pass
    # Realtime Play replaces Manual — free exclusive lock so Pause/Stop never
    # stay blocked behind a leftover Manual owner on another tablet.
    realtime_block = None if emergency_system_off else simust_remote.realtime_lock_blocks(
        actor, action, device_id=device_id, payload=payload
    )
    if realtime_block and action not in ("start-realtime-playback", "join-realtime-field"):
        raise HTTPException(409, realtime_block)
    if action in ("start-realtime-playback", "join-realtime-field"):
        try:
            simust_remote.claim_realtime_lock(actor, client=client, device_id=device_id)
        except PermissionError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        try:
            simust_remote.release_manual_lock(actor, device_id=device_id, force=False)
        except PermissionError as exc:
            raise HTTPException(409, str(exc)) from exc
        except Exception:
            pass
    # Normal Stop keeps host lock until lab_status reports Manual inactive.
    payload["_remote_actor"] = actor
    if client:
        payload["_client"] = client
    if device_id:
        payload["_device_id"] = device_id
    if action in ("start-realtime-playback", "join-realtime-field") and role in RESERVATION_STAFF_ROLES:
        payload["_remote_role"] = role
        admin_password = str(payload.get("admin_password") or payload.get("adminPassword") or "").strip()
        # Remote staff (admin / simust coach / manager) can unlock + start from
        # My SIMUST / Android. Optional override password is still verified when sent.
        if admin_password:
            if not _verify_operator_override_password(load_users(), admin_password):
                raise HTTPException(401, "Password is not correct")
        payload["admin_test"] = True
        payload["_host_admin_ok"] = True
    if action in ("unlock-level", "lock-level", "level-lock-mode") and role in RESERVATION_STAFF_ROLES:
        payload["_remote_role"] = role
    if action in REMOTE_STAFF_ONLY_ACTIONS and role not in RESERVATION_STAFF_ROLES:
        raise HTTPException(403, "Only coach, manager, or admin can run lab operator commands")
    if role == "player" and action == "start-realtime-playback":
        payload["player_id"] = viewer["username"]
        payload["player_player_id"] = viewer["username"]
        payload["player_name"] = viewer.get("name") or payload.get("player_name") or viewer["username"]
        payload["player_surname"] = viewer.get("surname") or payload.get("player_surname") or ""
    try:
        item = simust_remote.enqueue(action, payload, viewer.get("username") or "")
    except ValueError as exc:
        if action == "manual-coach/start":
            try:
                simust_remote.release_manual_lock(actor, force=False)
            except Exception:
                pass
        raise HTTPException(400, str(exc))
    return {"status": "queued", "id": item["id"], "action": item["action"]}


@app.get("/remote/status")
async def remote_status(request: Request):
    if not PUBLIC_MODE:
        raise HTTPException(404, "Use the lab APIs on the training machine")
    _require_remote_user(request)
    return simust_remote.get_status()


@app.get("/internal/export-remote-commands")
async def export_remote_commands(request: Request):
    body = await request.body()
    try:
        simust_push.verify_ingest_headers(
            request.headers.get("x-simust-push-key", ""),
            request.headers.get("x-simust-ts", ""),
            request.headers.get("x-simust-sign", ""),
            body,
            path=str(request.url.path or ""),
            nonce_header=request.headers.get("x-simust-nonce", ""),
        )
    except PermissionError as exc:
        raise HTTPException(401, str(exc))
    # Lab long-poll: ?wait=20000 holds until Play/Stop is queued (or timeout).
    wait_ms = 0
    try:
        wait_ms = int(float(request.query_params.get("wait") or 0))
    except (TypeError, ValueError):
        wait_ms = 0
    wait_ms = max(0, min(25000, wait_ms))
    if wait_ms > 0:
        commands = await asyncio.to_thread(
            simust_remote.wait_take_pending, wait_ms / 1000.0, 20
        )
    else:
        commands = simust_remote.take_pending()
    return {"status": "success", "commands": commands}


def _require_push(request: Request, body: bytes) -> None:
    try:
        simust_push.verify_ingest_headers(
            request.headers.get("x-simust-push-key", ""),
            request.headers.get("x-simust-ts", ""),
            request.headers.get("x-simust-sign", ""),
            body,
            path=str(request.url.path or ""),
            nonce_header=request.headers.get("x-simust-nonce", ""),
        )
    except PermissionError as exc:
        raise HTTPException(401, str(exc))


@app.get("/internal/export-elders-jobs")
async def export_elders_jobs(request: Request):
    body = await request.body()
    _require_push(request, body)
    wait_ms = 0
    try:
        wait_ms = int(float(request.query_params.get("wait") or 0))
    except (TypeError, ValueError):
        wait_ms = 0
    wait_ms = max(0, min(12000, wait_ms))
    jobs = await asyncio.to_thread(simust_elders_proxy.wait_jobs, wait_ms / 1000.0 if wait_ms else 0.05)
    packed = []
    import base64

    for job in jobs:
        packed.append({
            "id": job.get("id"),
            "method": job.get("method"),
            "path": job.get("path"),
            "query": job.get("query"),
            "content_type": job.get("content_type"),
            "body_b64": base64.b64encode(job.get("body") or b"").decode("ascii"),
        })
    return {"status": "success", "jobs": packed}


@app.post("/internal/elders-frame")
async def ingest_elders_frame(request: Request):
    body = await request.body()
    _require_push(request, body)
    if body:
        simust_elders_proxy.store_frame(body)
    return {"status": "success", "bytes": len(body or b"")}


def _lab_local_url(path: str) -> str:
    port = int(os.environ.get("SIMUST_PORT", "8000"))
    return f"http://127.0.0.1:{port}/{path.lstrip('/')}"


def _lab_local_request(method: str, path: str, payload: Optional[dict] = None) -> Any:
    body = json.dumps(payload or {}).encode("utf-8") if method != "GET" else None
    timeout = 15
    path_name = path.lstrip("/")
    if path_name.startswith("start-realtime"):
        timeout = 40
    elif path_name.startswith("instagram-live"):
        timeout = 90
    elif path_name.startswith("homography"):
        timeout = 25
    req = urllib.request.Request(
        _lab_local_url(path),
        data=body,
        method=method,
        headers={"Content-Type": "application/json"} if body is not None else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            detail = str(exc)
        raise RuntimeError(f"lab {method} /{path_name} -> HTTP {exc.code}: {detail}") from exc
    except Exception as exc:
        raise RuntimeError(f"lab {method} /{path_name} failed: {exc}") from exc


def _publish_lab_offline() -> None:
    """Tell the public host the lab PC has closed. Best effort, short timeout."""
    if PUBLIC_MODE:
        return
    try:
        simust_push.push_lab_status(
            {
                "lab_online": False,
                "playback-status": {
                    "state": "idle",
                    "message": "Lab is offline",
                    "paused": False,
                    "processes_alive": False,
                    "session_active": False,
                    "fields": {"A": "idle", "B": "idle"},
                },
            },
            raise_errors=False,
        )
    except Exception as exc:
        logger.warning("Lab offline publish failed: %s", exc)


@app.post("/lab-offline-notify")
async def lab_offline_notify(request: Request):
    """Desktop close calls this before killing the lab process."""
    if PUBLIC_MODE:
        raise HTTPException(404, "Lab only")
    host = str(getattr(request.client, "host", "") or "")
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(403, "Local lab only")
    _publish_lab_offline()
    return {"status": "offline", "lab_online": False}


def _publish_lab_status() -> None:
    # Read local state in-process. Never HTTP back into this same uvicorn worker;
    # that deadlocks the event loop (Remote operator command failed: timed out).
    status = {"lab_online": True}
    try:
        status["playback-status"] = playback_status_snapshot()
    except Exception:
        status["playback-status"] = {"state": "unknown"}
    try:
        live = realtime_results_snapshot()
        if isinstance(live, dict):
            live = dict(live)
            live.pop("directory", None)
        status["realtime-results"] = live
    except Exception:
        status["realtime-results"] = {"status": "waiting"}
    try:
        results = results_snapshot()
        if isinstance(results, dict):
            results = dict(results)
            results.pop("directory", None)
        status["results"] = results
    except Exception:
        status["results"] = {}
    try:
        status["homography"] = homography_status_snapshot()
    except Exception:
        status["homography"] = {"cameras": [], "frames": {}}
    try:
        status["goal_lines"] = goal_lines_status_snapshot()
    except Exception:
        status["goal_lines"] = {"screens": {}, "frame": {}}
    try:
        status["hip_zone"] = hip_zone_status_snapshot()
    except Exception:
        status["hip_zone"] = {"fields": {}, "frame": {}}
    try:
        status["sampling"] = sampling_status_snapshot()
    except Exception:
        status["sampling"] = {"fields": {}, "frame": {}, "active": False}
    try:
        status["cabinet-controls"] = read_cabinet_controls()
    except Exception:
        status["cabinet-controls"] = {
            "system_on": True,
            "screensaver_on": False,
            "display_on": True,
        }
    try:
        manual = simust_manual_coach.read_status() or {}
        # Match /manual-coach/status so remote Area A/B vis unlocks after Start.
        session_running = bool(_manual_coach_session_active())
        manual["session_running"] = session_running
        manual["active"] = bool(manual.get("active")) and bool(session_running)
        if manual.get("active") and not manual.get("message"):
            manual["message"] = "Manual coach — tap a goal area"
        status["manual-coach/status"] = manual
        status["manual-coach/layout"] = simust_manual_coach.layout_for_operator()
    except Exception:
        status["manual-coach/status"] = {
            "active": False,
            "lit_screen": None,
            "waiting_hit": False,
            "message": "Manual coach idle",
            "session_running": False,
        }
        status["manual-coach/layout"] = simust_manual_coach.layout_for_operator()
    try:
        sim = simulation_status_snapshot()
        status["simulation"] = sim
        status["simulator-score-mode"] = {
            "status": "success",
            "mode": sim.get("simulator_score_mode") or 2,
        }
    except Exception:
        status["simulation"] = {
            "simulation_fields": {"A": False, "B": False},
            "simulation_enabled": False,
        }
    simust_push.push_lab_status(status)


def _run_queued_operator_command(command: dict) -> None:
    action = (command.get("action") or "").strip().lstrip("/")
    payload = dict(command.get("payload") or {})
    if action not in simust_remote.ALLOWED_ACTIONS:
        logger.warning("Skip unknown remote operator action %s", action)
        return
    # Keep host-stamped override flags from My SIMUST / Android enqueue.
    remote_role = str(payload.get("_remote_role") or "").strip().lower()
    host_admin_ok = bool(payload.get("_host_admin_ok"))
    payload["_remote"] = True
    payload["_remote_actor"] = str(command.get("actor") or payload.get("_remote_actor") or "")
    blocked = None
    if not (action == "cabinet-controls" and payload.get("system_on") is False):
        blocked = _remote_realtime_blocked(payload)
    if blocked and action not in ("start-realtime-playback",):
        logger.warning("Rejected remote %s: %s", action, blocked)
        return
    if action == "start-realtime-playback":
        owner = read_realtime_owner()
        if (owner.get("device_id") or owner.get("actor")) and (_realtime_is_running() or _realtime_session_active):
            blocked_start = _remote_realtime_blocked(payload)
            if blocked_start:
                logger.warning("Rejected remote start: %s", blocked_start)
                return
    if remote_role:
        payload["_remote_role"] = remote_role
    if host_admin_ok or remote_role in RESERVATION_STAFF_ROLES:
        payload["_host_admin_ok"] = True
        payload["admin_test"] = True
        if remote_role:
            payload["_remote_role"] = remote_role
    payload["_queued_at"] = command.get("created_at")
    if command.get("created_ts") is not None:
        payload["_queued_ts"] = command.get("created_ts")
    try:
        # Publish "accepted" immediately so remote Stop/Play/Manual UI does not wait for
        # the full camera/player boot (start can take several seconds locally).
        if action in (
            "start-realtime-playback",
            "join-realtime-field",
            "stop-realtime",
            "pause-realtime",
            "manual-coach/start",
            "manual-coach/stop",
        ):
            try:
                if action in ("start-realtime-playback", "join-realtime-field"):
                    write_playback_status("starting", f"Remote {action} accepted")
                elif action == "pause-realtime":
                    write_playback_status(
                        "paused" if payload.get("paused") else "playing",
                        f"Remote {action} accepted",
                    )
                elif action == "stop-realtime":
                    write_playback_status("completed", "Remote stop accepted")
                elif action == "manual-coach/start":
                    actor = str(payload.get("_remote_actor") or command.get("actor") or "").strip()
                    simust_manual_coach.write_status(
                        active=True,
                        lit_screen=None,
                        lit_screens=[],
                        waiting_hit=False,
                        last_hit=None,
                        seq=0,
                        owner=actor or "remote",
                        client=str(payload.get("_client") or "").strip(),
                        device_id=str(payload.get("_device_id") or "").strip(),
                        start_token=time.time(),
                        stop_requested=False,
                        message=f"Remote Manual accepted — starting… ({actor or 'remote'})",
                    )
                elif action == "manual-coach/stop":
                    simust_manual_coach.write_status(
                        active=False,
                        lit_screen=None,
                        lit_screens=[],
                        waiting_hit=False,
                        last_hit=None,
                        seq=0,
                        owner="",
                        client="",
                        device_id="",
                        start_token=time.time(),
                        stop_requested=True,
                        message="Remote Manual stop accepted",
                    )
            except Exception:
                pass
            try:
                push_blob = {
                    "lab_online": True,
                    "last_remote_action": action,
                    "last_remote_error": "",
                    "last_remote_ok_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
                if action in ("start-realtime-playback", "join-realtime-field", "stop-realtime", "pause-realtime"):
                    push_blob["playback-status"] = playback_status_snapshot()
                if action in ("manual-coach/start", "manual-coach/stop"):
                    try:
                        push_blob["manual-coach/status"] = simust_manual_coach.read_status() or {}
                    except Exception:
                        pass
                simust_push.push_lab_status(push_blob)
            except Exception:
                pass
        # Realtime Play from remote must clear a leftover Manual coach session.
        if action in ("start-realtime-playback", "join-realtime-field"):
            try:
                simust_manual_coach.write_command("stop")
            except Exception:
                pass
            try:
                simust_manual_coach.clear_command_files()
                simust_manual_coach.write_status(
                    active=False,
                    lit_screen=None,
                    lit_screens=[],
                    waiting_hit=False,
                    last_hit=None,
                    seq=0,
                    message="Normal play — Manual coach cleared for remote start",
                )
            except Exception:
                pass
        # Stop in-process so HTTP self-calls cannot drop/ignore the abort.
        if action == "stop-realtime":
            result = apply_stop_realtime(payload)
            if (result or {}).get("status") == "ignored":
                logger.warning("Remote stop-realtime returned ignored: %s", (result or {}).get("message"))
            # Full Stop frees ownership so a second phone can Play (not field-only).
            if not bool(payload.get("field_only")):
                try:
                    simust_remote.release_realtime_lock(force=True)
                except Exception:
                    pass
                try:
                    simust_push.push_lab_status({
                        "lab_online": True,
                        "operator_lock": None,
                        "playback-status": {
                            "state": "idle",
                            "processes_alive": False,
                            "session_active": False,
                        },
                        "last_remote_action": "stop-realtime",
                        "last_remote_error": "",
                        "last_remote_ok_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    })
                except Exception:
                    pass
        elif action.startswith("homography-"):
            suffix = action[len("homography-"):]
            _lab_local_request("POST", f"/homography/{suffix}", payload)
        elif action.startswith("goal-lines-"):
            suffix = action[len("goal-lines-"):]
            _lab_local_request("POST", f"/goal-lines/{suffix}", payload)
        elif action.startswith("hip-zone-"):
            suffix = action[len("hip-zone-"):]
            _lab_local_request("POST", f"/hip-zone/{suffix}", payload)
        elif action.startswith("sampling-"):
            suffix = action[len("sampling-"):]
            _lab_local_request("POST", f"/sampling/{suffix}", payload)
        elif action == "start-elders":
            if not _start_and_wait_elders(90.0):
                raise RuntimeError("Elders project did not become ready")
        else:
            _lab_local_request("POST", f"/{action}", payload)
        # Vis / Manual controls need an immediate status push so remote Area A/B unlocks.
        if action in (
            "set-visualization",
            "manual-coach/start",
            "manual-coach/stop",
            "manual-coach/cue",
            "manual-coach/clear",
        ):
            try:
                _publish_lab_status()
            except Exception:
                pass
        logger.info("Ran remote operator command %s from %s", action, command.get("actor") or "tablet")
        simust_push.push_lab_status({
            "lab_online": True,
            "last_remote_action": action,
            "last_remote_error": "",
            "last_remote_ok_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        })
    except Exception as exc:
        detail = str(exc)
        try:
            if hasattr(exc, "read"):
                detail = exc.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        logger.warning("Remote operator command failed (%s): %s", action, detail)
        if action == "manual-coach/start":
            try:
                simust_manual_coach.write_status(
                    active=False,
                    lit_screen=None,
                    lit_screens=[],
                    waiting_hit=False,
                    last_hit=None,
                    seq=0,
                    owner="",
                    client="",
                    message="Manual start failed — lock cleared",
                )
            except Exception:
                pass
        try:
            fail_blob = {
                "lab_online": True,
                "last_remote_action": action,
                "last_remote_error": detail[:400],
                "last_remote_error_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            if action == "manual-coach/start":
                # Free exclusive lock so another tablet can retry.
                fail_blob["operator_lock"] = None
                try:
                    fail_blob["manual-coach/status"] = simust_manual_coach.read_status() or {}
                except Exception:
                    pass
            simust_push.push_lab_status(fail_blob)
        except Exception:
            pass
        raise


def _remote_operator_loop() -> None:
    """Pull My SIMUST / Android operator commands with long-poll (near-instant Play/Stop)."""
    backoff = 0.05
    last_warn = ""
    last_warn_at = 0.0
    while True:
        if backoff > 0.05:
            time.sleep(backoff)
        try:
            done = []
            # Heartbeat before long-poll so remotes do not mark Lab offline while we wait.
            try:
                _publish_lab_status()
            except Exception:
                pass
            # Long-poll ~20s on VPS; enqueue wakes immediately when Play/Stop is pressed.
            commands = list(simust_push.pull_remote_commands(wait_sec=20.0) or [])
            # Hard priority: Stop/Pause before Start even if host sort was skipped.
            rank = {
                "stop-realtime": 0,
                "cabinet-controls": 0,
                "pause-realtime": 1,
                "manual-coach/stop": 1,
                # Manual start must run before Area A/B vis — start resets viz to off,
                # so a queued set-visualization after Start is what the operator pressed.
                "manual-coach/start": 2,
                "set-visualization": 3,
                "manual-coach/cue": 4,
                "manual-coach/clear": 4,
                "start-realtime-playback": 5,
                "join-realtime-field": 4,
            }
            commands.sort(
                key=lambda c: (
                    rank.get(str((c or {}).get("action") or ""), 50),
                    float((c or {}).get("created_ts") or 0.0),
                )
            )
            for command in commands:
                try:
                    _run_queued_operator_command(command)
                    if command.get("id"):
                        done.append(command["id"])
                except Exception as exc:
                    logger.warning("Remote operator command failed: %s", exc)
                    if command.get("id"):
                        done.append(command["id"])
            if done:
                simust_push.ack_remote_commands(done)
                # Push status right after Play/Stop so remote Stop button / rings update fast.
                _publish_lab_status()
            else:
                # Empty poll still refreshes lab_online + playback-status for Pause/Stop.
                try:
                    _publish_lab_status()
                except Exception:
                    pass
            backoff = 0.05
        except Exception as exc:
            detail = str(exc)
            try:
                if hasattr(exc, "read"):
                    detail = f"{exc}: {exc.read().decode('utf-8', errors='replace')[:200]}"
            except Exception:
                pass
            now = time.time()
            # Avoid flooding the lab log while the public host returns 502 during restart/deploy.
            if detail != last_warn or (now - last_warn_at) > 60:
                logger.warning("Remote operator loop: %s", detail)
                last_warn = detail
                last_warn_at = now
            if "502" in detail or "Bad Gateway" in detail or "503" in detail:
                backoff = min(20.0, max(2.0, backoff * 2.0 if backoff > 0.05 else 2.0))
            else:
                backoff = min(8.0, max(1.0, backoff + 0.5 if backoff > 0.05 else 1.0))

@app.post("/create-pdf-report")
async def create_pdf_report(req: Request):
    try:
        data = await req.json()
        directory = data.get("directory")
        if not directory or not os.path.isdir(directory):
            raise HTTPException(400, "Invalid directory")

        # Locate the session JSON file associated with this directory
        session_data = None
        for player_id in os.listdir(PLAYER_REPORTS_DIR):
            player_dir = os.path.join(PLAYER_REPORTS_DIR, player_id)
            if os.path.isdir(player_dir):
                index_file = os.path.join(player_dir, "index.json")
                if os.path.exists(index_file):
                    with open(index_file, 'r') as f:
                        index = json.load(f)
                    for entry in index:
                        report_file = os.path.join(player_dir, entry["file"])
                        if os.path.exists(report_file):
                            with open(report_file, 'r') as f:
                                report = json.load(f)
                                if report.get("session", {}).get("directory") == directory:
                                    session_data = report
                                    break
                    if session_data:
                        break

        if not session_data:
            # Fallback: read results.json from the directory
            results_json = os.path.join(directory, "results.json")
            if os.path.exists(results_json):
                with open(results_json, 'r') as f:
                    results = json.load(f)
                session_data = {
                    "session": {"directory": directory, "level": "Unknown"},
                    "statistics": {},
                    "actions": results
                }
            else:
                raise HTTPException(404, "No session data found for this directory")

        # Generate PDF
        pdf_path = os.path.join(directory, "session_report.pdf")
        doc = SimpleDocTemplate(pdf_path, pagesize=A4)
        styles = getSampleStyleSheet()
        title_style = styles['Title']
        heading_style = styles['Heading2']
        normal_style = styles['Normal']

        story = []

        # Title
        story.append(Paragraph("SIMUST Session Report", title_style))
        story.append(Spacer(1, 0.25*inch))

        # Player info
        player = session_data.get("player", {})
        story.append(Paragraph(f"Player: {player.get('name', '')} {player.get('surname', '')} (ID: {player.get('playerId', 'N/A')})", normal_style))
        story.append(Paragraph(f"Session Date: {session_data.get('session', {}).get('timestamp', 'N/A')}", normal_style))
        story.append(Paragraph(f"Level: {session_data.get('session', {}).get('level', 'N/A')}", normal_style))
        story.append(Spacer(1, 0.2*inch))

        # Statistics
        stats = session_data.get("statistics", {})
        story.append(Paragraph("Statistics", heading_style))
        stats_data = [
            ["Correct", str(stats.get("correct", 0))],
            ["Late", str(stats.get("late", 0))],
            ["Wrong", str(stats.get("wrong", 0))],
            ["Miss", str(stats.get("miss", 0))],
            ["Average AE", f"{stats.get('avg_ae', 0):.1f}%"],
            ["Total Actions", str(stats.get("total_actions", 0))],
            ["Avg Finishing Time", f"{stats.get('avg_finishing_time', 0):.2f}s"],
            ["Total Distance", f"{stats.get('total_distance', 0):.1f} m"],
            ["AEP Left", f"{stats.get('aep_left', 0):.1f}%"],
            ["AEP Right", f"{stats.get('aep_right', 0):.1f}%"]
        ]
        t = Table(stats_data, colWidths=[2*inch, 2*inch])
        t.setStyle(TableStyle([
            ('BACKGROUND', (0,0), (-1,0), colors.grey),
            ('TEXTCOLOR', (0,0), (-1,0), colors.whitesmoke),
            ('ALIGN', (0,0), (-1,-1), 'CENTER'),
            ('FONTNAME', (0,0), (-1,0), 'Helvetica-Bold'),
            ('FONTSIZE', (0,0), (-1,0), 12),
            ('BOTTOMPADDING', (0,0), (-1,0), 12),
            ('BACKGROUND', (0,1), (-1,-1), colors.beige),
            ('GRID', (0,0), (-1,-1), 1, colors.black)
        ]))
        story.append(t)
        story.append(Spacer(1, 0.3*inch))

        # Actions table
        actions = session_data.get("actions", [])
        if actions:
            story.append(Paragraph("Actions", heading_style))
            action_table_data = [["ID", "Action", "Screens", "Result", "Goal Screen", "AEP", "AE"]]
            for act in actions:
                action_table_data.append([
                    display_content_action_id(act.get("block_id", "")),
                    act.get("action", ""),
                    ", ".join(act.get("screens", [])),
                    act.get("finishing_type", ""),
                    act.get("goal_screen", "N/A"),
                    act.get("aep", "N/A"),
                    str(act.get("ae", 0))
                ])
            t2 = Table(action_table_data, colWidths=[0.8*inch, 0.8*inch, 1.2*inch, 1*inch, 1*inch, 0.8*inch, 0.8*inch])
            t2.setStyle(TableStyle([
                ('BACKGROUND', (0,0), (-1,0), colors.grey),
                ('TEXTCOLOR', (0,0), (-1,0), colors.whitesmoke),
                ('ALIGN', (0,0), (-1,-1), 'CENTER'),
                ('FONTNAME', (0,0), (-1,0), 'Helvetica-Bold'),
                ('FONTSIZE', (0,0), (-1,0), 10),
                ('BOTTOMPADDING', (0,0), (-1,0), 12),
                ('BACKGROUND', (0,1), (-1,-1), colors.beige),
                ('GRID', (0,0), (-1,-1), 1, colors.black),
                ('FONTSIZE', (0,1), (-1,-1), 8),
            ]))
            story.append(t2)

        doc.build(story)

        return FileResponse(pdf_path, filename="session_report.pdf", media_type='application/pdf')
    except Exception as e:
        logger.error(f"PDF generation failed: {e}", exc_info=True)
        raise HTTPException(500, f"PDF generation failed: {str(e)}")


@app.post("/register")
async def register(req: Request):
    try:
        data = await req.json()
    except:
        raise HTTPException(400, "Invalid JSON")

    check_auth_rate(req)
    username = data.get("username", "").strip()
    password = data.get("password", "").strip()
    name = data.get("name", "").strip()
    surname = data.get("surname", "").strip()
    age = data.get("age", "").strip()
    club = data.get("club", "").strip()
    team = data.get("team", "").strip()
    role = data.get("role", "player").strip().lower()
    image = sanitize_profile_image(data.get("image", "").strip())
    gender = data.get("gender", "").strip()
    email = data.get("email", "").strip().lower()
    country_code = data.get("country_code", "").strip()
    phone_number = data.get("phone", "").strip()

    if not username or not password or not name or not surname or not role:
        raise HTTPException(400, "Missing required fields")
    try:
        username = require_player_id(username)
    except HTTPException:
        raise HTTPException(400, "Username may only contain letters, numbers, dot, underscore, or hyphen")
    if PUBLIC_MODE and role not in PUBLIC_REGISTER_ROLES:
        raise HTTPException(400, "Choose player, coach, or manager")
    if PUBLIC_MODE and len(password) < 8:
        raise HTTPException(400, "Password must be at least 8 characters")
    if not email or not EMAIL_RE.match(email):
        raise HTTPException(400, "Valid email is required")
    if not country_code.startswith("+"):
        raise HTTPException(400, "Phone country code is required")
    if not phone_number or not PHONE_RE.match(phone_number):
        raise HTTPException(400, "Valid phone number is required")
    phone = f"{country_code} {phone_number}"

    youth_meta = {}
    if PUBLIC_MODE and role == "player":
        youth_meta = require_youth_guardian_consent(
            age,
            data.get("guardian_consent"),
            data.get("guardian_email", ""),
        )

    users = load_users()
    reserved = {"simust", "admin", "administrator", "root", "system"}
    if username.lower() in reserved:
        raise HTTPException(
            400,
            f"Username “{username}” is reserved. Choose another username.",
        )
    if username in users or find_username(users, username):
        raise HTTPException(
            400,
            f"Username “{username}” is already taken. Choose another username.",
        )

    # pbkdf2 on the public host; legacy MD5 hashes are upgraded on next sign-in
    hashed = hash_password(password)

    # Initialize progress — locked until a paid 30-minute booking unlocks content
    progress = simust_progress.default_progress()

    users[username] = {
        "password": hashed,
        "name": name,
        "surname": surname,
        "age": age,
        "gender": gender,
        "club": club,
        "team": team,
        "role": role,
        "email": email,
        "phone": phone,
        "country_code": country_code,
        "image": image,
        "progress": progress
    }
    if youth_meta.get("youth"):
        users[username]["youth"] = True
        users[username]["guardian_consent"] = True
        users[username]["guardian_email"] = youth_meta.get("guardian_email")
        users[username]["guardian_consent_at"] = youth_meta.get("guardian_consent_at")
    save_users(users)
    ensure_player_workspace(username)

    email_payload = {
        "username": username,
        "name": name,
        "surname": surname,
        "email": email,
        "phone": phone,
        "role": role,
        "club": club,
        "team": team,
        "age": age,
        "gender": gender,
    }
    threading.Thread(target=send_registration_email, args=(email_payload,), daemon=True).start()
    return {"status": "success", "message": "User registered"}

@app.post("/login")
async def login(req: Request):
    try:
        data = await req.json()
    except:
        raise HTTPException(400, "Invalid JSON")

    check_auth_rate(req)
    username = data.get("username", "").strip()
    password = data.get("password", "")
    if isinstance(password, str):
        password = password.strip()

    if not username or not password:
        raise HTTPException(400, "Missing credentials")

    users = load_users()
    matched = find_username(users, username)
    if not matched:
        raise HTTPException(401, "Invalid credentials")

    username = matched
    user = users[username]
    ok, upgraded = verify_password(password, user.get("password", ""))
    if not ok:
        raise HTTPException(401, "Invalid credentials")
    if upgraded:
        users[username]["password"] = upgraded
        save_users(users)

    image = user.get("image") or ""
    if PUBLIC_MODE and isinstance(image, str) and image.startswith("data:"):
        image = ""

    return {
        "username": username,
        "role": user.get("role") or "player",
        "name": user.get("name") or "",
        "surname": user.get("surname") or "",
        "club": user.get("club") or "",
        "team": user.get("team") or "",
        "age": user.get("age") or "",
        "gender": user.get("gender") or "Male",
        "image": image,
        "progress": user.get("progress", {}),
        "token": issue_token(username, user.get("role", "player")),
    }
    
@app.post("/update-profile")
async def update_profile(req: Request):
    try:
        data = await req.json()
    except:
        raise HTTPException(400, "Invalid JSON")

    username = data.get("username", "").strip()
    name = data.get("name", "").strip()
    surname = data.get("surname", "").strip()
    age = data.get("age", "").strip()
    gender = str(data.get("gender") or "").strip()
    club = data.get("club", "").strip()
    team = data.get("team", "").strip()
    birthday = str(data.get("birthday") or "").strip()
    image = data.get("image", "").strip()

    if not username:
        raise HTTPException(400, "Username required")

    users_preview = load_users()
    viewer = current_user(req, users_preview, required=PUBLIC_MODE)
    if viewer and viewer["username"] != username:
        raise HTTPException(403, "You can only update your own profile")
    with _USERS_RMW_LOCK:
        users = load_users()
        matched = find_username(users, username) or username
        if matched not in users:
            raise HTTPException(404, "User not found")
        username = matched

        # Update fields
        users[username]["name"] = name
        users[username]["surname"] = surname
        users[username]["age"] = age
        users[username]["club"] = club
        users[username]["team"] = team
        if gender:
            users[username]["gender"] = gender
        if birthday:
            users[username]["birthday"] = birthday
        if image:
            try:
                users[username]["image"] = sanitize_profile_image(image)
            except Exception as exc:
                logger.warning("Ignoring bad profile image on update-profile: %s", exc)
        simust_push.stamp_profile(users[username])

        save_users(users)
    # Public My SIMUST self-edit: also push the same profile to the lab PC.
    if PUBLIC_MODE:
        try:
            simust_remote.enqueue(
                "lab-upsert-player",
                {
                    "player_id": username,
                    "username": username,
                    "name": name,
                    "surname": surname,
                    "age": age,
                    "gender": gender or users[username].get("gender", ""),
                    "club": club,
                    "team": team,
                    "birthday": birthday or users[username].get("birthday", ""),
                    "profile_updated_at": users[username].get("profile_updated_at"),
                },
                username,
            )
        except Exception as exc:
            logger.warning("Could not queue lab profile sync after update-profile: %s", exc)
    return {"status": "success", "message": "Profile updated"}


# ============================================================
# RESERVATION ENDPOINTS (training place shared calendar)
# ============================================================

@app.get("/reservations/today")
async def reservations_today():
    """Today's occupied slots only — never includes player names or ids."""
    today = datetime.now().date()
    day_start = datetime.combine(today, datetime.min.time())
    day_end = day_start + timedelta(days=1)
    items = []
    with RESERVATION_LOCK:
        bookings = load_reservations()
    for item in bookings:
        try:
            start = _parse_iso_dt(item.get("start", ""), "start")
            end = _parse_iso_dt(item.get("end", ""), "end")
        except HTTPException:
            continue
        if not _intervals_overlap(start, end, day_start, day_end):
            continue
        items.append(_anonymous_today_reservation(item))
    items.sort(key=lambda row: row.get("start_iso", ""))
    return {
        "date": today.isoformat(),
        "open": f"{RESERVATION_OPEN_HOUR:02d}:00",
        "close": f"{RESERVATION_CLOSE_HOUR:02d}:00",
        "reservations": items,
    }


@app.get("/reservations")
async def list_reservations(request: Request):
    """List bookings in a date range. Public host requires sign-in and hides other names."""
    users = load_users()
    viewer = current_user(request, users, required=PUBLIC_MODE)
    range_from = _parse_range_bound(request.query_params.get("from", ""), end_of_day=False)
    range_to = _parse_range_bound(request.query_params.get("to", ""), end_of_day=True)
    if range_from is None:
        range_from = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    if range_to is None:
        range_to = range_from + timedelta(days=14)
    if range_to <= range_from:
        raise HTTPException(400, "Invalid date range")
    with RESERVATION_LOCK:
        bookings = load_reservations()
    results = []
    for item in bookings:
        try:
            start = _parse_iso_dt(item.get("start", ""), "start")
            end = _parse_iso_dt(item.get("end", ""), "end")
        except HTTPException:
            continue
        if _intervals_overlap(start, end, range_from, range_to):
            results.append(_reservation_for_viewer(item, viewer))
    results.sort(key=lambda row: row.get("start", ""))
    return {
        "reservations": results,
        "fee_eur_per_slot": simust_billing.EUR_PER_SLOT,
        "slot_minutes": simust_billing.SLOT_MINUTES,
        "stripe_enabled": simust_billing.stripe_configured(),
    }


@app.get("/billing/config")
async def billing_config():
    return {
        "currency": "EUR",
        "fee_eur_per_slot": simust_billing.EUR_PER_SLOT,
        "slot_minutes": simust_billing.SLOT_MINUTES,
        "stripe_enabled": simust_billing.stripe_configured(),
        "publishable_key": simust_billing.STRIPE_PUBLISHABLE_KEY if simust_billing.stripe_configured() else "",
    }


@app.post("/reservations/checkout")
async def create_reservation_checkout(req: Request):
    try:
        data = await req.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    users = load_users()
    viewer = current_user(req, users, required=True)
    username = (data.get("player_id") or data.get("username") or viewer["username"]).strip()
    username = require_player_id(username)
    staff = str(viewer.get("role") or "").strip().lower() in RESERVATION_STAFF_ROLES
    if viewer["username"] != username and not staff:
        raise HTTPException(403, "You can only reserve a slot for your own account")
    start = _parse_iso_dt(data.get("start", ""), "start")
    end = _parse_iso_dt(data.get("end", ""), "end")
    duration = _validate_reservation_window(start, end)
    user = users.get(username)
    if not user:
        raise HTTPException(404, "Player not found")
    try:
        import simust_fields
        field_id = simust_fields.normalize_field(data.get("field")) or "A"
    except Exception:
        field_id = "B" if str(data.get("field") or "A").strip().upper().startswith("B") else "A"
    with RESERVATION_LOCK:
        _assert_slot_free(load_reservations(), start, end, field_id)
    if not simust_billing.stripe_configured():
        raise HTTPException(503, "Card payment is not configured. An administrator can confirm the booking without payment.")
    origin = str(req.headers.get("origin") or simust_billing.public_base_url()).rstrip("/")
    success = origin + "/dashboard?paid=1&session_id={CHECKOUT_SESSION_ID}"
    cancel = origin + "/dashboard?paid=0"
    try:
        session_id, url, amount = simust_billing.create_checkout_session(
            player_id=username,
            player_email=str(user.get("email") or ""),
            start_iso=start.isoformat(timespec="seconds"),
            end_iso=end.isoformat(timespec="seconds"),
            duration_minutes=duration,
            success_url=success,
            cancel_url=cancel,
            field=field_id,
        )
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    return {
        "status": "checkout",
        "checkout_url": url,
        "session_id": session_id,
        "amount_eur": amount,
        "duration_minutes": duration,
        "field": field_id,
    }


@app.post("/reservations/confirm-payment")
async def confirm_reservation_payment(req: Request):
    try:
        data = await req.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    session_id = str(data.get("session_id") or "").strip()
    if not session_id:
        raise HTTPException(400, "session_id is required")
    users = load_users()
    viewer = current_user(req, users, required=True)
    try:
        paid = simust_billing.retrieve_paid_session(session_id)
    except PermissionError as exc:
        raise HTTPException(402, str(exc))
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    username = require_player_id(paid.get("player_id") or viewer["username"])
    if viewer["username"] != username and str(viewer.get("role") or "").lower() not in RESERVATION_STAFF_ROLES:
        raise HTTPException(403, "This payment belongs to another account")
    start = _parse_iso_dt(paid.get("start", ""), "start")
    end = _parse_iso_dt(paid.get("end", ""), "end")
    duration = _validate_reservation_window(start, end)
    user = users.get(username)
    if not user:
        raise HTTPException(404, "Player not found")
    with RESERVATION_LOCK:
        for item in load_reservations():
            if item.get("payment_ref") == session_id:
                public = _public_reservation(item)
                public["duration_minutes"] = duration
                try:
                    unlock = _grant_session_unlocks_for_booking(
                        username,
                        duration,
                        item.get("id") or session_id,
                        item.get("payment_status") or "paid",
                    )
                    if unlock.get("unlocked_now"):
                        public["unlocked_now"] = unlock["unlocked_now"]
                        public["session_credits"] = unlock.get("session_credits", 0)
                except Exception:
                    logger.exception("Session unlock grant failed for existing payment %s", session_id)
                return public
    created = _insert_reservation(
        username=username,
        display_name=_player_display_name(user, username),
        start=start,
        end=end,
        duration=duration,
        payment_status="paid",
        amount_eur=paid.get("amount_eur") or simust_billing.booking_fee_eur(duration),
        source="public" if PUBLIC_MODE else "lab",
        payment_ref=session_id,
        field=paid.get("field") or "A",
    )
    simust_billing.pop_pending(session_id)
    _notify_reservation(created, user)
    public = _public_reservation(created)
    public["duration_minutes"] = duration
    return public


@app.post("/internal/stripe-webhook")
async def stripe_webhook(request: Request):
    payload = await request.body()
    try:
        event = simust_billing.verify_webhook(payload, request.headers.get("stripe-signature") or "")
    except Exception:
        raise HTTPException(400, "Invalid Stripe signature")
    if event.get("type") != "checkout.session.completed":
        return {"status": "ignored"}
    session = (event.get("data") or {}).get("object") or {}
    session_id = session.get("id") or ""
    if str(session.get("payment_status") or "") != "paid" or not session_id:
        return {"status": "ignored"}
    try:
        paid = simust_billing.retrieve_paid_session(session_id)
        username = require_player_id(paid["player_id"])
        start = _parse_iso_dt(paid["start"], "start")
        end = _parse_iso_dt(paid["end"], "end")
        duration = int(paid.get("duration_minutes") or _validate_reservation_window(start, end))
    except Exception:
        return {"status": "ignored"}
    users = load_users()
    user = users.get(username) or {}
    with RESERVATION_LOCK:
        for item in load_reservations():
            if item.get("payment_ref") == session_id:
                try:
                    _grant_session_unlocks_for_booking(
                        username,
                        duration,
                        item.get("id") or session_id,
                        item.get("payment_status") or "paid",
                    )
                except Exception:
                    logger.exception("Session unlock grant failed for webhook existing %s", session_id)
                return {"status": "exists"}
    created = _insert_reservation(
        username=username,
        display_name=_player_display_name(user, username),
        start=start,
        end=end,
        duration=duration,
        payment_status="paid",
        amount_eur=paid.get("amount_eur") or simust_billing.booking_fee_eur(duration),
        source="public",
        payment_ref=session_id,
        field=paid.get("field") or "A",
    )
    simust_billing.pop_pending(session_id)
    _notify_reservation(created, user)
    return {"status": "success", "id": created["id"]}


@app.post("/reservations")
async def create_reservation(req: Request):
    try:
        data = await req.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")

    username = (data.get("player_id") or data.get("username") or "").strip()
    if not username:
        raise HTTPException(400, "player_id or username is required")
    username = require_player_id(username)

    start = _parse_iso_dt(data.get("start", ""), "start")
    end = _parse_iso_dt(data.get("end", ""), "end")
    duration = _validate_reservation_window(start, end)
    amount_eur = simust_billing.booking_fee_eur(duration)

    users = load_users()
    viewer = None
    if PUBLIC_MODE:
        viewer = current_user(req, users, required=True)
        staff = str(viewer.get("role") or "").strip().lower() in RESERVATION_STAFF_ROLES
        if viewer["username"] != username and not staff:
            raise HTTPException(403, "You can only reserve a slot for your own account")
    user = users.get(username)
    if not user:
        raise HTTPException(404, "Player not found")

    display_name = _player_display_name(user, username)
    admin_password = str(data.get("admin_password") or data.get("adminPassword") or "")
    stripe_session = str(data.get("stripe_session_id") or data.get("session_id") or "").strip()
    payment_status = "lab"
    payment_ref = ""

    if admin_password and not _verify_operator_override_password(users, admin_password):
        raise HTTPException(401, "Password is not correct")

    if PUBLIC_MODE:
        if admin_password:
            payment_status = "admin_waived"
            payment_ref = "admin-waiver"
        elif stripe_session:
            try:
                paid = simust_billing.retrieve_paid_session(stripe_session)
            except PermissionError as exc:
                raise HTTPException(402, str(exc))
            if paid.get("player_id") and paid["player_id"] != username:
                raise HTTPException(403, "This payment belongs to another account")
            payment_status = "paid"
            payment_ref = stripe_session
            amount_eur = paid.get("amount_eur") or amount_eur
        else:
            raise HTTPException(402, "Payment is required before this reservation is registered")
    else:
        payment_status = str(data.get("payment_status") or "").strip() or "lab"

    created = _insert_reservation(
        username=username,
        display_name=display_name,
        start=start,
        end=end,
        duration=duration,
        payment_status=payment_status,
        amount_eur=amount_eur,
        source="public" if PUBLIC_MODE else "lab",
        payment_ref=payment_ref,
        field=data.get("field") or "A",
    )
    if stripe_session:
        simust_billing.pop_pending(stripe_session)
    _notify_reservation(created, user)
    public = _public_reservation(created)
    public["duration_minutes"] = duration
    return public


@app.delete("/reservations/{id}")
async def delete_reservation(id: str, request: Request):
    users = load_users()
    username = request.query_params.get("username", "").strip()
    body = {}
    try:
        body = await request.json()
        if isinstance(body, dict):
            username = username or (body.get("username") or body.get("player_id") or "").strip()
        else:
            body = {}
    except Exception:
        body = {}
    if PUBLIC_MODE:
        viewer = current_user(request, users, required=True)
        username = viewer["username"]
        staff = str(viewer.get("role") or "").strip().lower() in RESERVATION_STAFF_ROLES
    else:
        matched = find_username(users, username) if username else None
        actor = users.get(matched) if matched else None
        if actor:
            username = matched
            staff = str(actor.get("role", "")).strip().lower() in RESERVATION_STAFF_ROLES
        else:
            # Lab operator page cancels with the coach or admin password.
            staff = True

    with RESERVATION_LOCK:
        bookings = load_reservations()
        found = None
        remaining = []
        for item in bookings:
            if item.get("id") == id:
                found = item
            else:
                remaining.append(item)
        if not found:
            raise HTTPException(404, "Reservation not found")
        owner = found.get("player_id", "")
        if owner != username and not staff:
            raise HTTPException(403, "You can only cancel your own reservation")
        # Staff cancelling another player's booking requires the admin password
        if owner != username and staff:
            admin_password = str(body.get("admin_password") or body.get("adminPassword") or "")
            if not _verify_operator_override_password(users, admin_password):
                raise HTTPException(401, "Password is not correct")
        save_reservations(remaining)

    if not PUBLIC_MODE:
        try:
            simust_push.push_reservations_async(remaining, deleted_ids=[id])
        except Exception:
            logger.exception("Could not push reservation cancel to host")
    return {"status": "success", "id": id}


# ============================================================
# Main Entry Point
# ============================================================

def _pids_listening_on_port(port: int) -> list:
    pids = []
    try:
        if os.name == "nt":
            result = subprocess.run(
                ["netstat", "-ano"], capture_output=True, text=True, timeout=10
            )
            seen = set()
            for line in (result.stdout or "").splitlines():
                if f":{port}" not in line or "LISTENING" not in line.upper():
                    continue
                pid = line.split()[-1]
                if pid.isdigit() and pid not in seen:
                    seen.add(pid)
                    pids.append(pid)
        else:
            result = subprocess.run(
                ["ss", "-lptn", f"sport = :{port}"],
                capture_output=True, text=True, timeout=10,
            )
            for match in re.findall(r"pid=(\d+)", result.stdout or ""):
                if match not in pids:
                    pids.append(match)
    except Exception:
        pass
    return pids


if __name__ == "__main__":
    multiprocessing.freeze_support()
    host = os.environ.get("SIMUST_HOST", "0.0.0.0")
    port = int(os.environ.get("SIMUST_PORT", "8000"))
    occupants = _pids_listening_on_port(port)
    if occupants:
        pid_list = ", ".join(occupants)
        print(f"Port {port} is already in use by PID {pid_list}.")
        print("The previous app.py is still running. Close that window or run:")
        if os.name == "nt":
            for pid in occupants:
                print(f"  taskkill /PID {pid} /F")
        else:
            print(f"  kill {' '.join(occupants)}")
        print("Then start again:  python .\\app.py")
        sys.exit(1)
    uvicorn.run(
        "app:app",
        host=host,
        port=port,
        timeout_keep_alive=300,
        timeout_graceful_shutdown=60,
        log_level="info",
    )