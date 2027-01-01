"""Serve the lab Elders project through the SIMUST operator host.

The phone cannot open 127.0.0.1 on the training PC. Local operator traffic is
proxied to the Elders app. The public operator queues each Elders request and
the lab pulls it, so DO can start and show the project over the internet.
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Dict, List, Optional

_LOCK = threading.Lock()
_WAKE = threading.Event()
_JOBS: List[Dict[str, Any]] = []
_RESULTS: Dict[str, Dict[str, Any]] = {}
_FRAME = b""
_FRAME_AT = 0.0
_VIEWER_UNTIL = 0.0
JOB_TTL_SEC = 25.0
FRAME_FRESH_SEC = 3.0


def rewrite_elders_html(html: str) -> str:
    """Point Elders absolute paths at the /elders prefix on this host."""
    text = str(html or "")
    replacements = (
        ('href="/settings"', 'href="/elders/settings"'),
        ('href="/game1"', 'href="/game1"'),
        ('href="/"', 'href="/elders/"'),
        ('fetch("/', 'fetch("/elders/'),
        ('post("/', 'post("/elders/'),
        ('"/api/', '"/elders/api/'),
        ("'/api/", "'/elders/api/"),
        ('img.src="/stream/stitch?t="+Date.now();', 'img.src="/elders/frame.jpg?t="+Date.now();'),
        ('"/stream/', '"/elders/stream/'),
    )
    for old, new in replacements:
        text = text.replace(old, new)
    # The live page sets the stream URL with a cache buster. Use frame polling
    # so the public host is not held open by one MJPEG response.
    text = text.replace(
        'img.src="/elders/frame.jpg?t="+Date.now();',
        'img.src="/elders/frame.jpg?t="+Date.now();'
        'if(window._eldersFrameTimer)clearInterval(window._eldersFrameTimer);'
        'window._eldersFrameTimer=setInterval(function(){'
        'if(img.style.display!=="none")img.src="/elders/frame.jpg?t="+Date.now();'
        '},300);',
    )
    text = text.replace(
        'img.removeAttribute("src"); img.style.display="none";',
        'if(window._eldersFrameTimer){clearInterval(window._eldersFrameTimer); window._eldersFrameTimer=null;}'
        'img.removeAttribute("src"); img.style.display="none";',
    )
    return text


def mark_viewer() -> None:
    global _VIEWER_UNTIL
    with _LOCK:
        _VIEWER_UNTIL = time.time() + 8.0


def viewer_active() -> bool:
    with _LOCK:
        return time.time() < _VIEWER_UNTIL


def store_frame(jpeg: bytes) -> None:
    global _FRAME, _FRAME_AT
    if not jpeg:
        return
    with _LOCK:
        _FRAME = bytes(jpeg)
        _FRAME_AT = time.time()


def latest_frame() -> bytes:
    with _LOCK:
        if not _FRAME or (time.time() - _FRAME_AT) > FRAME_FRESH_SEC:
            return b""
        return _FRAME


def enqueue_job(method: str, path: str, query: str = "", body: bytes = b"", content_type: str = "") -> str:
    job_id = uuid.uuid4().hex
    job = {
        "id": job_id,
        "method": str(method or "GET").upper(),
        "path": str(path or "/"),
        "query": str(query or ""),
        "body": bytes(body or b""),
        "content_type": str(content_type or ""),
        "created": time.time(),
    }
    with _LOCK:
        _JOBS.append(job)
        _drop_stale_locked()
    _WAKE.set()
    mark_viewer()
    return job_id


def take_jobs(limit: int = 8) -> List[Dict[str, Any]]:
    with _LOCK:
        _drop_stale_locked()
        jobs = _JOBS[: max(1, int(limit or 8))]
        del _JOBS[: len(jobs)]
        if not _JOBS:
            _WAKE.clear()
    return jobs


def wait_jobs(timeout: float = 8.0) -> List[Dict[str, Any]]:
    jobs = take_jobs()
    if jobs:
        return jobs
    _WAKE.wait(timeout=max(0.1, float(timeout or 0.1)))
    return take_jobs()


def store_result(job_id: str, status: int, content_type: str, body: bytes) -> None:
    with _LOCK:
        _RESULTS[str(job_id)] = {
            "status": int(status or 502),
            "content_type": str(content_type or "application/octet-stream"),
            "body": bytes(body or b""),
            "at": time.time(),
        }


def pop_result(job_id: str) -> Optional[Dict[str, Any]]:
    with _LOCK:
        return _RESULTS.pop(str(job_id), None)


def wait_result(job_id: str, timeout: float = 12.0) -> Optional[Dict[str, Any]]:
    deadline = time.time() + max(0.2, float(timeout or 0.2))
    while time.time() < deadline:
        found = pop_result(job_id)
        if found is not None:
            return found
        time.sleep(0.05)
    return pop_result(job_id)


def extract_jpeg(blob: bytes) -> bytes:
    data = bytes(blob or b"")
    start = data.find(b"\xff\xd8")
    end = data.find(b"\xff\xd9", start + 2) if start >= 0 else -1
    if start >= 0 and end > start:
        return data[start : end + 2]
    return b""


def _drop_stale_locked() -> None:
    now = time.time()
    alive = []
    for job in _JOBS:
        if now - float(job.get("created") or 0) <= JOB_TTL_SEC:
            alive.append(job)
    _JOBS[:] = alive
    stale = [key for key, item in _RESULTS.items() if now - float(item.get("at") or 0) > JOB_TTL_SEC]
    for key in stale:
        _RESULTS.pop(key, None)
