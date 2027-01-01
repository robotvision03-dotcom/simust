"""Push player JSON from the lab PC to the public simust.com host.

Lab keeps full local files (videos, paths). The host only receives a sanitized
session JSON + profile/progress so My SIMUST can show results without opening
the training PC to the internet.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from copy import deepcopy
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


def _load_local_env() -> None:
    """Lab PC: read lab.env / .env next to this file. Public host uses systemd env."""
    if os.environ.get("SIMUST_PUBLIC_MODE", "").strip().lower() in ("1", "true", "yes"):
        return
    here = os.path.dirname(os.path.abspath(__file__))
    search = [here, os.getcwd()]
    seen = set()
    for folder in search:
        folder = os.path.abspath(folder)
        if folder in seen:
            continue
        seen.add(folder)
        for name in ("lab.env", ".env"):
            path = os.path.join(folder, name)
            if not os.path.isfile(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    for raw in f:
                        line = raw.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        key, value = line.split("=", 1)
                        key = key.strip()
                        value = value.strip().strip('"').strip("'")
                        if key and key not in os.environ:
                            os.environ[key] = value
            except OSError as exc:
                logger.warning("Could not read %s: %s", path, exc)


_load_local_env()
PUSH_URL = os.environ.get("SIMUST_PUSH_URL", "").strip()
PUSH_KEY = os.environ.get("SIMUST_PUSH_KEY", "").strip()
_PLACEHOLDER_KEYS = {
    "",
    "PASTE_VPS_PUSH_KEY_HERE",
    "paste-the-key-from-the-vps-root-simust-lab.env",
    "paste-the-key-from-the-vps-/opt/simust/.env-SIMUST_PUSH_KEY",
    "changeme",
    "change-me",
}
_users_push_lock = threading.Lock()
_users_push_at = 0.0
_users_pull_lock = threading.Lock()
_users_pull_at = 0.0
PLAYER_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_seen_ingest: Dict[str, float] = {}
_seen_ingest_lock = threading.Lock()
QUEUE_DIR = os.environ.get("SIMUST_PUSH_QUEUE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "push_queue"))

# Keep short: a down my.simust.com must not stall lab boot / Android login / remote ops.
try:
    HTTP_TIMEOUT_SEC = float(os.environ.get("SIMUST_PUSH_TIMEOUT_SEC") or 5)
except (TypeError, ValueError):
    HTTP_TIMEOUT_SEC = 5.0
HTTP_TIMEOUT_SEC = max(2.0, min(20.0, HTTP_TIMEOUT_SEC))

os.makedirs(QUEUE_DIR, exist_ok=True)


def push_configured() -> bool:
    if not PUSH_URL or not PUSH_KEY:
        return False
    if PUSH_KEY.strip() in _PLACEHOLDER_KEYS:
        return False
    if "PASTE" in PUSH_KEY.upper() or "paste-the-key" in PUSH_KEY.lower():
        return False
    return True


def push_config_problem() -> str:
    """Human-readable reason the lab cannot go online on the public operator."""
    if not PUSH_URL:
        return "SIMUST_PUSH_URL missing in lab.env"
    if not PUSH_KEY or PUSH_KEY.strip() in _PLACEHOLDER_KEYS or "PASTE" in PUSH_KEY.upper():
        return (
            "SIMUST_PUSH_KEY in lab.env is still a placeholder. "
            "On the VPS run: grep SIMUST_PUSH_KEY /opt/simust/.env "
            "then paste that value into lab.env and restart app.py"
        )
    return ""


def sanitize_session(session_report: Dict[str, Any]) -> Dict[str, Any]:
    """Drop lab-only secrets: disk paths and huge profile photos."""
    clean = deepcopy(session_report) if session_report else {}
    session = dict(clean.get("session") or {})
    session.pop("directory", None)
    session.pop("original_report_path", None)
    clean["session"] = session
    player = dict(clean.get("player") or {})
    image = player.get("image") or ""
    if isinstance(image, str) and image.startswith("data:"):
        player["image"] = ""
    clean["player"] = player
    return clean


PROFILE_FIELDS = (
    "name",
    "surname",
    "role",
    "club",
    "team",
    "age",
    "gender",
    "email",
    "birthday",
)


def profile_updated_at(account: Optional[Dict[str, Any]]) -> float:
    """Unix seconds for last profile edit (0 when never stamped)."""
    try:
        return float((account or {}).get("profile_updated_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def stamp_profile(account: Dict[str, Any], when: Optional[float] = None) -> Dict[str, Any]:
    """Mark profile fields as freshly edited so lab↔host merge keeps the new values."""
    account = account if isinstance(account, dict) else {}
    account["profile_updated_at"] = float(when if when is not None else time.time())
    return account


def apply_newer_profile(
    dst: Dict[str, Any],
    src: Dict[str, Any],
    *,
    fields: tuple = PROFILE_FIELDS,
) -> bool:
    """Copy profile fields from ``src`` into ``dst`` when ``src`` is newer.

    Used both directions (host→lab pull and lab→host ingest) so a name change on
    My SIMUST / remote operator reaches local 127.0.0.1:8000 and is not wiped by
    an older lab push.
    """
    dst = dst if isinstance(dst, dict) else {}
    src = src if isinstance(src, dict) else {}
    src_ts = profile_updated_at(src)
    dst_ts = profile_updated_at(dst)
    if src_ts < dst_ts:
        return False

    changed = False
    if src_ts > dst_ts:
        for field in fields:
            if field not in src:
                continue
            value = src.get(field)
            if value is None:
                value = ""
            if dst.get(field) != value:
                dst[field] = value
                changed = True
        dst["profile_updated_at"] = src_ts
        return True

    # Equal stamps (including both 0 / legacy): fill only EMPTY destination fields.
    # Never overwrite a non-empty local name/club with a different peer value when
    # stamps tie — that was wiping Manage Players renames on the 15s host pull.
    for field in fields:
        if field == "role":
            if not src.get(field):
                continue
        value = src.get(field)
        if value is None or value == "":
            continue
        if dst.get(field) in (None, ""):
            dst[field] = value
            changed = True
    # Only adopt src's stamp when it is real. Never mint time.time() here —
    # that previously advanced lab stamps while keeping old names, then lab
    # push wiped a newer remote-operator rename on My SIMUST.
    if changed and src_ts > 0 and src_ts >= dst_ts:
        dst["profile_updated_at"] = src_ts
    return changed


def public_account_payload(username: str, user: Dict[str, Any]) -> Dict[str, Any]:
    """Account fields the host needs to show a dashboard. Never send raw passwords."""
    payload = {
        "username": username,
        "name": user.get("name", ""),
        "surname": user.get("surname", ""),
        "role": user.get("role", "player"),
        "club": user.get("club", ""),
        "team": user.get("team", ""),
        "age": user.get("age", ""),
        "gender": user.get("gender", ""),
        "email": user.get("email", ""),
        "birthday": user.get("birthday", ""),
        "progress": user.get("progress") or {},
        "password_hash": user.get("password") or "",
    }
    ts = profile_updated_at(user)
    if ts > 0:
        payload["profile_updated_at"] = ts
    return payload


def _sign(body: bytes, ts: str, nonce: str = "") -> str:
    material = f"{ts}.{nonce}.".encode("utf-8") + body if nonce else f"{ts}.".encode("utf-8") + body
    return hmac.new(PUSH_KEY.encode("utf-8"), material, hashlib.sha256).hexdigest()


def verify_ingest_headers(
    key_header: str,
    ts_header: str,
    sign_header: str,
    body: bytes,
    path: str = "",
    nonce_header: str = "",
) -> None:
    if not PUSH_KEY:
        raise PermissionError("SIMUST_PUSH_KEY is not set on this host")
    if not key_header or not hmac.compare_digest(key_header, PUSH_KEY):
        raise PermissionError("Invalid push key")
    try:
        ts = int(ts_header or "0")
    except ValueError:
        raise PermissionError("Invalid push timestamp")
    # Accept second or millisecond timestamps (labs may send either).
    now = time.time()
    ts_sec = ts / 1000.0 if ts > 10_000_000_000 else float(ts)
    if abs(now - ts_sec) > 300:
        raise PermissionError("Push timestamp too old")
    nonce = (nonce_header or "").strip()
    expect = _sign(body, str(ts), nonce)
    # Backward compatible: older labs signed without nonce.
    if not sign_header or not (
        hmac.compare_digest(sign_header, expect)
        or (nonce and hmac.compare_digest(sign_header, _sign(body, str(ts), "")))
    ):
        raise PermissionError("Invalid push signature")
    # Empty-body GETs (command/account pull) repeat every ~1s from the lab.
    # Two lab processes in the same second must not 401 each other as "replay".
    path_norm = (path or "").rstrip("/")
    if not body and path_norm.endswith(("export-remote-commands", "export-accounts")):
        return
    digest = hashlib.sha256(body).hexdigest()
    stamp = f"{ts}:{nonce}:{path}:{digest}"
    with _seen_ingest_lock:
        stale = [key for key, seen_at in _seen_ingest.items() if now - seen_at > 300]
        for key in stale:
            _seen_ingest.pop(key, None)
        if stamp in _seen_ingest:
            raise PermissionError("Replay rejected")
        _seen_ingest[stamp] = now


def _auth_headers(body: bytes) -> Dict[str, str]:
    ts = str(int(time.time()))
    nonce = f"{time.time_ns():x}"
    return {
        "X-SIMUST-PUSH-KEY": PUSH_KEY,
        "X-SIMUST-TS": ts,
        "X-SIMUST-NONCE": nonce,
        "X-SIMUST-SIGN": _sign(body, ts, nonce),
    }


def _post(payload: Dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    headers.update(_auth_headers(body))
    req = urllib.request.Request(
        PUSH_URL,
        data=body,
        method="POST",
        headers=headers,
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
        if resp.status >= 300:
            raise RuntimeError(f"Push host returned HTTP {resp.status}")


def _queue_path(session_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", session_id or "session")
    return os.path.join(QUEUE_DIR, f"{safe}.json")


def enqueue(payload: Dict[str, Any]) -> None:
    kind = payload.get("kind") or "session"
    session_id = (payload.get("session") or {}).get("session", {}).get("id") if kind != "accounts" else "accounts"
    path = _queue_path(session_id or str(int(time.time())))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    logger.warning("Queued player JSON for later push: %s", path)


def flush_queue() -> int:
    if not push_configured():
        return 0
    sent = 0
    for name in os.listdir(QUEUE_DIR):
        if not name.endswith(".json"):
            continue
        path = os.path.join(QUEUE_DIR, name)
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            _post(payload)
            os.remove(path)
            sent += 1
        except Exception as exc:
            logger.warning("Push queue retry failed for %s: %s", name, exc)
    return sent


def push_session(player_id: str, session_report: Dict[str, Any], user: Optional[Dict[str, Any]], index_entry: Optional[Dict[str, Any]] = None, flush_pending: bool = True) -> None:
    if not PLAYER_ID_RE.match(player_id or ""):
        logger.warning("Skip push: invalid player_id")
        return
    payload = {
        "player_id": player_id,
        "account": public_account_payload(player_id, user or {}),
        "session": sanitize_session(session_report),
        "index_entry": index_entry or {},
    }
    if not push_configured():
        logger.info("SIMUST_PUSH_URL / SIMUST_PUSH_KEY not set; session stays on this PC only")
        return
    try:
        if flush_pending:
            flush_queue()
        _post(payload)
        logger.info("Pushed session %s for %s to host", (session_report.get("session") or {}).get("id"), player_id)
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, RuntimeError, OSError) as exc:
        logger.warning("Push to host failed (%s); will retry from queue", exc)
        enqueue(payload)


def push_session_async(player_id: str, session_report: Dict[str, Any], user: Optional[Dict[str, Any]], index_entry: Optional[Dict[str, Any]] = None) -> None:
    threading.Thread(
        target=push_session,
        args=(player_id, session_report, user, index_entry),
        daemon=True,
        name="simust-push",
    ).start()


def push_accounts(users: Dict[str, Any]) -> None:
    """Send hashed accounts (not raw passwords) so My SIMUST can sign in."""
    if not push_configured():
        logger.info("SIMUST_PUSH_URL / SIMUST_PUSH_KEY not set; accounts stay on this PC only")
        return
    accounts = {}
    for username, user in (users or {}).items():
        if PLAYER_ID_RE.match(username or ""):
            accounts[username] = public_account_payload(username, user or {})
    if not accounts:
        return
    payload = {"kind": "accounts", "accounts": accounts}
    try:
        flush_queue()
        _post(payload)
        logger.info("Pushed %s accounts to the public host", len(accounts))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, RuntimeError, OSError) as exc:
        logger.warning("Account push failed (%s); will retry from queue", exc)
        enqueue(payload)


_pending_users_push: Optional[Dict[str, Any]] = None
_users_push_timer: Optional[threading.Timer] = None


def push_accounts_async(users: Dict[str, Any], *, force: bool = False) -> None:
    """Push accounts to My SIMUST. ``force`` always sends the latest snapshot.

    Without force, updates within 2s are coalesced so a rename is never dropped
    by the debounce (previous code returned early and lost the new names).
    """
    global _users_push_at, _pending_users_push, _users_push_timer
    snapshot = dict(users or {})

    def _launch(payload: Dict[str, Any]) -> None:
        threading.Thread(
            target=push_accounts, args=(payload,), daemon=True, name="simust-push-users"
        ).start()

    with _users_push_lock:
        _pending_users_push = snapshot
        now = time.time()
        if force or now - _users_push_at >= 2:
            _users_push_at = now
            pending = _pending_users_push
            _pending_users_push = None
            if _users_push_timer is not None:
                try:
                    _users_push_timer.cancel()
                except Exception:
                    pass
                _users_push_timer = None
            _launch(pending)
            return
        # Coalesce: schedule one flush of the latest pending dict.
        if _users_push_timer is not None:
            return
        delay = max(0.05, 2.0 - (now - _users_push_at))

        def _flush_pending() -> None:
            global _users_push_at, _pending_users_push, _users_push_timer
            with _users_push_lock:
                _users_push_timer = None
                pending = _pending_users_push
                _pending_users_push = None
                if pending is None:
                    return
                _users_push_at = time.time()
            _launch(pending)

        _users_push_timer = threading.Timer(delay, _flush_pending)
        _users_push_timer.daemon = True
        _users_push_timer.start()


def push_reports_dir(reports_dir: str, users: Optional[Dict[str, Any]] = None) -> int:
    """Push every player JSON under simust_reports (no videos).

    Sends one session at a time (awaited ingest) instead of kind=reports bulk.
    Host bulk ingest returns HTTP 200 \"accepted\" before write finishes, so My
    SIMUST could stay on No data even after a \"successful\" archive push.
    """
    if not push_configured():
        logger.info("SIMUST_PUSH_URL / SIMUST_PUSH_KEY not set; reports stay on this PC only")
        return 0
    if not reports_dir or not os.path.isdir(reports_dir):
        logger.warning("Reports folder not found: %s", reports_dir)
        return 0
    users = users or {}
    sent = 0
    for player_id in sorted(os.listdir(reports_dir)):
        if not PLAYER_ID_RE.match(player_id):
            continue
        player_dir = os.path.join(reports_dir, player_id)
        if not os.path.isdir(player_dir):
            continue
        index_path = os.path.join(player_dir, "index.json")
        index = []
        if os.path.isfile(index_path):
            try:
                with open(index_path, "r", encoding="utf-8") as f:
                    index = json.load(f) or []
            except Exception:
                index = []
        by_file = {row.get("file"): row for row in index if row.get("file")}
        names = [
            n for n in os.listdir(player_dir)
            if n.endswith(".json") and n not in ("index.json", "progress.json")
        ]
        player_sent = 0
        account = users.get(player_id) or {}
        for name in sorted(names):
            path = os.path.join(player_dir, name)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    report = json.load(f)
            except Exception as exc:
                logger.warning("Skip report %s: %s", path, exc)
                continue
            if not isinstance(report, dict):
                continue
            try:
                # flush_pending=False: do not re-post a huge failed archive between
                # every session (that used to wedge the public site).
                push_session(
                    player_id,
                    report,
                    account,
                    by_file.get(name) or {},
                    flush_pending=False,
                )
                player_sent += 1
                sent += 1
            except Exception as exc:
                logger.warning("Report push failed for %s/%s (%s)", player_id, name, exc)
        if player_sent:
            logger.info("Pushed %s reports for %s", player_sent, player_id)
            try:
                push_accounts({player_id: account})
            except Exception as exc:
                logger.warning("Account push after reports failed for %s (%s)", player_id, exc)
    return sent


def export_accounts_url() -> str:
    if not PUSH_URL:
        return ""
    if PUSH_URL.rstrip("/").endswith("/internal/ingest-player-data"):
        return PUSH_URL.replace("/internal/ingest-player-data", "/internal/export-accounts")
    return PUSH_URL.rsplit("/", 1)[0] + "/export-accounts"


def export_remote_commands_url() -> str:
    if not PUSH_URL:
        return ""
    if PUSH_URL.rstrip("/").endswith("/internal/ingest-player-data"):
        return PUSH_URL.replace("/internal/ingest-player-data", "/internal/export-remote-commands")
    return PUSH_URL.rsplit("/", 1)[0] + "/export-remote-commands"


def _internal_url(suffix: str) -> str:
    if not PUSH_URL:
        return ""
    root = PUSH_URL.rsplit("/", 1)[0]
    return root + "/" + str(suffix or "").lstrip("/")


def pull_elders_jobs(wait_sec: float = 8.0) -> list:
    """Lab PC: take Elders page/API requests queued by the public operator."""
    url = _internal_url("export-elders-jobs")
    if not url or not PUSH_KEY:
        return []
    wait_sec = max(0.0, min(12.0, float(wait_sec or 0.0)))
    if wait_sec > 0:
        url = f"{url}?wait={int(wait_sec * 1000)}"
    body = b""
    req = urllib.request.Request(url, method="GET", headers=_auth_headers(body))
    timeout = max(float(HTTP_TIMEOUT_SEC), wait_sec + 6.0)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    jobs = data.get("jobs") if isinstance(data, dict) else None
    return jobs if isinstance(jobs, list) else []


def post_elders_result(job_id: str, status: int, content_type: str, body: bytes) -> None:
    import base64

    payload = {
        "kind": "elders_result",
        "id": str(job_id or ""),
        "status": int(status or 502),
        "content_type": str(content_type or "application/octet-stream"),
        "body_b64": base64.b64encode(body or b"").decode("ascii"),
    }
    _post(payload)


def post_elders_frame(jpeg: bytes) -> None:
    if not jpeg or not push_configured():
        return
    url = _internal_url("elders-frame")
    headers = {"Content-Type": "image/jpeg"}
    headers.update(_auth_headers(jpeg))
    req = urllib.request.Request(url, data=jpeg, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
        if resp.status >= 300:
            raise RuntimeError(f"Elders frame push returned HTTP {resp.status}")


def pull_remote_accounts() -> Dict[str, Any]:
    """Lab PC: download accounts registered on My SIMUST."""
    url = export_accounts_url()
    if not url or not PUSH_KEY:
        return {}
    body = b""
    req = urllib.request.Request(
        url,
        method="GET",
        headers=_auth_headers(body),
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    accounts = data.get("accounts") if isinstance(data, dict) else None
    return accounts if isinstance(accounts, dict) else {}


def pull_remote_state() -> Dict[str, Any]:
    url = export_accounts_url()
    if not url or not PUSH_KEY:
        return {}
    body = b""
    req = urllib.request.Request(
        url,
        method="GET",
        headers=_auth_headers(body),
    )
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data if isinstance(data, dict) else {}


def merge_remote_reservations(local: list, remote: list, prune_source: str = "", deleted_ids=None) -> int:
    """Union reservations by id. Optionally drop cancelled ids or stale rows from one source."""
    if local is None:
        local = []
    deleted = {item for item in (deleted_ids or []) if item}
    if deleted:
        kept = [item for item in local if item.get("id") not in deleted]
        local[:] = kept
    if prune_source:
        remote_ids = {item.get("id") for item in (remote or []) if item.get("id")}
        local[:] = [
            item for item in local
            if (item.get("source") or "") != prune_source or item.get("id") in remote_ids
        ]
    by_id = {item.get("id"): item for item in local if item.get("id")}
    added = 0
    for item in remote or []:
        rid = (item or {}).get("id")
        if not rid or rid in deleted or rid in by_id:
            continue
        local.append(item)
        added += 1
    return added


def merge_remote_accounts(local: Dict[str, Any], remote: Dict[str, Any]) -> list:
    """Import VPS accounts into the lab. Newer profile stamps win for name/club/etc."""
    added = []
    for username, account in (remote or {}).items():
        username = (username or "").strip()
        if not PLAYER_ID_RE.match(username):
            continue
        account = account or {}
        if username not in local:
            row = {
                "password": account.get("password_hash") or "",
                "name": account.get("name", ""),
                "surname": account.get("surname", ""),
                "role": account.get("role") or "player",
                "club": account.get("club", ""),
                "team": account.get("team", ""),
                "age": account.get("age", ""),
                "gender": account.get("gender", ""),
                "email": account.get("email", ""),
                "birthday": account.get("birthday", ""),
                "progress": account.get("progress") or {
                    "current_level": "L00-Foundation",
                    "unlocked_levels": [],
                    "unlocked_playlists": [],
                    "completed_levels": [],
                    "eligible_levels": [],
                    "session_credits": 0,
                    "challenge_results": {},
                },
            }
            if profile_updated_at(account) > 0:
                row["profile_updated_at"] = profile_updated_at(account)
            local[username] = row
            added.append(username)
            continue
        existing = local[username]
        apply_newer_profile(existing, account)
        if account.get("progress"):
            try:
                import simust_progress

                # Keep lab operator locks sticky: union remote unlocks, then strip
                # anything in manually_locked_* so host pulls cannot re-open them.
                existing["progress"] = simust_progress.merge_progress(
                    existing.get("progress"), account.get("progress")
                )
            except Exception:
                if not existing.get("progress"):
                    existing["progress"] = account["progress"]
        if account.get("password_hash") and not existing.get("password"):
            existing["password"] = account["password_hash"]
    return added


def pull_and_merge_accounts(
    load_users_fn,
    save_users_fn,
    reports_dir: str = "",
    load_reservations_fn=None,
    save_reservations_fn=None,
    apply_reservation_unlocks_fn=None,
    mutate_lock=None,
) -> list:
    global _users_pull_at
    now = time.time()
    with _users_pull_lock:
        if now - _users_pull_at < 8:
            return []
        _users_pull_at = now
    if not push_configured():
        return []
    try:
        remote = pull_remote_state()
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, RuntimeError, OSError, json.JSONDecodeError) as exc:
        logger.warning("Could not pull My SIMUST accounts: %s", exc)
        return []
    remote_accounts = remote.get("accounts") if isinstance(remote.get("accounts"), dict) else {}
    added = []
    if remote_accounts:
        lock = mutate_lock if mutate_lock is not None else threading.Lock()
        with lock:
            local = load_users_fn()
            added = merge_remote_accounts(local, remote_accounts)
            # Re-check disk so a concurrent Manage Players save is not clobbered.
            fresh = load_users_fn()
            for username, row in list(local.items()):
                disk = fresh.get(username)
                if disk is None:
                    fresh[username] = row
                    continue
                if profile_updated_at(disk) > profile_updated_at(row):
                    # Staff edit landed while we merged — keep disk profile, still
                    # allow a strictly newer remote stamp to apply.
                    apply_newer_profile(disk, (remote_accounts or {}).get(username) or {})
                    fresh[username] = disk
                else:
                    fresh[username] = row
            save_users_fn(fresh)
            local = fresh
        if added:
            if reports_dir:
                for username in added:
                    try:
                        folder = os.path.join(reports_dir, username)
                        os.makedirs(folder, exist_ok=True)
                        index_path = os.path.join(folder, "index.json")
                        if not os.path.isfile(index_path):
                            with open(index_path, "w", encoding="utf-8") as f:
                                json.dump([], f)
                    except OSError:
                        pass
            logger.info("Imported %s My SIMUST account(s) into the lab: %s", len(added), ", ".join(added))
    if load_reservations_fn and save_reservations_fn:
        remote_res = remote.get("reservations")
        if isinstance(remote_res, list) and remote_res:
            local_res = load_reservations_fn() or []
            added_res = merge_remote_reservations(local_res, remote_res, prune_source="public")
            save_reservations_fn(local_res)
            if added_res:
                logger.info("Imported %s reservation(s) from My SIMUST", added_res)
            if apply_reservation_unlocks_fn:
                try:
                    apply_reservation_unlocks_fn(local_res)
                except Exception as exc:
                    logger.warning("Could not sync session unlocks from reservations: %s", exc)
    return added


def push_reservations(items: list, deleted_ids=None) -> None:
    if not push_configured():
        return
    payload = {"kind": "reservations", "reservations": items or [], "deleted_ids": list(deleted_ids or [])}
    try:
        _post(payload)
    except Exception as exc:
        logger.warning("Reservation push failed: %s", exc)
        enqueue(payload)


def push_reservations_async(items: list, deleted_ids=None) -> None:
    threading.Thread(
        target=push_reservations,
        args=(items, deleted_ids),
        daemon=True,
        name="simust-push-res",
    ).start()


def push_reports_async(reports_dir: str, users: Optional[Dict[str, Any]] = None) -> None:
    threading.Thread(
        target=push_reports_dir,
        args=(reports_dir, users),
        daemon=True,
        name="simust-push-reports",
    ).start()


def discard_live_session(player_id: str) -> None:
    """Remove the in-progress live_{player} snapshot from the public host."""
    if not player_id or not push_configured():
        return
    payload = {"kind": "discard_live", "player_id": player_id}
    try:
        flush_queue()
        _post(payload)
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, RuntimeError, OSError) as exc:
        logger.warning("Discard live snapshot failed (%s)", exc)


def push_live_session(player_id: str, session_report: Dict[str, Any], user: Optional[Dict[str, Any]]) -> None:
    """Overwrite one live_{player} session on the host while a test is running."""
    live = sanitize_session(session_report)
    session = dict(live.get("session") or {})
    session["id"] = f"live_{player_id}"
    session["live"] = True
    live["session"] = session
    index_entry = {
        "session_id": session["id"],
        "timestamp": session.get("timestamp") or "",
        "level": session.get("level") or "live",
        "live": True,
        "total_actions": live.get("total_actions") or 0,
        "correct": (live.get("statistics") or {}).get("correct", 0),
        "late": (live.get("statistics") or {}).get("late", 0),
        "wrong": (live.get("statistics") or {}).get("wrong", 0),
        "miss": (live.get("statistics") or {}).get("miss", 0),
        "avg_ae": round(float((live.get("statistics") or {}).get("avg_ae") or 0), 2),
        "file": f"{session['id']}.json",
    }
    # Live ticks are every few seconds. Do not resend a queued report archive
    # on each tick — that kept the public site from answering /login.
    push_session(player_id, live, user, index_entry, flush_pending=False)


def pull_remote_commands(wait_sec: float = 20.0) -> list:
    """Pull queued operator commands. wait_sec>0 uses VPS long-poll for fast Play/Stop."""
    url = export_remote_commands_url()
    if not url or not PUSH_KEY:
        return []
    try:
        wait_sec = float(wait_sec or 0.0)
    except (TypeError, ValueError):
        wait_sec = 0.0
    wait_sec = max(0.0, min(25.0, wait_sec))
    if wait_sec > 0:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}wait={int(wait_sec * 1000)}"
    body = b""
    req = urllib.request.Request(
        url,
        method="GET",
        headers=_auth_headers(body),
    )
    # Long-poll needs a timeout longer than the server wait window.
    timeout = max(float(HTTP_TIMEOUT_SEC), wait_sec + 8.0) if wait_sec > 0 else HTTP_TIMEOUT_SEC
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    commands = data.get("commands") if isinstance(data, dict) else None
    return commands if isinstance(commands, list) else []


def ack_remote_commands(ids: list) -> None:
    if not push_configured() or not ids:
        return
    try:
        _post({"kind": "ack_commands", "ids": list(ids)})
    except Exception as exc:
        logger.warning("Remote command ack failed: %s", exc)


def push_lab_status(status: Dict[str, Any], raise_errors: bool = False) -> None:
    if not push_configured():
        if raise_errors:
            raise RuntimeError(push_config_problem() or "push not configured")
        return
    try:
        _post({"kind": "lab_status", "status": status or {}})
    except Exception as exc:
        logger.warning("Lab status push failed: %s", exc)
        if raise_errors:
            raise
