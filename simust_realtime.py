"""
SIMUST REALTIME PLAYER - with YOLOv8‑pose for stable player tracking
- Ball detection: BOTH halves (existing YOLO detection)
- Player detection: LEFT half (existing YOLO detection)  +  POLYGON ROI FILTER
- Pose estimation: lightweight YOLOv8‑pose on the player crop
- Tracking point: average of left/right hip keypoints (stable vs. posture changes)
- NO fallback to bounding-box if pose fails
- 1‑Euro filter for smooth, cm‑accurate displacement
- EOP computed using every 8th frame (sampling)
- All existing features: QR-based actions, real-time results, video saving, etc.
- **UPDATED ANALYSIS LOGIC** – simplified return detection, larger thresholds, FINISH_DIST
- **FIXED:** Repeated identical QR codes now trigger new sessions after disappearance
- **NEW:** Player detection restricted to a polygon ROI; polygon drawn in saved video
- **FIX (2026-08-04):** Between‑session data is now included in the analysis to capture late completions.
- **FIX (2026-08-07):** GOAL detection uses dedicated late search (no time limit, no movement filter)
- **NEW (2026-08-07):** Action Efficiency (AE) score computed per action.
- **FIX (2026-08-07):** Late detection for PASS/TARGET/PRESS now uses fallback action_end_time
- **FIX (2026-08-30):** QR block is saved to recognition.json immediately; delayed analysis only sends results.
"""

import cv2
import numpy as np
import threading
import queue
import time
import json
import os
import sys
import re
import math
from datetime import datetime, timedelta
from collections import defaultdict, Counter
from typing import Optional, Tuple, List, Dict
import mss
from ultralytics import YOLO
import torch
import warnings
import signal
import atexit
import gc
import random
import requests

warnings.filterwarnings('ignore', category=FutureWarning)


def display_content_action_id(block_id) -> str:
    """Saved-video overlay label: action S5 is shown as content C5."""
    text = str(block_id or "").strip()
    match = re.match(r"^[SsCc](\d+)$", text)
    if match:
        return "C" + match.group(1)
    return text


def _atomic_replace_json(path: str, payload, *, indent: int = 2) -> None:
    """Unique-temp + replace with Windows sharing-violation retries."""
    path = os.path.abspath(str(path or ""))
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
        last_err = None
        for attempt in range(16):
            try:
                os.replace(tmp, path)
                return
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


# ============================================================================
# CONSTANTS - OPTIMIZED
# ============================================================================

QR_OFFSET_FRAMES = 21
TARGET_FPS = 30.0
QR_OFFSET_SECONDS = QR_OFFSET_FRAMES / TARGET_FPS
# End: wait this many frames after cue goes off before clearing keypoints / ending session
QR_END_OFFSET_FRAMES = 46
QR_END_OFFSET_SECONDS = QR_END_OFFSET_FRAMES / TARGET_FPS
MAX_SESSION_DURATION = 5.0
QR_COOLDOWN = 0.5
# Image-based player: sessions come from image_action_cue.json only.
# Camera QR decode is disabled (high CPU); teammate flash drives keypoints.
CAMERA_QR_ENABLED = False
# Cue ON only. Cue OFF / force_end is ignored.
# On a true cue: wait EDGE_SHIFT frames, show keypoints, hold On frames
# (3s → 60 @ 20 FPS), then clear. No cue-false message is required.
# Camera peaks near 25 FPS and can drop to ~22, so pass, keypoints, and
# the saved video all use a 20 FPS clock.
IMAGE_CUE_FPS = 20.0
IMAGE_CUE_EDGE_SHIFT_FRAMES = 17
IMAGE_CUE_HOLD_FRAMES = 60  # 3.0s @ 20 FPS, fixed — not shortened by the next cue
IMAGE_CUE_CAMERA_LAG_FRAMES = IMAGE_CUE_EDGE_SHIFT_FRAMES  # alias
IMAGE_CUE_KEYPOINT_DELAY_FRAMES = IMAGE_CUE_EDGE_SHIFT_FRAMES
IMAGE_CUE_START_OFFSET_FRAMES = IMAGE_CUE_EDGE_SHIFT_FRAMES
IMAGE_CUE_END_OFFSET_FRAMES = IMAGE_CUE_EDGE_SHIFT_FRAMES
IMAGE_CUE_HOLD_EXTRA_FRAMES = 0
IMAGE_CUE_START_OFFSET_SECONDS = IMAGE_CUE_START_OFFSET_FRAMES / IMAGE_CUE_FPS
IMAGE_CUE_END_OFFSET_SECONDS = IMAGE_CUE_END_OFFSET_FRAMES / IMAGE_CUE_FPS
# Camera-QR flicker guard. Image-cue mode uses 0 so end offset alone controls sync.
QR_DISAPPEAR_DEBOUNCE = 0.35
IMAGE_CUE_END_DEBOUNCE = 0.0
# Dual-field: video QRs for A/B appear together but decoder can lag one ROI by ~1–2s.
# Pair within this window so both fields share the same action id and session clock.
QR_PAIR_WINDOW_SEC = 2.5
SAVE_EVERY_N_ACTIONS = 1


def _start_offset_seconds():
    """Keypoint show delay after cue ON (25 frames with pass image)."""
    if not CAMERA_QR_ENABLED:
        return IMAGE_CUE_START_OFFSET_SECONDS
    return QR_OFFSET_SECONDS


def _end_offset_seconds():
    """Keypoint clear delay after cue OFF (same frame shift as appear)."""
    if not CAMERA_QR_ENABLED:
        return IMAGE_CUE_END_OFFSET_SECONDS
    return QR_END_OFFSET_SECONDS


def _start_offset_frames():
    return IMAGE_CUE_START_OFFSET_FRAMES if not CAMERA_QR_ENABLED else QR_OFFSET_FRAMES


def _end_offset_frames():
    return IMAGE_CUE_END_OFFSET_FRAMES if not CAMERA_QR_ENABLED else QR_END_OFFSET_FRAMES


DEFAULT_RECORDINGS_DIR = "C:/Users/siama/Documents/simust_realtime_recordings"
SIMUST_PLAYER_DIRECTORY = "C:/Users/siama/Documents/simust_player"
IMAGE_ACTION_CUE_FILE = os.path.join(SIMUST_PLAYER_DIRECTORY, "image_action_cue.json")
LIVE_ACTION_RESULT_FILE = os.path.join(SIMUST_PLAYER_DIRECTORY, "live_action_result.json")
TEAMMATE_FLASH_TIMING_FILE = os.path.join(SIMUST_PLAYER_DIRECTORY, "teammate_flash_timing.json")


def _read_teammate_on_gap():
    """Read On/Gap seconds from the frontend boxes (teammate_flash_timing.json)."""
    on_sec, gap_sec = 1.2, 0.5
    try:
        if os.path.isfile(TEAMMATE_FLASH_TIMING_FILE):
            with open(TEAMMATE_FLASH_TIMING_FILE, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
            if "on_sec" in data:
                on_sec = float(data["on_sec"])
            elif "on_ms" in data:
                on_sec = float(data["on_ms"]) / 1000.0
            if "gap_sec" in data:
                gap_sec = float(data["gap_sec"])
            elif "gap_ms" in data:
                gap_sec = float(data["gap_ms"]) / 1000.0
    except Exception:
        pass
    on_sec = max(0.1, min(9.9, float(on_sec)))
    gap_sec = max(0.1, min(9.9, float(gap_sec)))
    return on_sec, gap_sec


def _on_hold_frames(on_sec=None):
    """UI On box → display frames at IMAGE_CUE_FPS (1.5s → 45 frames).

    Session length equals On exactly (no extra frames in the reported duration).
    """
    if on_sec is None:
        on_sec, _ = _read_teammate_on_gap()
    return max(1, int(round(float(on_sec) * IMAGE_CUE_FPS)))


def _cue_on_sec(cue=None):
    """Effective On seconds from cue file, else teammate_flash_timing.json."""
    if isinstance(cue, dict) and cue.get("on_sec") is not None:
        try:
            # Manual / finish_balls hold until the ball — do not clamp to 60s.
            cap = (
                3600.0
                if (cue.get("finish_balls") or cue.get("manual_coach"))
                else 60.0
            )
            return max(0.1, min(cap, float(cue.get("on_sec"))))
        except (TypeError, ValueError):
            pass
    on_sec, _ = _read_teammate_on_gap()
    return on_sec


def _image_cue_stale_sec(cue=None):
    """How long an active cue may sit without a timestamp refresh.

    Plain cues expire at 5s (player heartbeat must refresh during join openings).
    finish_balls keeps the cue alive for the test clock. One field rewriting the
    file (Field B joining, or its next action) used to drop the top-level budget
    and leave only the 2s On time, so both goals were cleared a few seconds later.
    """
    if not isinstance(cue, dict):
        return 5.0
    if not cue.get("finish_balls"):
        return 5.0

    def _num(raw):
        try:
            value = float(raw or 0)
        except (TypeError, ValueError):
            return 0.0
        return value if value > 0 else 0.0

    span = max(_num(cue.get("budget_total_sec")), _num(cue.get("on_sec")))
    fields = cue.get("fields") if isinstance(cue.get("fields"), dict) else {}
    for entry in fields.values():
        if not isinstance(entry, dict):
            continue
        span = max(
            span,
            _num(entry.get("budget_total_sec")),
            _num(entry.get("efficiency_max_sec")),
            _num(entry.get("on_sec")),
        )
    return max(5.0, span) + 2.0

DETECTION_CONF = 0.05  # lower = more ball hits (blurred / distant / Manual finish)
MAX_PLAYERS = 2

COLOR_BALL = (255, 0, 0)
COLOR_PLAYER = (0, 255, 0)
COLOR_GOAL_LINE = (0, 255, 255)
COLOR_QR = (0, 255, 0)
COLOR_CORRECT = (0, 255, 0)
COLOR_LATE = (0, 255, 255)
COLOR_WRONG = (0, 0, 255)
COLOR_HIP = (0, 255, 255)  # cyan for hip point
COLOR_POLYGON = (0, 255, 0)  # green for polygon outline

STITCHED_WIDTH = 3840
STITCHED_HEIGHT = 1080
HALF_WIDTH = STITCHED_WIDTH // 2
# Saved session video: 20 FPS, half resolution, written directly as MP4.
SAVE_VIDEO_FPS = 20.0
SAVE_VIDEO_WIDTH = 1920
SAVE_VIDEO_HEIGHT = 540
SAVE_VIDEO_FOURCC = "MJPG"
SAVE_VIDEO_EXT = ".mp4"

VIZ_FILE = os.path.join(SIMUST_PLAYER_DIRECTORY, "visualization.txt")
SIM_FILE = os.path.join(SIMUST_PLAYER_DIRECTORY, "arena_simulation.txt")
# Admin: 1 = sim cannot unlock/level-up, 2 = sim always hits unlock scores.
SIM_SCORE_MODE_FILE = os.path.join(SIMUST_PLAYER_DIRECTORY, "simulator_score_mode.txt")
SIM_SCORE_MODE_FAIL = 1
SIM_SCORE_MODE_PASS = 2
PAUSE_FILE = os.path.join(SIMUST_PLAYER_DIRECTORY, "pause.txt")
STOP_SAVE_FILE = os.path.join(SIMUST_PLAYER_DIRECTORY, "stop_save.txt")
# Written by app.py before killing the process so the OpenCV feed can close cleanly.
STOP_CAMERA_FILE = os.path.join(SIMUST_PLAYER_DIRECTORY, "stop_camera.txt")
DISPLAY_WIDTH = 1280
DISPLAY_HEIGHT = 720
SIM_FRAME_WIDTH = 1280
SIM_FRAME_HEIGHT = 360

try:
    import simust_fields
    from simust_fields import (
        POLYGON_POINTS,
        POLYGON_POINTS_A,
        POLYGON_POINTS_B,
        FIELD_A_SCREENS,
        FIELD_B_SCREENS,
        QR_ROI_A,
        QR_ROI_B,
        field_config,
        field_for_screens,
        load_active_fields,
        normalize_field,
        polygon_for_field,
        qr_roi_for_field,
        screens_for_field,
        ALL_FIELDS,
    )
except Exception:
    simust_fields = None
    def load_active_fields(path=None):
        return {"A", "B"}
    POLYGON_POINTS_A = [
        (12, 297), (10, 254), (37, 192), (58, 171), (109, 142), (139, 132),
        (204, 103), (444, 105), (503, 133), (532, 147), (582, 180), (609, 202),
        (634, 261), (623, 303), (469, 342), (79, 321), (12, 297),
    ]
    POLYGON_POINTS_B = [
        (654, 285), (652, 242), (675, 179), (695, 159), (748, 124), (776, 112),
        (833, 87), (1090, 87), (1144, 113), (1172, 125), (1225, 159), (1246, 181),
        (1269, 245), (1266, 286), (1105, 323), (717, 302), (654, 285),
    ]
    POLYGON_POINTS = POLYGON_POINTS_A
    FIELD_A_SCREENS = {"2", "3", "4", "12", "13", "14"}
    FIELD_B_SCREENS = {"5", "6", "7", "9", "10", "11"}
    QR_ROI_A = (0, 0, 1920, 540)
    QR_ROI_B = (1920, 0, 3840, 540)

    def field_config(field_id):
        return {"id": str(field_id or "A").upper()}

    def field_for_screens(screens):
        return "A"

    def normalize_field(value):
        return "A" if str(value or "A").upper().startswith("A") else "B"

    def polygon_for_field(field_id):
        return list(POLYGON_POINTS_A if normalize_field(field_id) != "B" else POLYGON_POINTS_B)

    def qr_roi_for_field(field_id):
        return QR_ROI_A if normalize_field(field_id) != "B" else QR_ROI_B

    def screens_for_field(field_id):
        return set(FIELD_A_SCREENS if normalize_field(field_id) != "B" else FIELD_B_SCREENS)

    ALL_FIELDS = {"A": field_config("A"), "B": field_config("B")}

# ============================================================================
# POLYGON ROI – Field A (left) and Field B (right) — HIP person tracking zones
# ============================================================================
# POLYGON_POINTS kept as Field A alias for older call sites.
# Settings → HIP Zone Calibration can override the 17 closed points.


_hip_zone_loaded_at = 0.0


def reload_hip_zone_calibration() -> None:
    """Re-read Settings HIP-zone polygons into POLYGON_POINTS_* (live process)."""
    global _hip_zone_loaded_at
    now = time.monotonic()
    # Detection calls this every frame. Re-reading the file each time made the
    # loop time jump and the FPS number swing.
    if now - _hip_zone_loaded_at < 0.5:
        return
    _hip_zone_loaded_at = now
    if simust_fields is not None and hasattr(simust_fields, "reload_hip_zone_calibration"):
        simust_fields.reload_hip_zone_calibration()

# ============================================================================
# UPDATED ANALYSIS CONSTANTS (from Code A)
# ============================================================================
SCALE = 1.0
CORRECT_THRESHOLD = 40
LATE_SEARCH_DURATION = 2.5          # max late window (slow / long-gap videos)
LATE_SEARCH_MIN = 0.30              # never search less than this after a QR
LATE_SEARCH_GAP_MARGIN = 0.05       # leave a slice before the next action starts
SHORT_SESSION_SEC = 1.8             # T1.2-style QR windows
SHORT_FINISH_DIST = 35.0            # tighter mouth band on short tempo (in-session)
LATE_NEXT_PEEK = 0.22               # short tempo: early frames of next shot may finish previous
PEEK_BETWEEN_MAX_DIST = 140.0       # only peek if BETWEEN already closed toward the target
LATE_OVER_CORRECT_MARGIN = 8.0      # prefer clear Late over a weak in-session Correct
LATE_SESSION_FRACTION = 0.10         # last 10% of the session On time is Late
MIN_MOVEMENT_THRESHOLD = 33
MOVEMENT_RADIUS = 120
LEAVE_THRESHOLD = 200          # kept but not used in simplified check
SEARCH_FRAMES = 15
MIN_NEAR_FRAMES = 3            # kept but not used in simplified check
PRE_FRAMES = 6                 # kept but not used in simplified check
ENTRY_MARGIN = 1.0             # not used in simplified check

# Maximum distance to consider a PASS as a valid finish attempt
FINISH_DIST = 100   # px – increased from 100 to capture all correct actions
# Score a little early so display can clear before light/camera/YOLO lag.
# End screens 1/6 (A1/A6, B1/B6) do NOT get this — nearby balls past those
# cabinets were false-Correct without entering the cylinder.
APPROACH_FINISH_EXTRA_PX = 95.0
# Field numbers / cabinets that require a real cylinder hit (no approach band).
STRICT_CYLINDER_FIELD_NUMS = frozenset({"1", "6"})
STRICT_CYLINDER_CABINETS = frozenset({
    "12", "4",  # A1, A6
    "5", "11",  # B1, B6
    "1", "6",   # bare cabinet ids if used
})
GOAL_POST_SLACK = 0.10  # posts of screens 1 / 7 / 8 count as the goal mouth
GOAL_POST_RADIUS = 30.0  # GOAL mouth endpoints
PASS_POST_RADIUS = 45.0  # PASS/TARGET graze near left/right keypoints
PRESS_POST_RADIUS = 70.0  # PRESS player can finish slightly past the short screen segment
BALL_TRACK_MAX_STEP_PX = 280  # ignore distant junk blobs as the same ball
BALL_RETURN_MAX_STEP_PX = 160  # tighter: come-back must leave the screen continuously
BALL_RETURN_MAX_GAP_SEC = 0.75  # long dropout + far reappear = not a bounce (last-of-video Miss)
BALL_RETURN_GAP_NEAR_PX = 100  # after a long dropout, only keep the ball if it reappears nearby
BALL_RETURN_MAX_AFTER_ARRIVE = 1.25  # unused legacy; gap rule handles false returns
LATE_ANALYSIS_DELAY = LATE_SEARCH_DURATION  # default; live path uses dynamic_late_window when known

PIXEL_TO_METER_SCALE = 0.0259

try:
    import simust_homography
except Exception:
    simust_homography = None

# Screen-specific thresholds (PASS, TARGET, GOAL)
SCREEN_CORRECT_THRESHOLDS = {
    '2': 22,  '3': 30,  '4': 10,   '5': 10,   '6': 13,  '7': 22,
    '9': 22,  '10': 13, '11': 10,  '12': 10,  '13': 30, '14': 30,
    '1': 13,  '8': 13,
    '9L': 40,   '6L': 40,
}
# Activated Players L/R side goals inherit the parent cabinet threshold.
for _cab, _thresh in list(SCREEN_CORRECT_THRESHOLDS.items()):
    if str(_cab).endswith(("L", "R")):
        continue
    for _side in ("L", "R"):
        SCREEN_CORRECT_THRESHOLDS.setdefault(f"{_cab}{_side}", int(_thresh))

# Screen-specific thresholds for PRESS
PRESS_SCREEN_THRESHOLDS = {
    '2': 120,   '3': 120,   '7': 120,   '9': 120,   '13': 120,   '14': 120,
}

# GOAL-specific thresholds (overrides)
GOAL_SCREEN_THRESHOLDS = {
    '8': 73,
    '1': 73,
    '7': 73,  # Field B right-edge goal / keypoint area
}

# Goal lines for 1280x360 (defaults; Settings calibration can override A1–A6 / B1–B6
# plus Activated Players L/R side goals A1L…A6R / B1L…B6R).
GOAL_LINES = {
    "1": {"p0": (629, 293), "p1":  (12, 285)},
    "2": {"p0": (2, 298), "p1": (3, 253)},
    "3": {"p0": (22, 194), "p1": (44, 174)},
    "4": {"p0": (101, 140), "p1": (128, 129)},
    "5": {"p0": (1154, 112), "p1": (1180, 122)},
    "6": {"p0": (1239, 161), "p1": (1260, 180)},
    "7": {"p0":  (1275, 243), "p1": (1272, 287)},
    "8": {"p0": (1269, 276), "p1":  (652, 274)},
    "9": {"p0": (642, 286), "p1": (642, 242)},
    "10": {"p0":  (662, 178), "p1": (682, 158)},
    "11": {"p0":  (741, 121), "p1": (767, 111)},
    "12": {"p0": (513, 133), "p1": (541, 142)},
    "13": {"p0":  (599, 180), "p1":  (620, 198)},
    "14": {"p0": (637, 262), "p1": (636, 303)},
    "9L": {"p0": (642, 241), "p1": (647, 191)},
    "6L": {"p0": (1262, 181), "p1": (1273, 222)},
}


def _seed_side_goal_halves(goal_lines: dict) -> None:
    """Fill missing cabinet L/R halves from the parent mouth (software defaults)."""
    # Screen 1 = L only, screen 6 = R only, screens 2–5 = both.
    side_map = {
        "12": ("L",),      # A1
        "13": ("L", "R"),  # A2
        "14": ("L", "R"),  # A3
        "2": ("L", "R"),   # A4
        "3": ("L", "R"),   # A5
        "4": ("R",),       # A6
        "5": ("L",),       # B1
        "6": ("L", "R"),   # B2
        "7": ("L", "R"),   # B3
        "9": ("L", "R"),   # B4
        "10": ("L", "R"),  # B5
        "11": ("R",),      # B6
    }
    for cab, sides in side_map.items():
        parent = goal_lines.get(cab)
        if not parent:
            continue
        try:
            x0, y0 = float(parent["p0"][0]), float(parent["p0"][1])
            x1, y1 = float(parent["p1"][0]), float(parent["p1"][1])
        except Exception:
            continue
        mx, my = (x0 + x1) * 0.5, (y0 + y1) * 0.5
        for side in sides:
            key = f"{cab}{side}"
            if key in goal_lines:
                continue
            if side == "L":
                a, b = (x0, y0), (mx, my)
            else:
                a, b = (mx, my), (x1, y1)
            dx, dy = b[0] - a[0], b[1] - a[1]
            length = (dx * dx + dy * dy) ** 0.5
            if length < 20.0 and length > 1e-6:
                scale = 20.0 / length
                cx, cy = (a[0] + b[0]) * 0.5, (a[1] + b[1]) * 0.5
                hx, hy = dx * 0.5 * scale, dy * 0.5 * scale
                a = (cx - hx, cy - hy)
                b = (cx + hx, cy + hy)
            goal_lines[key] = {"p0": a, "p1": b}


def _seed_tb_goal_halves(goal_lines: dict) -> None:
    """Ensure A1T/A1B… cabinet aliases exist so Top/Bottom cues keep geometry.

    Live hit-test uses pencil paint for T/B; these lines only anchor drawing /
    fallbacks when paint is missing.
    """
    # New-name → cabinet (same as calibrate SCREEN_TO_CABINET centers).
    centers = {
        "A1": "12", "A2": "13", "A3": "14", "A4": "2", "A5": "3", "A6": "4",
        "B1": "5", "B2": "6", "B3": "7", "B4": "9", "B5": "10", "B6": "11",
    }
    for body, cab in centers.items():
        parent = goal_lines.get(body) or goal_lines.get(cab)
        if not parent:
            continue
        for side in ("T", "B"):
            for key in (f"{body}{side}", f"{cab}{side}"):
                if key not in goal_lines:
                    goal_lines[key] = {
                        "p0": list(parent.get("p0") or []),
                        "p1": list(parent.get("p1") or []),
                    }


def _seed_extra_goal_mouths(goal_lines: dict) -> None:
    """A7 / B7 paint mouths: seed from physical goal lines (cabinet 1 / 8)."""
    for key, src in (("A7", "1"), ("B7", "8")):
        if key in goal_lines:
            continue
        parent = goal_lines.get(src)
        if not parent:
            continue
        goal_lines[key] = {
            "p0": list(parent.get("p0") or []),
            "p1": list(parent.get("p1") or []),
        }


_seed_side_goal_halves(GOAL_LINES)
_seed_tb_goal_halves(GOAL_LINES)
_seed_extra_goal_mouths(GOAL_LINES)

_BUILTIN_GOAL_LINES = {k: dict(v) for k, v in GOAL_LINES.items()}

try:
    import simust_goal_calibrate

    simust_goal_calibrate.apply_overrides_to(GOAL_LINES)
except Exception:
    simust_goal_calibrate = None  # type: ignore


def reload_goal_line_calibration() -> None:
    """Re-read Settings goal-area calibration into GOAL_LINES (live process)."""
    GOAL_LINES.clear()
    for key, line in _BUILTIN_GOAL_LINES.items():
        GOAL_LINES[key] = dict(line)
    if simust_goal_calibrate is None:
        return
    try:
        simust_goal_calibrate.apply_overrides_to(GOAL_LINES)
    except Exception:
        pass

# Probe markers only. Scoring uses GOAL_LINES + proj_t + GOAL_SCREEN_THRESHOLDS.
SUGGESTED_GOAL_HEIGHT_PX = 90
GOAL_PROBE_TRAVEL_S = 1.9
GOAL_SHOT_TRAVEL_S = 0.85
# Real send origin (far pitch, top of the camera). Screen 8 is the live pack.
GOAL_SEND_ORIGIN = {
    "8": (961.0, 82.0),
    "1": (311.0, 103.0),
    "7": (1105.0, 200.0),  # approach Field B screen 7 (right vertical)
}
# Screens that count as full goal mouths (line + send origin + GOAL threshold band)
GOAL_MOUTH_SCREENS = frozenset({"1", "7", "8"})
# TARGET 6L/6R/9L/9R start from the same far-pitch point as GOAL screen 8.
TARGET_FROM_SCREEN8_ORIGIN = frozenset({"6L", "6R", "9L", "9R"})
GOAL_PROBE_ZONES = (
    "line_center",
    "post_a",
    "post_b",
    "upper_center_40",
    "upper_center_90",
    "upper_corner_a",
    "upper_corner_b",
    "outside_20",
    "outside_40",
    "outside_73",
    "outside_100",
    "outside_140",
    "wide_a",
    "wide_b",
)
# Displayed goal circle is this fraction of the old accept distance.
# The last two 0.90 factors make the green finish circle 10% smaller, twice.
# 0.93 shrinks diameter 7%; 1.03 then grows it 3%.
GOAL_CIRCLE_SCALE = 0.65 * 0.70 * 0.90 * 0.90 * 0.90 * 0.90 * 0.93 * 1.03
# Green finish cylinder drawn on top of the circle (pixels in the stitched frame).
FINISH_CYLINDER_HEIGHT_PX = 31
FINISH_CYLINDER_COLOR = (0, 180, 0)
# Live GOAL aims that finish inside that circle, vs shots that miss it.
GOAL_AIM_IN = (
    "line_center",
    "outside_20",
)
GOAL_AIM_OUT = (
    "upper_center_90",
    "upper_corner_a",
    "upper_corner_b",
    "sidestep",
)


def normalize_screen_id(screen):
    """Canonical screen id: '07'/'7' → '7', '9L' stays '9L'."""
    raw = str(screen or "").strip().upper()
    if not raw:
        return ""
    suffix = ""
    if raw.endswith("L") or raw.endswith("R"):
        suffix = raw[-1]
        raw = raw[:-1]
    digits = "".join(ch for ch in raw if ch.isdigit())
    if not digits:
        return str(screen).strip()
    try:
        digits = str(int(digits))
    except ValueError:
        pass
    return digits + suffix


# New field names occupy the old cabinets. A1 is not old cabinet 1.
_NEW_SCREEN_TO_CABINET = {
    "A1": "12", "A2": "13", "A3": "14", "A4": "2", "A5": "3", "A6": "4",
    "B1": "5", "B2": "6", "B3": "7", "B4": "9", "B5": "10", "B6": "11",
    # Paint-only goal mouths (Settings white goal A7 / B7).
    "A7": "1", "B7": "8",
}


def _split_side_suffix(screen):
    """Split A2R / A1T style ids → (body, suffix). Suffix is L/R/T/B or ''."""
    raw = str(screen or "").strip().upper()
    if len(raw) >= 2 and raw[-1] in ("L", "R", "T", "B"):
        body = raw[:-1]
        # Only treat as suffix when the body looks like A1 / B6 / 12.
        if body and (body[0] in ("A", "B") or body.isdigit()):
            return body, raw[-1]
    return raw, ""


def display_screen_id(screen):
    """Name to show. A1 stays A1. Old cabinet 12 stays 12."""
    body, suffix = _split_side_suffix(screen)
    if body in _NEW_SCREEN_TO_CABINET:
        # Top/Bottom are not display mouths — show the parent screen.
        if suffix in ("T", "B"):
            return body
        return body + suffix
    return normalize_screen_id(screen)


def geometry_screen_id(screen):
    """Cabinet whose saved line and threshold this screen uses.

    A1 is drawn on cabinet 12. A bare 12 is still cabinet 12. A bare 1
    stays the old goal-mouth line and is not treated as A1.
    Top/Bottom (A1T / A1B) use the parent mouth line for cylinder fallback.
    """
    body, suffix = _split_side_suffix(screen)
    cabinet = _NEW_SCREEN_TO_CABINET.get(body)
    if cabinet:
        if suffix in ("L", "R"):
            return cabinet + suffix
        # T/B share the parent cabinet geometry; hit-test uses goal paint.
        return cabinet
    return normalize_screen_id(screen)


def screen_base_id(screen):
    return geometry_screen_id(screen).rstrip("LR")


def goal_send_origin(screens):
    """Where GOAL shots start. Prefer explicit goal-mouth screens 1 / 7 / 8."""
    ids = [screen_base_id(s) for s in (screens or [])]
    if "7" in ids:
        return GOAL_SEND_ORIGIN["7"]
    if "8" in ids:
        return GOAL_SEND_ORIGIN["8"]
    if "1" in ids:
        return GOAL_SEND_ORIGIN["1"]
    return GOAL_SEND_ORIGIN["8"]


def target_uses_screen8_origin(screens):
    for screen in screens or []:
        if str(screen).strip().upper() in TARGET_FROM_SCREEN8_ORIGIN:
            return True
    return False


def target_send_origin(screens):
    """TARGET 6L/6R/9L/9R launch from the GOAL screen-8 origin (961, 82)."""
    if target_uses_screen8_origin(screens):
        return GOAL_SEND_ORIGIN["8"]
    return None


def goal_up_axis(p0, p1):
    """Unit perpendicular toward image-up (into the net if the camera faces the goal)."""
    tx, ty = float(p1[0]) - float(p0[0]), float(p1[1]) - float(p0[1])
    nlen = math.hypot(tx, ty) or 1.0
    n1 = (-ty / nlen, tx / nlen)
    n2 = (ty / nlen, -tx / nlen)
    return n1 if n1[1] <= n2[1] else n2


def goal_along_axis(p0, p1):
    tx, ty = float(p1[0]) - float(p0[0]), float(p1[1]) - float(p0[1])
    nlen = math.hypot(tx, ty) or 1.0
    return (tx / nlen, ty / nlen), nlen


def goal_probe_xy(p0, p1, name, height=SUGGESTED_GOAL_HEIGHT_PX):
    along, width = goal_along_axis(p0, p1)
    up = goal_up_axis(p0, p1)
    mid = ((p0[0] + p1[0]) / 2.0, (p0[1] + p1[1]) / 2.0)
    pitch = (-up[0], -up[1])

    def add(origin, ax, ay, dist):
        return (origin[0] + ax * dist, origin[1] + ay * dist)

    table = {
        "line_center": mid,
        "post_a": (float(p0[0]), float(p0[1])),
        "post_b": (float(p1[0]), float(p1[1])),
        "upper_center_40": add(mid, up[0], up[1], 40.0),
        "upper_center_90": add(mid, up[0], up[1], height),
        "upper_corner_a": add(p0, up[0], up[1], height),
        "upper_corner_b": add(p1, up[0], up[1], height),
        "outside_20": add(mid, pitch[0], pitch[1], 20.0),
        "outside_40": add(mid, pitch[0], pitch[1], 40.0),
        "outside_73": add(mid, pitch[0], pitch[1], 73.0),
        "outside_100": add(mid, pitch[0], pitch[1], 100.0),
        "outside_140": add(mid, pitch[0], pitch[1], 140.0),
        "wide_a": add(p0, -along[0], -along[1], 28.0),
        "wide_b": add(p1, along[0], along[1], 28.0),
    }
    return table.get(name, mid)


def region_border_points(p0, p1, depth, home):
    """Points on the acceptance border: dist == depth, plus the post-slack ends.

    The home-side normal points toward ``home``. ``border_out`` sits just past
    the band and must not count as a finish.
    """
    x0, y0 = float(p0[0]), float(p0[1])
    x1, y1 = float(p1[0]), float(p1[1])
    dx, dy = x1 - x0, y1 - y0
    length = math.hypot(dx, dy) or 1.0
    ux, uy = dx / length, dy / length
    nx, ny = -dy / length, dx / length
    mid = ((x0 + x1) / 2.0, (y0 + y1) / 2.0)
    hx, hy = float(home[0]), float(home[1])
    if (hx - mid[0]) * nx + (hy - mid[1]) * ny < 0:
        nx, ny = -nx, -ny
    d = float(depth)
    slack = GOAL_POST_SLACK * length

    def pt(along, side):
        return (x0 + ux * along + nx * side, y0 + uy * along + ny * side)

    return (
        ("border_near", pt(length * 0.50, d)),
        ("border_far", pt(length * 0.50, -d)),
        ("border_post_a", pt(0.0, d)),
        ("border_post_b", pt(length, d)),
        ("border_slack_a", pt(-slack, 0.0)),
        ("border_slack_b", pt(length + slack, 0.0)),
        ("border_out", pt(length * 0.50, d + 12.0)),
    )


def analyze_goal_with_context(action_id, screens, track, full_track, session_duration,
                              movement, direction, goal_lines):
    """GOAL only: software goal line + proj_t (posts included). No Miss.

    Arrival is in_goal_area: perpendicular distance <= screen threshold and a
    valid projection (proj_t in [-slack, 1+slack], posts count). Come-back is
    only a return toward the far-pitch send origin. Passing the line toward
    the camera is a finish, not a return.
    """
    arrival, depth = best_arrival_in_positions(track, screens, goal_lines, "GOAL")
    extra = [p for p in (full_track or []) if p[0] > session_duration + 1e-6]
    late_arrival, late_depth = (
        best_arrival_in_positions(extra, screens, goal_lines, "GOAL") if extra else (None, None)
    )

    result = "Wrong"
    winning_screen = "N/A"
    display_time = "-"
    display_duration = "-"
    min_dist_display = None
    best_proj_t = None
    evidence = None

    if arrival is not None:
        eff, t_hit, screen, proj = arrival
        if arrival_in_late_window(t_hit, session_duration):
            result = "Late"
            evidence = (eff, t_hit, screen, proj)
        else:
            result = "Correct"
            evidence = (eff, t_hit, screen, proj)
    elif late_arrival is not None:
        eff, t_hit, screen, proj = late_arrival
        if not returned_toward_origin(full_track, screen, screens, goal_lines, t_hit, late_depth):
            result = "Late"
            evidence = (eff, t_hit, screen, proj)

    if evidence is not None:
        min_dist_display, t_hit, winning_screen, best_proj_t = evidence
        display_time = f"{t_hit:.3f}"
        display_duration = f"{session_duration:.3f}"
    elif session_duration and float(session_duration) > 0:
        # Wrong: Session Duration = On; ET = full session (negative point)
        display_duration = f"{float(session_duration):.3f}"
        display_time = f"{float(session_duration):.3f}"

    aep = get_aep_orientation(screens, winning_screen)
    finishing_time_val = float(display_time) if display_time != "-" else 0.0
    if session_duration and float(session_duration) > 0 and finishing_time_val > float(session_duration):
        finishing_time_val = float(session_duration)
        display_time = f"{finishing_time_val:.3f}"
    ae = compute_action_efficiency("GOAL", result, finishing_time_val, movement)
    return {
        "Action ID": action_id,
        "Action": "GOAL",
        "Screens": ", ".join(screens),
        "Result": result,
        "Winning Screen": winning_screen,
        "Min Distance (px)": round(min_dist_display, 1) if min_dist_display is not None and min_dist_display != float("inf") else None,
        "Time of Min (s)": display_time,
        "Session Duration (s)": display_duration,
        "Movement (px)": movement,
        "Direction": direction,
        "AEP": aep,
        "proj_t": round(best_proj_t, 3) if best_proj_t is not None else None,
        "AE": ae,
    }

CAPTURE_TRIGGER_FILE = os.path.join(SIMUST_PLAYER_DIRECTORY, "capture_trigger.txt")
CAPTURE_OUTPUT_DIR = os.path.dirname(os.path.abspath(__file__))

# ============================================================================
# MODEL PATHS
# ============================================================================
DETECTION_ENGINE_PATH = "best_b_p.engine"
POSE_ENGINE_PATH = "yolov8n-pose.engine"

# ============================================================================
# HELPER: Point-in-polygon test
# ============================================================================
def is_inside_polygon(pt, polygon):
    """Return True if point (x,y) is inside the polygon."""
    if not polygon:
        return True
    return cv2.pointPolygonTest(np.array(polygon, dtype=np.int32), (float(pt[0]), float(pt[1])), False) >= 0


# Pass mouths A1–A6 / B1–B6: the goal hides on entry. Finish is decided by
# ball heading inside the goal area only (no HIP / red-zone dependency).
PASS_HIP_HOLD_FRAMES = 7  # legacy sim timing only; live Correct no longer waits
# After a goal-area hit, lock inbound heading on the first step ≥ this length.
PASS_DIR_MIN_STEP_PX = 3.0
# Direction-change latch needs a real move inside goal paint.
PASS_DIR_REVERSE_MIN_STEP_PX = 3.0
# Huge leave jumps (ball disappears across the frame) look like big turns —
# those must not Correct. Real screen bounces stay under this length.
PASS_DIR_REVERSE_MAX_STEP_PX = 100.0
# Hit screen and return: go→return heading change >15° while still in goal
# paint → Correct. Straight through with no turn → Wrong on exit.
PASS_DIR_CHANGE_DEG = 15.0
# Real dual-field play runs YOLO on both halves. A dropped track used to leave
# the goal hidden forever (missing frames are not an exit). Restore after this.
PASS_HIP_MISS_RESTORE_SEC = 0.6


def _heading_deg(dx: float, dy: float) -> float:
    return math.degrees(math.atan2(float(dy), float(dx)))


def _heading_delta_deg(a: float, b: float) -> float:
    d = abs(float(a) - float(b)) % 360.0
    return d if d <= 180.0 else 360.0 - d


def _pass_heading_from_step(x0, y0, x1, y1, min_step=None):
    """Degrees of travel from (x0,y0)→(x1,y1), or None if the step is too short."""
    dx = float(x1) - float(x0)
    dy = float(y1) - float(y0)
    need = float(PASS_DIR_MIN_STEP_PX if min_step is None else min_step)
    if math.hypot(dx, dy) < need:
        return None
    return _heading_deg(dx, dy)


def _pass_reverse_latched(inbound_deg, prev_xy, next_xy, in_goal: bool, in_hip: bool = False) -> bool:
    """True when heading changes >15° while the ball is still in the goal area.

    Shared by live `_advance_pass_hip_watch` and offline `pass_hip_from_block`.
    Correct detection uses goal paint only — red HIP zone is never required.
    ``in_hip`` is accepted for call-site compatibility and ignored.
    """
    del in_hip
    if not in_goal or inbound_deg is None or prev_xy is None or next_xy is None:
        return False
    try:
        span = math.hypot(
            float(next_xy[0]) - float(prev_xy[0]),
            float(next_xy[1]) - float(prev_xy[1]),
        )
    except (TypeError, ValueError, IndexError):
        return False
    if span < float(PASS_DIR_REVERSE_MIN_STEP_PX):
        return False
    if span > float(PASS_DIR_REVERSE_MAX_STEP_PX):
        return False
    step_deg = _pass_heading_from_step(
        prev_xy[0],
        prev_xy[1],
        next_xy[0],
        next_xy[1],
        min_step=PASS_DIR_REVERSE_MIN_STEP_PX,
    )
    if step_deg is None:
        return False
    return (
        _heading_delta_deg(float(inbound_deg), float(step_deg))
        >= float(PASS_DIR_CHANGE_DEG)
    )


def _pass_needs_hip_watch(action, sid, block=None) -> bool:
    """PASS finish_balls / Manual mouths watch goal heading before Correct."""
    if str(action or "").upper() != "PASS":
        return False
    shown = str(sid or "").strip().upper()
    if not shown or shown.endswith("L") or shown.endswith("R"):
        return False
    if is_pass_main_goal(sid):
        return True
    block = block or {}
    return bool(block.get("finish_balls") or block.get("manual_coach"))
# A fast ball can cross most of a half between two processed frames.
PASS_BALL_JUMP_PX = 640
# A detection farther than this from the tracked ball is a different object.
PASS_BALL_TRACK_PX = 320
# Mode 1 only. The ball glides so it can be followed by eye, then the
# next action starts. Mode 2 keeps the short travel.
MODE1_APPROACH_S = 4.0
MODE1_RETURN_S = 3.5
MODE1_OTHER_TRAVEL_S = 4.5
_PASS_MAIN_GOALS = {f"A{i}" for i in range(1, 7)} | {f"B{i}" for i in range(1, 7)}


_PASS_MAIN_CABINETS = frozenset({
    "12", "13", "14", "2", "3", "4",  # Field A mouths
    "5", "6", "7", "9", "10", "11",  # Field B mouths
})


def is_pass_main_goal(screen) -> bool:
    """True for pass goal mouths A1–A6 and B1–B6 (not L/R side goals).

    Cabinet ids for those mouths also count so the Goal Area + HIP watch
    still runs when a cue uses 12/5 instead of A1/B1.
    """
    shown = display_screen_id(screen).strip().upper()
    if not shown or shown.endswith("L") or shown.endswith("R"):
        return False
    if shown in _PASS_MAIN_GOALS:
        return True
    body = shown.rstrip("LR")
    if body in _PASS_MAIN_GOALS:
        return True
    return body in _PASS_MAIN_CABINETS


_CABINET_HIP_FIELD = {
    "12": "A", "13": "A", "14": "A", "2": "A", "3": "A", "4": "A",
    "5": "B", "6": "B", "7": "B", "9": "B", "10": "B", "11": "B",
}


def hip_field_for_screen(screen, field=None) -> str:
    """Field whose painted HIP loop is drawn for this goal (display / false-ball filter).

    Correct finish no longer depends on this red zone.
    """
    if field:
        fid = str(field).strip().upper()[:1]
        if fid in ("A", "B"):
            return fid
    shown = display_screen_id(screen).strip().upper()
    if shown.startswith("B"):
        return "B"
    if shown.startswith("A"):
        return "A"
    return _CABINET_HIP_FIELD.get(shown.rstrip("LR"), "A")


def hip_polygon_for_screen(screen, field=None):
    """Software HIP polygon. A saved pencil loop is checked before this."""
    if hip_field_for_screen(screen, field) == "B":
        return POLYGON_POINTS_B
    return POLYGON_POINTS_A


def ball_overlaps_hip(xy, screen, radius=0.0, field=None) -> bool:
    """True when the ball center or its body still meets the HIP zone.

    A painted loop is the zone. The old 17-point outline is used only when
    that field has no saved paint. ``radius`` is the distance from the
    bounding-box center to the box edge, so the edge can touch the loop
    while the center is still outside.
    """
    if xy is None:
        return False
    fid = hip_field_for_screen(screen, field)
    try:
        import simust_hip_calibrate as _hip_paint

        painted = _hip_paint.zone_contains(
            fid,
            float(xy[0]),
            float(xy[1]),
            radius,
        )
        if painted is not None:
            return bool(painted)
    except Exception:
        pass
    polygon = hip_polygon_for_screen(screen, fid)
    if not polygon:
        return True
    try:
        dist = cv2.pointPolygonTest(
            np.array(polygon, dtype=np.int32),
            (float(xy[0]), float(xy[1])),
            True,
        )
        reach = max(0.0, float(radius))
    except (TypeError, ValueError):
        return False
    return float(dist) >= -reach

# ============================================================================
# POSE DETECTOR CLASS (unchanged)
# ============================================================================

class PoseDetector:
    def __init__(self, engine_path: str):
        self.model = None
        if os.path.exists(engine_path):
            try:
                self.model = YOLO(engine_path)
                print(f"Pose model loaded: {engine_path}")
            except Exception as e:
                print(f"Failed to load pose engine: {e}")
        else:
            print(f"Pose engine not found at {engine_path} – pose will not be used.")

    def get_hip_point(self, cropped_img: np.ndarray) -> Optional[Tuple[float, float]]:
        """
        Run pose inference on a cropped image (player region) and return the
        average of left/right hip keypoints (indices 11 and 12).
        Returns (x, y) in the crop's local coordinates, or None if not found.
        """
        if self.model is None or cropped_img is None or cropped_img.size == 0:
            return None
        try:
            results = self.model(cropped_img, verbose=False, conf=0.3)
            if not results or len(results) == 0:
                return None
            result = results[0]
            if result.keypoints is None or len(result.keypoints) == 0:
                return None
            # Get keypoints for the first person
            kpts = result.keypoints.xy[0].cpu().numpy()  # (17, 2)
            # Keypoint indices: 11 = left hip, 12 = right hip
            left_hip = kpts[11]
            right_hip = kpts[12]
            # Check if either is (0,0) – invalid
            if (left_hip[0] == 0 and left_hip[1] == 0) or (right_hip[0] == 0 and right_hip[1] == 0):
                return None
            # Average
            hip_x = (left_hip[0] + right_hip[0]) / 2.0
            hip_y = (left_hip[1] + right_hip[1]) / 2.0
            return (hip_x, hip_y)
        except Exception as e:
            return None

# ============================================================================
# 1-EURO FILTER (unchanged)
# ============================================================================

class OneEuroFilter:
    """Simple 1-Euro filter for real-time smoothing."""
    def __init__(self, min_cutoff=1.0, beta=0.0, d_cutoff=1.0):
        self.min_cutoff = min_cutoff
        self.beta = beta
        self.d_cutoff = d_cutoff
        self.x_prev = None
        self.dx_prev = None
        self.t_prev = None

    def filter(self, x, t=None):
        if t is None:
            t = time.time()
        if self.x_prev is None:
            self.x_prev = x
            self.dx_prev = 0.0
            self.t_prev = t
            return x
        dt = max(0.001, t - self.t_prev)
        dx = (x - self.x_prev) / dt
        d_cutoff = self.d_cutoff + self.beta * abs(dx)
        tau = 1.0 / (2.0 * 3.14159 * (self.min_cutoff + d_cutoff))
        alpha = 1.0 / (1.0 + tau / dt)
        x_filt = alpha * x + (1 - alpha) * self.x_prev
        self.x_prev = x_filt
        self.dx_prev = dx
        self.t_prev = t
        return x_filt

# ============================================================================
# DETECTION TRACKER (modified to filter players by polygon)
# ============================================================================

class DetectionTracker:
    def __init__(self, require_models=True):
        self.detection_model = None
        self.pose_detector = PoseDetector("")
        self.detection_conf = DETECTION_CONF
        self.max_players = MAX_PLAYERS
        self.half_width = HALF_WIDTH
        self.filter_x = OneEuroFilter(min_cutoff=1.0, beta=0.5)
        self.filter_y = OneEuroFilter(min_cutoff=1.0, beta=0.5)
        self.filters_by_field = {
            "A": (OneEuroFilter(min_cutoff=1.0, beta=0.5), OneEuroFilter(min_cutoff=1.0, beta=0.5)),
            "B": (OneEuroFilter(min_cutoff=1.0, beta=0.5), OneEuroFilter(min_cutoff=1.0, beta=0.5)),
        }
        self.total_balls_detected = 0
        self.total_players_detected = 0
        self.frame_process_count = 0
        self.last_fps_time = time.time()
        self.current_fps = 0
        self._pose_hold = {}
        self.polygon = POLYGON_POINTS_A
        self.polygons = {"A": POLYGON_POINTS_A, "B": POLYGON_POINTS_B}

        cuda_ok = torch.cuda.is_available()
        engine_ok = os.path.exists(DETECTION_ENGINE_PATH)
        if not cuda_ok or not engine_ok:
            msg = "CUDA not available." if not cuda_ok else f"{DETECTION_ENGINE_PATH} not found."
            if require_models:
                print(f"ERROR: {msg} .engine files require GPU.")
                sys.exit(1)
            print(f"Arena simulation: skipping detection models ({msg})")
            self.pose_detector = PoseDetector("")
            return
        try:
            self.detection_model = YOLO(DETECTION_ENGINE_PATH)
            print(f"Detection model loaded: {DETECTION_ENGINE_PATH}")
        except Exception as e:
            print(f"Failed to load detection engine: {e}")
            if require_models:
                sys.exit(1)
            print("Arena simulation: continuing without detection model.")
            return
        if os.path.exists(POSE_ENGINE_PATH):
            self.pose_detector = PoseDetector(POSE_ENGINE_PATH)

    def detect_objects(self, frame, active_fields=None):
        """Balls/players only on active field halves (saves GPU when A-only or B-only)."""
        if self.detection_model is None:
            return [], []

        active = set(active_fields) if active_fields else {"A", "B"}
        if not active:
            active = {"A", "B"}

        orig_h, orig_w = frame.shape[:2]
        mid_x = orig_w // 2

        balls = []
        players = []

        try:
            if "A" in active:
                left_half = frame[:, :mid_x]
                results_left = self.detection_model(left_half, verbose=False, conf=self.detection_conf, iou=0.45)
                for result in results_left:
                    if result.boxes is None:
                        continue
                    for box in result.boxes:
                        class_id = int(box.cls)
                        confidence = float(box.conf)
                        xyxy = box.xyxy[0].cpu().numpy()
                        x1 = int(xyxy[0]); y1 = int(xyxy[1]); x2 = int(xyxy[2]); y2 = int(xyxy[3])
                        x1 = max(0, min(x1, mid_x-1)); y1 = max(0, min(y1, orig_h-1))
                        x2 = max(x1+1, min(x2, mid_x)); y2 = max(y1+1, min(y2, orig_h))
                        center = [(x1+x2)//2, (y1+y2)//2]
                        det = {
                            'center': center, 'bbox': [x1, y1, x2, y2],
                            'confidence': round(confidence, 3), 'field': 'A',
                        }
                        if class_id == 0:
                            balls.append(det)
                        elif class_id == 1:
                            players.append(det)

            if "B" in active:
                right_half = frame[:, mid_x:]
                results_right = self.detection_model(right_half, verbose=False, conf=self.detection_conf, iou=0.45)
                for result in results_right:
                    if result.boxes is None:
                        continue
                    for box in result.boxes:
                        class_id = int(box.cls)
                        confidence = float(box.conf)
                        xyxy = box.xyxy[0].cpu().numpy()
                        x1 = int(xyxy[0]) + mid_x
                        y1 = int(xyxy[1])
                        x2 = int(xyxy[2]) + mid_x
                        y2 = int(xyxy[3])
                        x1 = max(mid_x, min(x1, orig_w-1)); y1 = max(0, min(y1, orig_h-1))
                        x2 = max(x1+1, min(x2, orig_w)); y2 = max(y1+1, min(y2, orig_h))
                        center = [(x1+x2)//2, (y1+y2)//2]
                        det = {
                            'center': center, 'bbox': [x1, y1, x2, y2],
                            'confidence': round(confidence, 3),
                            'field': 'B',
                        }
                        if class_id == 0:
                            balls.append(det)
                        elif class_id == 1:
                            players.append(det)
        except Exception:
            pass

        # Filter players into Field A / Field B HIP zones (Settings may recalibrate)
        reload_hip_zone_calibration()
        self.polygon = POLYGON_POINTS_A
        self.polygons = {"A": POLYGON_POINTS_A, "B": POLYGON_POINTS_B}
        poly_a = (self.polygons or {}).get("A") or self.polygon
        poly_b = (self.polygons or {}).get("B")
        filtered = []
        for p in players:
            feet = ((p['bbox'][0] + p['bbox'][2]) // 2, p['bbox'][3])
            in_a = bool(poly_a) and is_inside_polygon(feet, poly_a)
            in_b = bool(poly_b) and is_inside_polygon(feet, poly_b)
            if in_a and not in_b:
                p['field'] = 'A'
                filtered.append(p)
            elif in_b and not in_a:
                p['field'] = 'B'
                filtered.append(p)
            elif in_a and in_b:
                # Prefer the half the bbox center sits in
                p['field'] = 'A' if p['center'][0] < mid_x else 'B'
                filtered.append(p)
            elif not poly_a and not poly_b:
                filtered.append(p)
        players = [p for p in filtered if p.get("field") in active]

        players.sort(key=lambda p: (p['bbox'][2]-p['bbox'][0]) * (p['bbox'][3]-p['bbox'][1]), reverse=True)
        # Keep up to 1 player per active field
        by_field = {"A": [], "B": []}
        other = []
        for p in players:
            fid = p.get("field")
            if fid in by_field and fid in active and len(by_field[fid]) < 1:
                by_field[fid].append(p)
            else:
                other.append(p)
        players = by_field["A"] + by_field["B"]
        max_keep = max(len(active), self.max_players)
        for p in other:
            if len(players) >= max_keep:
                break
            if p.get("field") in active:
                players.append(p)

        balls = [b for b in balls if b.get("field") in active]

        self.total_balls_detected += len(balls)
        self.total_players_detected += len(players)

        return balls, players

    def get_player_tracking_point_for_field(self, frame, players, field_id, current_timestamp, session_start_timestamp):
        # Pose is a second model. Running it on every camera frame, on both
        # fields, is what pulled the loop from 30 FPS down into the 30s/40s
        # on the (previously double-counted) display. Hold the last hip for
        # two frames at 30 FPS.
        now = time.perf_counter()
        held = (getattr(self, "_pose_hold", None) or {}).get(field_id)
        if held is not None and (now - float(held[0])) < (2.0 / TARGET_FPS):
            return held[1], held[2]
        field_players = [p for p in (players or []) if p.get("field") == field_id] or [
            p for p in (players or [])
            if (field_id == "A" and p["center"][0] < frame.shape[1] // 2)
            or (field_id == "B" and p["center"][0] >= frame.shape[1] // 2)
        ]
        fx, fy = self.filters_by_field.get(field_id, (self.filter_x, self.filter_y))
        point = self.get_player_tracking_point(
            frame, field_players, current_timestamp, session_start_timestamp,
            filter_x=fx, filter_y=fy,
        )
        if point[0] is not None and point[1] is not None:
            hold = getattr(self, "_pose_hold", None)
            if hold is None:
                hold = {}
                self._pose_hold = hold
            hold[field_id] = (now, point[0], point[1])
        return point

    def get_player_tracking_point(self, frame, players, current_timestamp, session_start_timestamp,
                                  filter_x=None, filter_y=None):
        """
        Returns a stable tracking point (x, y) for the main player.
        Uses pose hip keypoints if available, else returns (None, None).
        NO FALLBACK to bounding-box bottom-centre.
        """
        if not players:
            return None, None

        # Choose the largest player (closest to camera)
        main_player = max(players, key=lambda p: (p['bbox'][2]-p['bbox'][0]) * (p['bbox'][3]-p['bbox'][1]))
        x1, y1, x2, y2 = main_player['bbox']
        crop = frame[y1:y2, x1:x2]

        hip_point = None
        if crop.size > 0 and self.pose_detector.model is not None:
            hip = self.pose_detector.get_hip_point(crop)
            if hip is not None:
                # Convert local crop coords back to full frame coords
                hip_x = x1 + hip[0]
                hip_y = y1 + hip[1]
                hip_point = (hip_x, hip_y)

        if hip_point is None:
            # No valid pose – return None (skip this frame for EOP)
            return None, None

        # Apply 1‑Euro smoothing (per-field filters when dual-field tracking)
        fx = filter_x if filter_x is not None else self.filter_x
        fy = filter_y if filter_y is not None else self.filter_y
        rel_time = current_timestamp - session_start_timestamp
        smooth_x = fx.filter(hip_point[0], rel_time)
        smooth_y = fy.filter(hip_point[1], rel_time)

        return smooth_x, smooth_y

    def update_fps(self):
        current_time = time.time()
        elapsed = current_time - self.last_fps_time
        if elapsed >= 1.0:
            self.current_fps = self.frame_process_count / elapsed
            self.frame_process_count = 0
            self.last_fps_time = current_time
        return self.current_fps

    def increment_frame_count(self):
        self.frame_process_count += 1

    def flush_resources(self):
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

# ============================================================================
# UPDATED ANALYSIS FUNCTIONS (from code A – simplified logic)
# ============================================================================

def post_radius_for(action_type):
    if action_type == "GOAL":
        return GOAL_POST_RADIUS
    if action_type == "PRESS":
        return PRESS_POST_RADIUS
    return PASS_POST_RADIUS


def finishing_return_origin(action_type, screens, track):
    """Player/send side of a come-back. Junk lights on the far camera are not a return."""
    if action_type == "GOAL":
        return goal_send_origin(screens)
    if action_type == "TARGET":
        origin = target_send_origin(screens)
        if origin is not None:
            return origin
    if track:
        return (float(track[0][1]), float(track[0][2]))
    return ArenaSimulator.BALL_HOME


def append_continuing_ball(
    track,
    extra,
    max_step_px=BALL_TRACK_MAX_STEP_PX,
    max_gap_sec=BALL_RETURN_MAX_GAP_SEC,
    gap_near_px=BALL_RETURN_GAP_NEAR_PX,
):
    """Keep one ball identity.

    Far jumps are ignored. A long dropout that reappears far away (typical
    last-of-video BETWEEN motion) ends the track. A brief dropout near the
    screen can still continue into a real bounce.
    """
    merged = list(track or [])
    extra_f = extra or []
    if extra_f and len(extra_f) >= 3:
        extra_f = filter_static_ball_positions(extra_f) or []
    prev = (merged[-1][0], merged[-1][1], merged[-1][2]) if merged else None
    for t, x, y in extra_f:
        if prev is not None:
            dt = float(t) - float(prev[0])
            dist = math.hypot(float(x) - prev[1], float(y) - prev[2])
            if dist > max_step_px:
                continue
            if dt > max_gap_sec and dist > gap_near_px:
                break
        merged.append((t, x, y))
        prev = (float(t), float(x), float(y))
    return merged


def get_positions_from_data(data, key, scale=SCALE):
    positions = []
    for entry in data:
        t = entry.get('t', 0.0)
        if key in entry and entry[key]:
            for pos in entry[key]:
                if isinstance(pos, list) and len(pos) >= 2:
                    try:
                        x = int(float(pos[0]) * scale)
                        y = int(float(pos[1]) * scale)
                        positions.append((t, x, y))
                    except (ValueError, TypeError):
                        continue
    return positions

def get_unique_trajectory(positions):
    seen = set()
    unique = []
    for t, x, y in positions:
        key = (x, y)
        if key not in seen:
            seen.add(key)
            unique.append((t, x, y))
    return unique

def compute_projection(point, p0, p1):
    x0, y0 = point
    x1, y1 = p0
    x2, y2 = p1
    vx, vy = x2 - x1, y2 - y1
    len2 = vx*vx + vy*vy
    if len2 < 1e-6:
        return float('inf'), 0.0, float('inf'), float('inf')
    proj_t = ((x0 - x1)*vx + (y0 - y1)*vy) / len2
    px = x1 + proj_t * vx
    py = y1 + proj_t * vy
    dist = math.hypot(x0 - px, y0 - py)
    dist_left = math.hypot(x0 - x1, y0 - y1)
    dist_right = math.hypot(x0 - x2, y0 - y2)
    return dist, proj_t, dist_left, dist_right

def get_effective_distance(point, p0, p1):
    dist_seg, proj_t, d_left, d_right = compute_projection(point, p0, p1)
    if proj_t < 0:
        eff_dist = d_left
    elif proj_t > 1:
        eff_dist = d_right
    else:
        eff_dist = dist_seg
    return eff_dist, proj_t

def get_screen_info(screen, goal_lines):
    keys = []
    for key in (
        str(screen or "").strip(),
        str(screen or "").strip().upper(),
        display_screen_id(screen),
        geometry_screen_id(screen),
        normalize_screen_id(screen),
        screen_base_id(screen),
    ):
        if key and key not in keys:
            keys.append(key)
    line = None
    for key in keys:
        if key in goal_lines:
            line = goal_lines[key]
            break
    if line is None:
        return None, None
    return line['p0'], line['p1']

def remove_static_positions(positions):
    if not positions or len(positions) < 5:
        return positions
    rounded = [(round(x/5)*5, round(y/5)*5) for _, x, y in positions]
    counter = Counter(rounded)
    total_frames = len(positions)
    static_threshold = 0.10 * total_frames
    static_cells = {cell for cell, count in counter.items() if count > static_threshold}
    if not static_cells:
        return positions
    filtered = []
    for t, x, y in positions:
        cell = (round(x/5)*5, round(y/5)*5)
        if cell not in static_cells:
            filtered.append((t, x, y))
    return filtered

def is_ball_moving(positions, min_movement=MIN_MOVEMENT_THRESHOLD):
    if not positions or len(positions) < 2:
        return False
    unique_positions = get_unique_trajectory(positions)
    if len(unique_positions) < 2:
        return False
    max_x = max(p[1] for p in unique_positions)
    min_x = min(p[1] for p in unique_positions)
    max_y = max(p[2] for p in unique_positions)
    min_y = min(p[2] for p in unique_positions)
    total_movement = math.hypot(max_x - min_x, max_y - min_y)
    return total_movement > min_movement

def filter_static_ball_positions(positions):
    if not positions or len(positions) < 3:
        return positions
    filtered = remove_static_positions(positions)
    if not filtered or len(filtered) < 3:
        if is_ball_moving(positions):
            return positions
        else:
            return []
    if not is_ball_moving(filtered):
        if is_ball_moving(positions):
            return positions
        else:
            return []
    return filtered

def filter_positions_near_goal_lines(positions, screens, goal_lines, radius=MOVEMENT_RADIUS):
    if not positions:
        return []
    near_positions = []
    for screen in screens:
        p0, p1 = get_screen_info(screen, goal_lines)
        if p0 is None:
            continue
        for t, x, y in positions:
            dist, _, _, _ = compute_projection((x, y), p0, p1)
            if dist <= radius:
                near_positions.append((t, x, y))
    if not near_positions:
        return []
    seen = set()
    unique_near = []
    for t, x, y in near_positions:
        key = (x, y)
        if key not in seen:
            seen.add(key)
            unique_near.append((t, x, y))
    return unique_near

def find_min_distance_to_screens(positions, screens, goal_lines, require_movement=True, use_near_filter=False):
    if not positions:
        return None, float('inf'), None, None
    filtered = filter_static_ball_positions(positions)
    if not filtered:
        return None, float('inf'), None, None

    if require_movement:
        if use_near_filter:
            near_positions = filter_positions_near_goal_lines(filtered, screens, goal_lines)
        else:
            near_positions = filtered
        if not is_ball_moving(near_positions):
            return None, float('inf'), None, None

    unique_positions = get_unique_trajectory(filtered)

    best_screen = None
    best_dist = float('inf')
    best_time = None
    best_proj_t = None

    for screen in screens:
        p0, p1 = get_screen_info(screen, goal_lines)
        if p0 is None:
            continue
        min_dist = float('inf')
        min_time = None
        min_proj = None
        for t, x, y in unique_positions:
            eff_dist, proj_t = get_effective_distance((x, y), p0, p1)
            if eff_dist < min_dist:
                min_dist = eff_dist
                min_time = t
                min_proj = proj_t
        if min_dist < best_dist:
            best_dist = min_dist
            best_screen = screen
            best_time = min_time
            best_proj_t = min_proj

    return best_screen, best_dist, best_time, best_proj_t

def _field_a_pair_cabinet(screen: str) -> str:
    """Map a Field B cabinet/side id onto its Field A pair (B2→13, B2L→13L).

    Cylinder volume and accept depth on B must match the matching A screen.
    """
    geom = geometry_screen_id(screen)
    if not geom:
        return ""
    base = geom.rstrip("LR")
    side = geom[len(base):] if geom != base else ""
    # Defined later; fall back safely if import order ever changes.
    pair_map = globals().get("_B_TO_A_CABINET") or {}
    a_base = pair_map.get(base, base)
    return f"{a_base}{side}"


def get_threshold_for_screen(screen: str, action_type: str) -> float:
    screen = geometry_screen_id(screen)
    # Size/accept depth: Field B uses the matching Field A threshold.
    paired = _field_a_pair_cabinet(screen) or screen
    keys = []
    for key in (paired, screen):
        if key and key not in keys:
            keys.append(key)
        base = str(key or "").rstrip("LR")
        if base and base not in keys:
            keys.append(base)

    if action_type == 'PRESS':
        for key in keys:
            if key in PRESS_SCREEN_THRESHOLDS:
                return PRESS_SCREEN_THRESHOLDS[key]
        return 100

    if action_type == 'GOAL':
        for key in keys:
            if key in GOAL_SCREEN_THRESHOLDS:
                return GOAL_SCREEN_THRESHOLDS[key]
        for key in keys:
            if key in SCREEN_CORRECT_THRESHOLDS:
                return SCREEN_CORRECT_THRESHOLDS[key]
        return CORRECT_THRESHOLD

    # PASS, TARGET
    for key in keys:
        if key in SCREEN_CORRECT_THRESHOLDS:
            return SCREEN_CORRECT_THRESHOLDS[key]
    return CORRECT_THRESHOLD

# ============================================================================
# GOAL-specific late search – no time limit, no filtering, no movement check
# ============================================================================
def search_goal_late(current_index: int, all_data: List[dict],
                     screens: List[str], goal_lines: Dict,
                     key: str, action_end_time: datetime) -> Tuple[bool, Optional[str], Optional[float], float, Optional[float]]:
    """
    Searches all blocks after current_index for any ball position that:
    - Has valid projection (0 <= proj_t <= 1)
    - Distance to goal line <= threshold for that screen
    Returns (found, screen, time_offset_from_action_end, distance, proj_t)
    """
    if current_index + 1 >= len(all_data):
        return False, None, None, float('inf'), None

    best_screen = None
    best_dist = float('inf')
    best_time_offset = None
    best_proj_t = None

    def get_goal_threshold(screen: str) -> float:
        return get_threshold_for_screen(screen, 'GOAL')

    for idx in range(current_index + 1, len(all_data)):
        block = all_data[idx]
        block_start_str = block.get('start_time')
        if not block_start_str:
            continue
        try:
            block_start = datetime.strptime(block_start_str, "%H:%M:%S.%f")
        except:
            continue

        block_data = block.get('data', [])
        if not block_data:
            continue

        # Raw ball positions – no static filter, no movement check
        positions = get_positions_from_data(block_data, key, SCALE)
        if not positions:
            continue

        for t, x, y in positions:
            for screen in screens:
                p0, p1 = get_screen_info(screen, goal_lines)
                if p0 is None:
                    continue
                eff_dist, proj_t = get_effective_distance((x, y), p0, p1)
                threshold = get_goal_threshold(screen)
                if not in_goal_area((x, y), p0, p1, threshold, screen=screen):
                    continue
                if eff_dist <= threshold:
                    pos_abs_time = block_start + timedelta(seconds=t)
                    offset = (pos_abs_time - action_end_time).total_seconds()
                    if eff_dist < best_dist:
                        best_dist = eff_dist
                        best_screen = screen
                        best_time_offset = offset
                        best_proj_t = proj_t

    if best_screen is not None:
        return True, best_screen, best_time_offset, best_dist, best_proj_t
    else:
        return False, None, None, float('inf'), None

# ============================================================================
# Late search for PASS / TARGET / PRESS – respects time limit and movement
# ============================================================================
def _parse_block_start(block) -> Optional[datetime]:
    start_str = (block or {}).get("start_time")
    if not start_str:
        return None
    try:
        return datetime.strptime(str(start_str), "%H:%M:%S.%f")
    except Exception:
        try:
            return datetime.strptime(str(start_str)[:15], "%H:%M:%S.%f")
        except Exception:
            return None


def is_scored_action_block(block) -> bool:
    action = str((block or {}).get("action") or "").upper()
    ident = str((block or {}).get("id") or "")
    return action in ("PASS", "TARGET", "PRESS", "GOAL") and ident.startswith("S")


def wall_gap_until_next_action(action_index: int, all_data: List[dict], action_end_time: Optional[datetime]) -> Optional[float]:
    """Wall-clock seconds until the next scored action starts (ignores BETWEEN length)."""
    if action_end_time is None or not all_data:
        return None
    for idx in range(int(action_index) + 1, len(all_data)):
        block = all_data[idx]
        if not is_scored_action_block(block):
            continue
        nxt = _parse_block_start(block)
        if nxt is None:
            continue
        return max(0.0, (nxt - action_end_time).total_seconds())
    return None


def between_duration_until_next(action_index: int, all_data: List[dict]) -> Optional[float]:
    """Max relative t in BETWEEN_SESSIONS blocks before the next scored action."""
    if not all_data:
        return None
    best = None
    for idx in range(int(action_index) + 1, len(all_data)):
        block = all_data[idx]
        if is_scored_action_block(block):
            break
        action = str((block or {}).get("action") or "").upper()
        if action != "BETWEEN_SESSIONS":
            continue
        data = block.get("data") or []
        if not data:
            continue
        tmax = max(float(e.get("t") or 0.0) for e in data)
        best = tmax if best is None else max(best, tmax)
    return best


def gap_until_next_action(action_index: int, all_data: List[dict], action_end_time: Optional[datetime]) -> Optional[float]:
    """Seconds available for late search until the next scored action.

    Fast SF-30N often stamps action end_time equal to the next QR start (wall gap 0).
    In that case use the BETWEEN block duration (real inter-shot frames).
    """
    if not all_data:
        return None
    wall_gap = wall_gap_until_next_action(action_index, all_data, action_end_time)
    between_gap = between_duration_until_next(action_index, all_data)
    if between_gap is not None and (wall_gap is None or wall_gap < float(LATE_SEARCH_MIN)):
        return float(between_gap)
    if wall_gap is not None:
        return float(wall_gap)
    return float(between_gap) if between_gap is not None else None


def is_short_tempo_action(
    action_index: int,
    all_data: List[dict],
    action_end_time: Optional[datetime],
    wall_session: Optional[float] = None,
) -> bool:
    """True for T1.2-style spacing (short BETWEEN / zero wall gap to next QR)."""
    wall_gap = wall_gap_until_next_action(action_index, all_data, action_end_time)
    between_gap = between_duration_until_next(action_index, all_data)
    if wall_gap is not None:
        if wall_gap < float(LATE_SEARCH_MIN):
            return bool(between_gap is not None and 0 < float(between_gap) < 1.25)
        return bool(0 < float(wall_gap) < 1.25)
    if wall_session is not None:
        return bool(0 < float(wall_session) < float(SHORT_SESSION_SEC))
    return False


def dynamic_late_window(
    action_index: int,
    all_data: List[dict],
    action_end_time: Optional[datetime],
    session_duration: Optional[float] = None,
) -> float:
    """Late/return search window scaled to the real BETWEEN gap.

    Slow/long-gap videos keep up to 2.5s. Fast T1.2 (~0.5–0.9s gap) shrinks so
    the next shot's ball is not counted as this shot's Late/Correct return.
    """
    gap = gap_until_next_action(action_index, all_data, action_end_time)
    if gap is None:
        return float(LATE_SEARCH_DURATION)
    return float(
        min(
            float(LATE_SEARCH_DURATION),
            max(float(LATE_SEARCH_MIN), float(gap) - float(LATE_SEARCH_GAP_MARGIN)),
        )
    )


def arrival_in_late_window(arrive_t, session_duration) -> bool:
    """True when the ball or person reaches the goal in the last 10% of the session.

    A 3.00s session turns Late at 2.70s. Any arrival at that moment or later is Late.
    """
    try:
        moment = float(arrive_t)
        duration = float(session_duration)
    except (TypeError, ValueError):
        return False
    if duration <= 0 or moment != moment:
        return False
    cutoff = duration * (1.0 - float(LATE_SESSION_FRACTION))
    return moment + 1e-6 >= cutoff


def dynamic_analysis_delay(recent_gap_sec: Optional[float] = None, session_duration: Optional[float] = None) -> float:
    """Live label delay: wait for BETWEEN frames, but not longer than the tempo allows."""
    if recent_gap_sec is None and session_duration is None:
        return float(LATE_ANALYSIS_DELAY)
    gap = float(recent_gap_sec) if recent_gap_sec is not None else float(LATE_SEARCH_DURATION)
    return float(
        min(
            float(LATE_SEARCH_DURATION),
            max(float(LATE_SEARCH_MIN), gap - float(LATE_SEARCH_GAP_MARGIN)),
        )
    )


def _between_approach_stats(block, screens) -> Tuple[bool, float]:
    """Whether BETWEEN ball closes on a target, and how close it got."""
    positions = get_positions_from_data((block or {}).get("data") or [], "b", SCALE)
    filtered = filter_static_ball_positions(positions) or positions
    if len(filtered) < 2:
        return False, float("inf")
    best_improve = -1e9
    best_min = float("inf")
    for screen in screens or []:
        p0, p1 = get_screen_info(screen, GOAL_LINES)
        if p0 is None:
            continue
        dists = [compute_projection((x, y), p0, p1)[0] for _, x, y in filtered]
        best_improve = max(best_improve, float(dists[0]) - float(dists[-1]))
        best_min = min(best_min, min(dists))
    return best_improve > 15.0, float(best_min)


def _late_hit_on_send_side(filtered, screen, screens, action_type, thresh):
    """Late contact must still be on the send/player side (or bounce back)."""
    p0, p1 = get_screen_info(screen, GOAL_LINES)
    if p0 is None:
        return False, None, None, None
    origin = finishing_return_origin(action_type, screens, filtered)
    post_r = post_radius_for(action_type)
    first_side = None
    best_return = None
    for t, x, y in filtered:
        if not in_goal_area((x, y), p0, p1, thresh, post_radius=post_r, screen=screen):
            continue
        eff, proj = get_effective_distance((x, y), p0, p1)
        if on_origin_side((x, y), p0, p1, origin):
            if first_side is None or eff < first_side[0]:
                first_side = (eff, t, proj)
        else:
            came = returned_toward_origin(
                filtered, screen, screens, GOAL_LINES, t, thresh,
                origin=origin, post_radius=post_r,
            )
            if came and (best_return is None or eff < best_return[0]):
                best_return = (eff, t, proj)
    pick = first_side or best_return
    if pick is None:
        return False, None, None, None
    return True, pick[1], pick[0], pick[2]


def search_late_across_blocks(current_index: int, all_data: List[dict],
                               screens: List[str], goal_lines: Dict,
                               key: str, action_end_time: datetime,
                               action_type: str,
                               late_window: Optional[float] = None,
                               session_duration: Optional[float] = None) -> Tuple[bool, Optional[str], Optional[float], float, Optional[float]]:
    """
    Returns: (found, screen, time_offset, distance, proj_t)
    Used for non-GOAL actions.

    Never steals a deep finish from the next scored action. On short tempo, a
    gated peek into the first LATE_NEXT_PEEK seconds of the next shot covers
    finishes that land as the next QR appears (common on T1.2).
    """
    if current_index + 1 >= len(all_data):
        return False, None, None, float('inf'), None

    window = float(LATE_SEARCH_DURATION if late_window is None else late_window)
    short = session_duration is not None and 0 < float(session_duration) < float(SHORT_SESSION_SEC)
    thresh = float(FINISH_DIST)
    best_screen = None
    best_dist = float('inf')
    best_time = None
    best_proj_t = None
    between_block = None
    bet_approach = False
    bet_min = float('inf')

    for idx in range(current_index + 1, len(all_data)):
        block = all_data[idx]
        scored = is_scored_action_block(block)
        action = str((block or {}).get("action") or "").upper()
        block_start = _parse_block_start(block)
        if block_start is None:
            continue
        offset = (block_start - action_end_time).total_seconds()

        if action == "BETWEEN_SESSIONS":
            between_block = block
            bet_approach, bet_min = _between_approach_stats(block, screens)

        if scored:
            allow_peek = short and (
                between_block is None
                or (bet_approach and bet_min <= float(PEEK_BETWEEN_MAX_DIST))
            )
            if not allow_peek:
                break
            block_data = [
                e for e in (block.get("data") or [])
                if float(e.get("t") or 0.0) <= float(LATE_NEXT_PEEK)
            ]
            if not block_data:
                break
        else:
            if offset > window:
                break
            block_data = block.get("data") or []

        if not block_data:
            if scored:
                break
            continue

        positions = get_positions_from_data(block_data, key, SCALE)
        if not positions:
            if scored:
                break
            continue

        filtered = filter_static_ball_positions(positions)
        if not filtered:
            if scored:
                break
            continue
        if not is_ball_moving(filtered):
            if scored:
                break
            continue

        for screen in screens:
            if short:
                ok, arrive_t, eff, proj = _late_hit_on_send_side(
                    filtered, screen, screens, action_type, thresh
                )
                if not ok:
                    continue
            else:
                best_screen_block, best_dist_block, best_time_block, best_proj_block = find_min_distance_to_screens(
                    filtered, [screen], goal_lines, require_movement=False
                )
                if best_screen_block is None:
                    continue
                p0, p1 = get_screen_info(screen, goal_lines)
                hit = False
                if p0 is not None:
                    for t, x, y in filtered:
                        if in_goal_area(
                            (x, y), p0, p1, thresh, post_radius=post_radius_for(action_type), screen=screen
                        ):
                            hit = True
                            break
                if not hit or best_dist_block > thresh:
                    continue
                arrive_t = best_time_block
                eff = best_dist_block
                proj = best_proj_block

            if scored or offset < float(LATE_SEARCH_MIN):
                absolute_time = float(arrive_t or 0.0)
            else:
                absolute_time = float(offset) + float(arrive_t or 0.0)

            if absolute_time <= window and eff < best_dist:
                best_dist = float(eff)
                best_screen = screen
                best_time = absolute_time
                best_proj_t = proj

        if scored:
            break

    if best_screen is not None:
        return True, best_screen, best_time, best_dist, best_proj_t
    return False, None, None, float('inf'), None


def analyze_movement(unique_positions):
    if len(unique_positions) < 2:
        return 0, 'NONE'
    start_x = unique_positions[0][1]
    max_x = max(p[1] for p in unique_positions)
    min_x = min(p[1] for p in unique_positions)
    if max_x - start_x > 100:
        return max_x - start_x, 'RIGHT'
    elif start_x - min_x > 100:
        return start_x - min_x, 'LEFT'
    else:
        return 0, 'NONE'

def get_positions_from_blocks_after(current_index, all_data, key, action_end_time, session_start_time, time_window=1.0):
    extra_positions = []
    for idx in range(current_index + 1, len(all_data)):
        block = all_data[idx]
        if is_scored_action_block(block):
            break
        block_start_str = block.get('start_time')
        if not block_start_str:
            continue
        try:
            block_start = datetime.strptime(block_start_str, "%H:%M:%S.%f")
        except:
            continue

        offset = (block_start - action_end_time).total_seconds()
        if offset > time_window:
            break

        block_data = block.get('data', [])
        if not block_data:
            continue

        positions = get_positions_from_data(block_data, key, SCALE)
        if not positions:
            continue

        time_offset = (block_start - session_start_time).total_seconds()
        for t, x, y in positions:
            if offset + t > time_window:
                continue
            extra_positions.append((t + time_offset, x, y))

    return extra_positions

# ================================================================
# SIMPLIFIED check_ball_return – only presence check (from code A)
# ================================================================
def check_ball_return(positions, screen, goal_lines, min_time, threshold, session_duration,
                      search_frames=SEARCH_FRAMES, entry_threshold=None):
    """True if the tracked point leaves the goal area after arriving (come-back)."""
    depth = entry_threshold if entry_threshold is not None else threshold
    return departed_goal_area(positions, screen, goal_lines, min_time, depth)


def arrival_depth_for(screen, action_type, session_duration=None):
    threshold = get_threshold_for_screen(screen, action_type)
    if action_type == "GOAL":
        return float(threshold)
    finish = float(FINISH_DIST)
    if session_duration is not None and session_duration > 0 and session_duration < SHORT_SESSION_SEC:
        # T1.2: the wide 100px band creates false Correct from near-screen noise.
        finish = float(SHORT_FINISH_DIST)
    return float(max(finish, threshold))


def requires_strict_cylinder_hit(screen) -> bool:
    """True for end screens 1/6 — do not expand with APPROACH_FINISH_EXTRA_PX."""
    raw = str(screen or "").strip().upper()
    body, _ = _split_side_suffix(raw)
    if body in ("A1", "A6", "B1", "B6"):
        return True
    match = re.fullmatch(r"[AB]([1-6])", body)
    if match and match.group(1) in STRICT_CYLINDER_FIELD_NUMS:
        return True
    cabinet = screen_base_id(screen)
    return cabinet in STRICT_CYLINDER_CABINETS


def approach_finish_depth(screen, action_type, session_duration=None) -> float:
    """Depth used for live cylinder Correct (finish_balls / Manual / S3).

    All screens use the same accept distance as end screens 1 and 6 (strict
    cylinder hit). Nearby balls outside the drawn cylinder must not score.
    """
    return float(arrival_depth_for(screen, action_type, session_duration))


def _segment_length(p0, p1):
    return math.hypot(float(p1[0]) - float(p0[0]), float(p1[1]) - float(p0[1]))


def _cabinet_for_line(p0, p1):
    """Goal-line key whose saved endpoints match this segment."""
    if p0 is None or p1 is None:
        return None
    for key, line in GOAL_LINES.items():
        a, b = line["p0"], line["p1"]
        same = (
            abs(float(a[0]) - float(p0[0])) <= 2.0
            and abs(float(a[1]) - float(p0[1])) <= 2.0
            and abs(float(b[0]) - float(p1[0])) <= 2.0
            and abs(float(b[1]) - float(p1[1])) <= 2.0
        )
        flipped = (
            abs(float(a[0]) - float(p1[0])) <= 2.0
            and abs(float(a[1]) - float(p1[1])) <= 2.0
            and abs(float(b[0]) - float(p0[0])) <= 2.0
            and abs(float(b[1]) - float(p0[1])) <= 2.0
        )
        if same or flipped:
            return str(key)
    return None


# Screen 3 is the visual reference on each field. A farther line is shorter
# in the camera picture, so its circle is scaled down by that same ratio.
_FIELD_A_CABINETS = frozenset({"1", "2", "3", "4", "12", "13", "14"})
_FIELD_B_CABINETS = frozenset({"5", "6", "7", "8", "9", "10", "11"})
_SCREEN3_CABINET = {"A": "14", "B": "7"}
# Field B cabinets → matching Field A cabinets (B1↔A1 … B6↔A6).
# Cylinder size on B must match A; B line lengths alone made B5/B6 larger.
_B_TO_A_CABINET = {
    "5": "12",   # B1 → A1
    "6": "13",   # B2 → A2
    "7": "14",   # B3 → A3
    "9": "2",    # B4 → A4
    "10": "3",   # B5 → A5
    "11": "4",   # B6 → A6
    "8": "1",    # B goal mouth → A goal mouth when present
}
# Keep Field B accept depths identical to the matching Field A screen.
for _b_cab, _a_cab in list(_B_TO_A_CABINET.items()):
    if _a_cab in SCREEN_CORRECT_THRESHOLDS:
        SCREEN_CORRECT_THRESHOLDS[_b_cab] = int(SCREEN_CORRECT_THRESHOLDS[_a_cab])
    for _side in ("L", "R"):
        a_side = f"{_a_cab}{_side}"
        b_side = f"{_b_cab}{_side}"
        if a_side in SCREEN_CORRECT_THRESHOLDS:
            SCREEN_CORRECT_THRESHOLDS[b_side] = int(SCREEN_CORRECT_THRESHOLDS[a_side])
# Screens 2–5: extra size, then −10%, then another −10% (Field A cabinets;
# Field B sizes through _sizing_endpoints → A pair).
_SCREEN_2_AND_5_CABINETS = frozenset({"13", "3"})
_SCREEN_2_TO_5_CABINETS = frozenset({"13", "14", "2", "3"})
_SCREEN_2_CABINETS = frozenset({"13"})  # Field A2 (B2 mirrors this)
_FINISH_CIRCLE_EXTRA = 1.15
_FINISH_CIRCLE_MORE = 1.10
_FINISH_CIRCLE_SHRINK = 0.90 * 0.90
_FINISH_CYLINDER_SCREEN2 = 1.10


def _sizing_endpoints(p0, p1, screen=None):
    """Endpoints used for cylinder size. Field B mirrors its Field A pair.

    Prefer the screen id (B2→A2/13) so calibrated B lines still size like A.
    Fall back to matching the drawn segment against GOAL_LINES.
    """
    pair = None
    side = ""
    if screen is not None:
        paired = _field_a_pair_cabinet(screen)
        if paired:
            base = paired.rstrip("LR")
            side = paired[len(base):] if paired != base else ""
            pair = base
    if not pair and p0 is not None and p1 is not None:
        cabinet = _cabinet_for_line(p0, p1)
        if cabinet:
            base = str(cabinet).rstrip("LR")
            side = str(cabinet)[len(base):] if str(cabinet) != base else ""
            pair = _B_TO_A_CABINET.get(base) or (
                base if base in _FIELD_A_CABINETS else None
            )
    if not pair:
        return p0, p1
    for key in (f"{pair}{side}", pair):
        line = GOAL_LINES.get(key)
        if not isinstance(line, dict):
            continue
        a0, a1 = line.get("p0"), line.get("p1")
        if a0 is not None and a1 is not None:
            return a0, a1
    return p0, p1


def _finish_circle_boost(p0, p1) -> float:
    cabinet = _cabinet_for_line(p0, p1)
    if not cabinet:
        return 1.0
    base = str(cabinet).rstrip("LR")
    scale = 1.0
    if base in _SCREEN_2_AND_5_CABINETS:
        scale *= _FINISH_CIRCLE_EXTRA
    if base in _SCREEN_2_TO_5_CABINETS:
        scale *= _FINISH_CIRCLE_EXTRA
        scale *= _FINISH_CIRCLE_MORE
        scale *= _FINISH_CIRCLE_SHRINK
    if base in _SCREEN_2_CABINETS:
        scale *= _FINISH_CYLINDER_SCREEN2
    return scale


def finish_zone_scale(p0, p1):
    """Match this screen's circle to screen 3. Farther screens get a smaller circle."""
    cabinet = _cabinet_for_line(p0, p1)
    if not cabinet:
        return 1.0
    base = cabinet.rstrip("LR")
    if base in _FIELD_A_CABINETS:
        field = "A"
    elif base in _FIELD_B_CABINETS:
        field = "B"
    else:
        return 1.0
    ref = GOAL_LINES[_SCREEN3_CABINET[field]]
    ref_len = _segment_length(ref["p0"], ref["p1"])
    if ref_len < 1.0:
        return 1.0
    this_len = _segment_length(p0, p1)
    if this_len > ref_len * 1.6:
        y_ref = (float(ref["p0"][1]) + float(ref["p1"][1])) / 2.0
        y_this = (float(p0[1]) + float(p1[1])) / 2.0
        if y_ref < 1.0:
            return 1.0
        return min(1.0, max(0.35, y_this / y_ref))
    return min(1.0, max(0.35, this_len / ref_len))


def goal_circle_radius(depth, p0=None, p1=None, screen=None):
    """Radius of the goal circle drawn on the goal-line midpoint.

    Field B uses the matching Field A screen's scale so cylinder size matches A.
    """
    radius = max(4.0, float(depth) * GOAL_CIRCLE_SCALE)
    if p0 is not None and p1 is not None or screen is not None:
        sp0, sp1 = _sizing_endpoints(p0, p1, screen=screen)
        if sp0 is not None and sp1 is not None:
            radius *= finish_zone_scale(sp0, sp1)
            radius *= _finish_circle_boost(sp0, sp1)
    return max(4.0, radius)


def goal_circle_center(p0, p1):
    return (
        (float(p0[0]) + float(p1[0])) / 2.0,
        (float(p0[1]) + float(p1[1])) / 2.0,
    )


def _sculpted_mesh_for_screen(screen=None):
    """Return saved sculpted cylinder mesh for this screen, if any."""
    if not screen:
        return None
    try:
        import simust_cylinder_mesh as cylmesh

        return cylmesh.get_screen_mesh(screen)
    except Exception:
        return None


def _sculpt_matches_live_line(sculpt, cx, cy, radius, height) -> bool:
    """True when a saved sculpt still sits on the current goal-line cylinder.

    Metadata alone is not enough — dragged control points can keep the stored
    cx/cy while the silhouette no longer covers the live mouth (B6 Entry miss).
    """
    if not isinstance(sculpt, dict):
        return False
    try:
        scx = float(sculpt.get("cx") or 0.0)
        scy = float(sculpt.get("cy") or 0.0)
        srad = float(sculpt.get("radius") or 0.0)
        sh = float(sculpt.get("height") or 0.0)
    except (TypeError, ValueError):
        return False
    pts = sculpt.get("points")
    if not isinstance(pts, list) or not pts:
        return False
    rad = max(4.0, float(radius) or 0.0)
    # Stale sculpts (recalibrated line, wrong screen) must not override live play.
    if abs(scx - float(cx)) > 10.0 or abs(scy - float(cy)) > 10.0:
        return False
    if abs(srad - rad) > max(5.0, 0.25 * rad):
        return False
    if sh > 0.0 and abs(sh - float(height)) > 10.0:
        return False
    try:
        import simust_cylinder_mesh as cylmesh
        import numpy as np

        arr = np.asarray(pts, dtype=np.float64)
        n_theta = int(sculpt.get("n_theta") or cylmesh.N_THETA)
        n_height = int(sculpt.get("n_height") or cylmesh.N_HEIGHT)
        # Live mouth center (and a point just above it) must stay inside.
        if not cylmesh.point_inside_mesh(
            (float(cx), float(cy)), arr, n_theta=n_theta, n_height=n_height
        ):
            return False
        if not cylmesh.point_inside_mesh(
            (float(cx), float(cy) - min(8.0, float(height) * 0.25)),
            arr,
            n_theta=n_theta,
            n_height=n_height,
        ):
            return False
    except Exception:
        return False
    return True


def _finish_mesh_points_sim(
    screen=None,
    *,
    cx: float = 0.0,
    cy: float = 0.0,
    radius: float = 0.0,
    height: float = FINISH_CYLINDER_HEIGHT_PX,
):
    """Triangle-mesh control points in SIM 1280×360 (sculpted or default).

    Live finish-balls uses the sculpt only when it still matches the current
    goal line. Otherwise rebuild from the live line so display and hit agree.
    """
    try:
        import simust_cylinder_mesh as cylmesh
        import numpy as np

        n_theta = cylmesh.N_THETA
        n_height = cylmesh.N_HEIGHT
        sculpt = _sculpted_mesh_for_screen(screen)
        if _sculpt_matches_live_line(sculpt, cx, cy, radius, height):
            pts = np.asarray(sculpt["points"], dtype=np.float64)
            n_theta = int(sculpt.get("n_theta") or n_theta)
            n_height = int(sculpt.get("n_height") or n_height)
            return pts, n_theta, n_height, True
        pts = cylmesh.make_cylinder_points(
            float(cx),
            float(cy),
            float(radius),
            float(height),
            n_theta,
            n_height,
        )
        return pts, n_theta, n_height, False
    except Exception:
        return None, 0, 0, False


def _draw_goal_area_light(frame, screen, cx, cy, radius, height, scale_x, scale_y):
    """Draw the goal zone without a triangle mesh.

    Painted screens blit the cached mask. Others draw the plain cylinder outline.
    """
    try:
        import simust_goal_paint as goal_paint

        view = goal_paint.paint_view(screen)
    except Exception:
        view = None
    if view and view.get("mask") is not None:
        mask = view["mask"]
        x0, y0, x1, y1 = view["bbox"]
        sub = mask[y0:y1, x0:x1]
        if sub.size == 0:
            return
        dx0 = int(round(x0 * scale_x))
        dy0 = int(round(y0 * scale_y))
        dw = max(1, int(round((x1 - x0) * scale_x)))
        dh = max(1, int(round((y1 - y0) * scale_y)))
        fh, fw = frame.shape[:2]
        dx1 = min(fw, dx0 + dw)
        dy1 = min(fh, dy0 + dh)
        dx0 = max(0, dx0)
        dy0 = max(0, dy0)
        if dx1 <= dx0 or dy1 <= dy0:
            return
        patch = cv2.resize(sub, (dx1 - dx0, dy1 - dy0), interpolation=cv2.INTER_NEAREST)
        roi = frame[dy0:dy1, dx0:dx1]
        tint = roi.copy()
        tint[patch > 0] = (255, 255, 255)
        cv2.addWeighted(tint, 0.45, roi, 0.55, 0, roi)
        return
    cx_i = int(round(float(cx) * scale_x))
    cy_i = int(round(float(cy) * scale_y))
    rx = max(4, int(round(float(radius) * scale_x)))
    ry = max(3, int(round(float(radius) * 0.35 * scale_y)))
    hh = max(8, int(round(float(height) * scale_y)))
    cv2.ellipse(frame, (cx_i, cy_i), (rx, rx), 0, 0, 360, (255, 255, 255), 1, lineType=cv2.LINE_AA)
    cv2.ellipse(frame, (cx_i, cy_i - hh), (rx, ry), 0, 0, 360, (255, 255, 255), 1, lineType=cv2.LINE_AA)
    cv2.line(frame, (cx_i - rx, cy_i), (cx_i - rx, cy_i - hh), (255, 255, 255), 1, lineType=cv2.LINE_AA)
    cv2.line(frame, (cx_i + rx, cy_i), (cx_i + rx, cy_i - hh), (255, 255, 255), 1, lineType=cv2.LINE_AA)


def draw_finish_cylinder(
    img,
    cx,
    cy,
    radius,
    height=FINISH_CYLINDER_HEIGHT_PX,
    color=FINISH_CYLINDER_COLOR,
    screen=None,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
):
    """Draw only white mesh points + wire links (no green fill).

    ``cx`` / ``cy`` / ``radius`` / ``height`` are SIM 1280×360 coordinates.
    ``scale_x`` / ``scale_y`` map that mesh onto the live frame.
    """
    try:
        import simust_cylinder_mesh as cylmesh
        import numpy as np

        pts, n_theta, n_height, _sculpted = _finish_mesh_points_sim(
            screen, cx=cx, cy=cy, radius=radius, height=height
        )
        if pts is None or len(pts) == 0:
            return
        pts = np.asarray(pts, dtype=np.float64).copy()
        pts[:, 0] *= float(scale_x)
        pts[:, 1] *= float(scale_y)
        wire = (255, 255, 255)
        point = (255, 255, 255)
        for a, b in cylmesh.wire_segments(pts, n_theta=n_theta, n_height=n_height):
            p0 = (int(round(a[0])), int(round(a[1])))
            p1 = (int(round(b[0])), int(round(b[1])))
            cv2.line(img, p0, p1, wire, 1, lineType=cv2.LINE_AA)
        for p in pts:
            cv2.circle(
                img,
                (int(round(p[0])), int(round(p[1]))),
                2,
                point,
                -1,
                lineType=cv2.LINE_AA,
            )
    except Exception:
        pass


def finish_cylinder_height_sim(p0=None, p1=None, screen=None):
    """Cylinder height in SIM pixels (matches the 31px overlay on a 360p frame).

    Field B mirrors the matching Field A screen (same as goal_circle_radius).
    """
    height = float(FINISH_CYLINDER_HEIGHT_PX)
    sp0, sp1 = _sizing_endpoints(p0, p1, screen=screen)
    if sp0 is None or sp1 is None:
        return height
    cabinet = _cabinet_for_line(sp0, sp1)
    if not cabinet and screen is not None:
        cabinet = _field_a_pair_cabinet(screen)
    if cabinet and str(cabinet).rstrip("LR") in _SCREEN_2_CABINETS:
        height *= _FINISH_CYLINDER_SCREEN2
    return height


def _goal_hit_xy(point):
    """Normalize a ball center / detection dict to (x, y) in the caller's space."""
    if point is None:
        return None
    if isinstance(point, dict):
        center = point.get("center")
        if center is None:
            return None
        point = center
    try:
        if len(point) < 2:
            return None
        return float(point[0]), float(point[1])
    except (TypeError, ValueError):
        return None


def _disk_hits_mesh(xy, pts, n_theta, n_height, touch_radius=0.0) -> bool:
    """True when the ball center or its body meets the drawn triangle mesh."""
    import simust_cylinder_mesh as cylmesh

    return bool(
        cylmesh.ball_hits_mesh(
            xy,
            pts,
            radius=touch_radius,
            n_theta=n_theta,
            n_height=n_height,
        )
    )


def _classic_cylinder_contains(xy, p0, p1, depth, screen=None) -> bool:
    """Cheap 2D body used only when this screen has no pencil paint."""
    import simust_cylinder_mesh as cylmesh

    cx, cy = goal_circle_center(p0, p1)
    radius = goal_circle_radius(depth, p0, p1, screen=screen)
    height = finish_cylinder_height_sim(p0, p1, screen=screen)
    return bool(
        cylmesh.point_on_classic_cylinder_xy(
            xy[0], xy[1], cx, cy, radius, height
        )
    )


def in_finish_cylinder(
    point, p0, p1, depth, screen=None, touch_radius=0.0, radius_x=None, radius_y=None
):
    """True when the ball meets the goal area.

    A painted screen uses the saved pencil area. The ball's bounding box
    counts, so an edge can touch the paint while the center is still outside.
    Screens with no paint use the plain cylinder outline.

    Elders Top/Bottom ids (A1T / A1B …) use the same pencil paint masks as
    center mouths (``simust_goal_paint``), not rectangle zones.
    """
    xy = _goal_hit_xy(point)
    if xy is None:
        return False
    try:
        rx = float(touch_radius if radius_x is None else radius_x)
        ry = float(touch_radius if radius_y is None else radius_y)
    except (TypeError, ValueError):
        rx = ry = 0.0
    sid = str(screen or "").strip().upper()
    # Top/Bottom goals: paint only (no cylinder fallback).
    if (
        len(sid) >= 3
        and sid[0] in ("A", "B")
        and sid[-1] in ("T", "B")
        and sid[1:-1].isdigit()
    ):
        try:
            import simust_goal_paint as goal_paint

            painted = goal_paint.contains(
                sid, xy[0], xy[1], radius_x=rx, radius_y=ry
            )
            if painted is not None:
                return bool(painted)
        except Exception:
            pass
        return False
    # A7 / B7: paint-first mouths (same scoring path as other goal areas).
    if sid in ("A7", "B7"):
        try:
            import simust_goal_paint as goal_paint

            painted = goal_paint.contains(
                sid, xy[0], xy[1], radius_x=rx, radius_y=ry
            )
            if painted is not None:
                return bool(painted)
        except Exception:
            pass
        if p0 is None or p1 is None:
            return False
    if p0 is None or p1 is None:
        return False
    try:
        import simust_goal_paint as goal_paint

        painted = goal_paint.contains(
            screen, xy[0], xy[1], radius_x=rx, radius_y=ry
        )
        if painted is not None:
            return bool(painted)
    except Exception:
        pass
    try:
        return _classic_cylinder_contains(xy, p0, p1, depth, screen=screen)
    except Exception:
        return False


def in_goal_area(
    point,
    p0,
    p1,
    depth,
    post_radius=GOAL_POST_RADIUS,
    screen=None,
    touch_radius=0.0,
    radius_x=None,
    radius_y=None,
):
    """True when the ball meets the goal area (paint, or the plain cylinder).

    A ball in that zone is a correct finish (no return required).
    ``radius_x`` / ``radius_y`` are half the ball bounding box.
    """
    return in_finish_cylinder(
        point,
        p0,
        p1,
        depth,
        screen=screen,
        touch_radius=touch_radius,
        radius_x=radius_x,
        radius_y=radius_y,
    )


def finish_cylinder_preview(screen, p0=None, p1=None, action="PASS") -> dict:
    """Live cylinder size for Goal Area Calibration (same math as finish_balls)."""
    sid = str(screen or "").strip().upper()
    action_u = str(action or "PASS").strip().upper() or "PASS"
    if p0 is None or p1 is None:
        geom = geometry_screen_id(sid)
        base = str(geom).rstrip("LR")
        line = GOAL_LINES.get(geom) or GOAL_LINES.get(base) or {}
        p0 = line.get("p0")
        p1 = line.get("p1")
    if p0 is None or p1 is None:
        return {
            "screen": sid,
            "depth": float(FINISH_DIST),
            "radius": 0.0,
            "height": float(FINISH_CYLINDER_HEIGHT_PX),
            "cx": 0.0,
            "cy": 0.0,
        }
    depth = float(approach_finish_depth(sid, action_u))
    radius = float(goal_circle_radius(depth, p0, p1, screen=sid))
    height = float(finish_cylinder_height_sim(p0, p1, screen=sid))
    cx, cy = goal_circle_center(p0, p1)
    out = {
        "screen": sid,
        "depth": depth,
        "radius": radius,
        "height": height,
        "cx": float(cx),
        "cy": float(cy),
        "p0": [float(p0[0]), float(p0[1])],
        "p1": [float(p1[0]), float(p1[1])],
        "sculpted": False,
        "silhouette": [],
        "wire": [],
        "faces": [],
        "n_points": 0,
    }
    try:
        import simust_cylinder_mesh as cylmesh

        n_theta = cylmesh.N_THETA
        n_height = cylmesh.N_HEIGHT
        sculpt = _sculpted_mesh_for_screen(sid)
        # Calibration always shows the saved sculpt when present so operators can
        # edit it. Live finish-balls draw/hit use _finish_mesh_points_sim, which
        # rejects drifted sculpts that no longer cover the mouth.
        if sculpt and isinstance(sculpt.get("points"), list):
            pts = sculpt["points"]
            n_theta = int(sculpt.get("n_theta") or n_theta)
            n_height = int(sculpt.get("n_height") or n_height)
            out["sculpted"] = True
        else:
            # Same classic cylinder shape, already triangulated for 3D edit.
            pts = cylmesh.make_cylinder_points(
                float(cx), float(cy), float(radius), float(height), n_theta, n_height
            ).tolist()
        out["n_points"] = int(len(pts))
        out["n_theta"] = int(n_theta)
        out["n_height"] = int(n_height)
        out["faces"] = cylmesh.faces_as_triangles(n_theta, n_height)
        out["silhouette"] = cylmesh.silhouette_polyline(
            pts, n_theta=n_theta, n_height=n_height
        )
        # Sparse wire for browser overlay (outer rings + a few meridians).
        wire = []
        for z in (0, max(0, n_height // 2), n_height - 1):
            for t in range(n_theta):
                a = pts[z * n_theta + t]
                b = pts[z * n_theta + ((t + 1) % n_theta)]
                wire.append([[float(a[0]), float(a[1])], [float(b[0]), float(b[1])]])
        for t in range(0, n_theta, max(1, n_theta // 8)):
            for z in range(n_height - 1):
                a = pts[z * n_theta + t]
                b = pts[(z + 1) * n_theta + t]
                wire.append([[float(a[0]), float(a[1])], [float(b[0]), float(b[1])]])
        out["wire"] = wire
    except Exception:
        pass
    return out


def finish_cylinder_previews(screens=None, action="PASS") -> dict:
    """screen id → live cylinder preview for every calibrated / software mouth."""
    reload_goal_line_calibration()
    ids = []
    if isinstance(screens, dict) and screens:
        ids = [str(k).strip().upper() for k in screens.keys() if str(k).strip()]
    else:
        try:
            from simust_goal_calibrate import ALL_SCREENS

            ids = list(ALL_SCREENS)
        except Exception:
            ids = []
    out = {}
    for sid in ids:
        p0 = p1 = None
        if isinstance(screens, dict):
            entry = screens.get(sid) or {}
            p0 = entry.get("p0")
            p1 = entry.get("p1")
        out[sid] = finish_cylinder_preview(sid, p0=p0, p1=p1, action=action)
    return out


def first_arrival_time(positions, screen, goal_lines, depth, post_radius=GOAL_POST_RADIUS):
    p0, p1 = get_screen_info(screen, goal_lines)
    if p0 is None:
        return None
    for t, x, y in positions:
        if in_goal_area((x, y), p0, p1, depth, post_radius=post_radius, screen=screen):
            return t
    return None


def best_arrival_in_positions(positions, screens, goal_lines, action_type, session_duration=None):
    best = None
    depth_used = None
    post_r = post_radius_for(action_type)
    for screen in screens:
        p0, p1 = get_screen_info(screen, goal_lines)
        if p0 is None:
            continue
        depth = arrival_depth_for(screen, action_type, session_duration=session_duration)
        for t, x, y in positions:
            if not in_goal_area((x, y), p0, p1, depth, post_radius=post_r, screen=screen):
                continue
            eff, proj = get_effective_distance((x, y), p0, p1)
            if best is None or eff < best[0]:
                best = (eff, t, screen, proj)
                depth_used = depth
    return best, depth_used


def departed_goal_area(positions, screen, goal_lines, arrive_time, depth, post_radius=GOAL_POST_RADIUS):
    """True if the object leaves the goal area after the arrival time."""
    p0, p1 = get_screen_info(screen, goal_lines)
    if p0 is None or arrive_time is None:
        return False
    leave_depth = float(depth) * 1.15
    seen_in = False
    for t, x, y in positions:
        if t + 1e-6 < arrive_time:
            continue
        if in_goal_area((x, y), p0, p1, depth, post_radius=post_radius, screen=screen):
            seen_in = True
            continue
        if seen_in and t > arrive_time + 0.08 and not in_goal_area((x, y), p0, p1, leave_depth, post_radius=post_radius, screen=screen):
            return True
    return False


def line_side_sign(point, p0, p1):
    """Signed cross product: which side of directed line p0→p1 the point is on."""
    return (float(p1[0]) - float(p0[0])) * (float(point[1]) - float(p0[1])) - (
        (float(p1[1]) - float(p0[1])) * (float(point[0]) - float(p0[0]))
    )


def on_origin_side(point, p0, p1, origin):
    """True when point is on the same side of the goal line as the send origin."""
    return line_side_sign(point, p0, p1) * line_side_sign(origin, p0, p1) > 1e-6


def returned_toward_origin(positions, screen, screens, goal_lines, arrive_time, depth, origin=None, post_radius=GOAL_POST_RADIUS, max_after_arrive=None,
                           max_step_px=BALL_RETURN_MAX_STEP_PX):
    """Come-back: leave the line band back toward the send/player origin.

    Continuing past the line toward the camera is a finish, not a return.
    Same-frame dual balls and far teleports after arrival are ignored so a ball
    that stays in / disappears into the screen (no bounce) scores Miss — e.g.
    realtime_20260922_094344_684 Field A S8 (PASS screen 3).
    """
    p0, p1 = get_screen_info(screen, goal_lines)
    if p0 is None or arrive_time is None:
        return False
    if origin is None:
        origin = goal_send_origin(screens)
    leave_depth = float(depth) * 1.15
    step = float(max_step_px)

    # One continuous identity after arrival: per timestamp keep the candidate
    # closest to the last accepted point (rejects far junk on the other camera).
    samples = [
        (float(t), float(x), float(y))
        for t, x, y in (positions or [])
        if float(t) + 1e-6 >= float(arrive_time)
    ]
    path = []
    last_pt = None
    i = 0
    while i < len(samples):
        t0 = samples[i][0]
        group = []
        while i < len(samples) and abs(samples[i][0] - t0) < 1e-6:
            group.append(samples[i])
            i += 1
        if last_pt is None:
            # Prefer a point already in the goal band when starting the leave path.
            in_pts = [g for g in group if in_goal_area((g[1], g[2]), p0, p1, depth, post_radius=post_radius, screen=screen)]
            cand = in_pts[0] if in_pts else group[0]
        else:
            within = [
                g for g in group
                if math.hypot(g[1] - last_pt[0], g[2] - last_pt[1]) <= step
            ]
            if not within:
                continue
            cand = min(within, key=lambda g: math.hypot(g[1] - last_pt[0], g[2] - last_pt[1]))
        path.append(cand)
        last_pt = (cand[1], cand[2])

    seen_in = False
    away = 0
    for t, x, y in path:
        pt = (x, y)
        if in_goal_area(pt, p0, p1, depth, post_radius=post_radius, screen=screen):
            seen_in = True
            away = 0
            continue
        if not seen_in or t <= float(arrive_time) + 0.08:
            continue
        if in_goal_area(pt, p0, p1, leave_depth, post_radius=post_radius, screen=screen):
            continue
        if on_origin_side(pt, p0, p1, origin):
            away += 1
            if away >= 2:
                return True
        else:
            away = 0
    return False


def extended_track(positions, action_index, all_data, key, action_end_time, session_start_time, window=2.5, continue_ball=False):
    extra = []
    if action_end_time is not None and session_start_time is not None:
        extra = get_positions_from_blocks_after(
            action_index, all_data, key, action_end_time, session_start_time, time_window=window
        )
    if continue_ball:
        return append_continuing_ball(positions, extra)
    if not extra:
        return list(positions or [])
    merged = list(positions or []) + list(extra)
    merged.sort(key=lambda p: p[0])
    return merged

# ================================================================
# Helper to compute AEP orientation for a single action (from code A)
# ================================================================

def compute_distances_by_video(blocks, results, fallback_m_per_px=PIXEL_TO_METER_SCALE):
    """Hip path length (metres) for each video_index from recognition + results.

    Counts hip samples on action blocks only (PASS/GOAL/…). BETWEEN standing /
    rest frames are excluded — noisy hips while waiting for the next QR were
    inflating each video (e.g. ~5 m of play → ~19 m) and breaking final sums.
    """
    action_vid = {}
    for row in results or []:
        sid = row.get("id")
        if not sid:
            continue
        try:
            action_vid[sid] = int(row.get("video_index") or 1)
        except (TypeError, ValueError):
            action_vid[sid] = 1

    by_v = defaultdict(list)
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
        for entry in block.get("data") or []:
            hp = entry.get("hp")
            if hp is None or not isinstance(hp, list) or len(hp) != 2:
                continue
            by_v[cur_v].append(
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
        if simust_homography is not None:
            out[vid] = float(
                simust_homography.path_distance_meters(sampled, fallback_m_per_px=fallback_m_per_px)
            )
        else:
            total = 0.0
            for i in range(1, len(sampled)):
                _, x1, y1 = sampled[i - 1]
                _, x2, y2 = sampled[i]
                total += math.hypot(float(x2) - float(x1), float(y2) - float(y1))
            out[vid] = total * float(fallback_m_per_px)
    return out


def _preference_arena(raw) -> Optional[int]:
    """Field seat 1–6. Named A3/B5 use the digit. Cabinet ids go through canonical_screen."""
    text = str(raw or "").strip()
    if not text or text.upper() in ("N/A", "-", "NONE"):
        return None
    upper = text.upper()
    if upper.endswith(("L", "R")) and len(upper) >= 2 and upper[-2].isdigit():
        upper = upper[:-1]
    if len(upper) >= 2 and upper[0] in ("A", "B") and upper[1:].isdigit():
        n = int(upper[1:])
        return n if 1 <= n <= 6 else None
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


def get_aep_orientation(screens: List[str], winning_screen: Optional[str]) -> str:
    """
    Returns 'Right' or 'Left'.

    Arenas 1–3 are Left and 4–6 are Right (A1/B1 … A6/B6). Older cabinet
    ids (12, 9, …) still use the legacy Code A sets when they do not map.
    """
    if not screens or len(screens) != 2:
        return 'N/A'
    if winning_screen is None or str(winning_screen).strip().upper() in ("", "N/A", "-", "NONE"):
        return 'N/A'
    arena = _preference_arena(winning_screen)
    if arena in (1, 2, 3):
        return "Left"
    if arena in (4, 5, 6):
        return "Right"
    try:
        # Remove any non-digit characters (e.g., 'L' suffix)
        s1 = int(re.sub(r'[^0-9]', '', screens[0]))
        s2 = int(re.sub(r'[^0-9]', '', screens[1]))
        win = int(re.sub(r'[^0-9]', '', str(winning_screen)))
    except (ValueError, TypeError):
        return 'N/A'

    right_screens = {2, 3, 4, 9, 10, 11}
    left_screens  = {5, 6, 7, 12, 13, 14}
    special_pairs = [{2, 4}, {12, 14}, {9, 11}, {5, 7}]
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

# ================================================================
# Mode 2 finish-balls shared clock
# ================================================================
# Mode 2 sim must always clear the displayed unlock bar (>75% AE).
MODE2_MIN_AE = 76.0


def mode2_pass_finish_ae(aet_percent: float, movement: float = 100.0) -> float:
    """PASS Correct finish-balls AE used to stamp Mode 2 action rows.

    Always returns more than 75% so every Mode 2 test / final clears the bar.
    """
    try:
        aet = max(0.0, min(100.0, float(aet_percent or 0.0)))
    except (TypeError, ValueError):
        aet = 0.0
    try:
        mov = float(movement or 0.0)
    except (TypeError, ValueError):
        mov = 0.0
    if mov > 0:
        displacement = max(0.0, min(100.0, 100.0 - mov))
    else:
        displacement = 100.0
    ae = (
        (0.40 * 70.0)
        + (0.30 * 100.0)
        + (0.20 * aet)
        + (0.10 * (100.0 - displacement))
    )
    return max(float(MODE2_MIN_AE), min(100.0, ae))


def mode2_finish_balls_clock_sec(
    action_data=None,
    qr_block=None,
    elapsed_sec=0.0,
    arrive_sec=None,
    travel_sec=0.40,
) -> float:
    """Ideal shared-clock stamp for Mode 2 Correct finish-balls actions.

    Real play uses cumulative budget_elapsed, so max(clock) ≈ wall time of the
    last ball. Short budgets (High Performance S1.T5 ≈ 11.7s, and every later
    series that decays further) then lock AET near 54% and PASS Correct AE at
    ~79% — below the unlock gate. Mode 2 stamps action_index × travel instead
    so every finish-balls band (Entry / Activated / HP / Elite / WC) clears 80%.
    """
    try:
        travel = float(travel_sec if travel_sec is not None else 0.40)
    except (TypeError, ValueError):
        travel = 0.40
    if travel <= 0:
        travel = 0.40

    action_i = None
    for src in (action_data, qr_block):
        if not isinstance(src, dict):
            continue
        raw = src.get("action_in_set")
        if raw is None:
            continue
        try:
            action_i = int(raw)
            break
        except (TypeError, ValueError):
            continue

    if action_i is None or action_i < 1:
        # Prefer a single fast finish over re-adding cumulative elapsed
        # (that path is what pinned short-budget series under 80%).
        try:
            arrive = float(arrive_sec) if arrive_sec is not None else travel
        except (TypeError, ValueError):
            arrive = travel
        return max(travel, min(arrive, travel + 0.12))

    return float(max(1, action_i)) * travel


def finish_balls_answer_clock_sec(elapsed_sec, arrive_sec) -> float:
    """Answer-clock seconds when the ball reaches the goal.

    elapsed_sec is the shared clock at the moment the answer screens appear.
    Reference-number display is already excluded from that clock. arrive_sec is
    the time from those answer screens until the goal finish.
    """
    try:
        elapsed = float(elapsed_sec or 0.0)
    except (TypeError, ValueError):
        elapsed = 0.0
    try:
        arrive = float(arrive_sec or 0.0)
    except (TypeError, ValueError):
        arrive = 0.0
    return max(0.0, elapsed + max(0.0, arrive))


# ================================================================
# Compute Action Efficiency (AE)
# ================================================================
def compute_action_efficiency(action_type: str, result: str, finishing_time: float,
                              movement_px: int, max_movement_px: int = 100, max_time: float = 3.0) -> float:
    """
    Compute Action Efficiency (AE) score for a single action.
    Returns a value between 0 and 100.
    """
    priority_map = {
        'GOAL': 90,
        'PASS': 70,
        'TARGET': 50,
        'PRESS': 30
    }
    P = priority_map.get(action_type, 50)

    if result == 'Correct':
        A = 100
    elif result == 'Late':
        A = 80
    else:  # Wrong or Miss
        A = 0

    # Sooner in the goal is a higher score. 3 seconds is the usual full scale.
    try:
        max_time = float(max_time)
    except (TypeError, ValueError):
        max_time = 3.0
    if max_time <= 0:
        max_time = 3.0
    if finishing_time and finishing_time > 0:
        T = min(finishing_time / max_time, 1.0) * 100
    else:
        T = 0

    # ---- Body Displacement (D) – now 100 px = optimal ----
    if movement_px > 0:
        D = max(0, min(100, 100 - (movement_px / max_movement_px) * 100))
    else:
        D = 100

    # Penalties (binary)
    W = 1 if result == 'Wrong' else 0
    M = 1 if result == 'Miss' else 0
    L = 1 if result == 'Late' else 0

    ae_raw = (0.40 * P) + (0.30 * A) + (0.20 * (100 - T)) + (0.10 * (100 - D)) - (25 * W) - (35 * M) - (15 * L)
    ae = max(0, min(100, ae_raw))
    return ae

def pass_hip_from_block(action_data, screen, p0, p1, depth):
    """Watch frames after a pass ball enters A1–A6 / B1–B6.

    Lock inbound heading on goal entry. Correct immediately when heading
    changes >15° while still inside the goal area (screen bounce / return).
    Wrong when the ball leaves the goal area without that turn (straight
    through). No HIP / red-zone dependency. Missing detections are not exits.
    None = unfinished.
    """
    if p0 is None or p1 is None or not is_pass_main_goal(screen):
        return None
    watching = False
    failed = False
    prev_xy = None
    inbound_deg = None
    dir_changed = False
    last_seen = None
    for row in (action_data or {}).get("data") or []:
        points = []
        for pos in (row or {}).get("b") or []:
            if not isinstance(pos, (list, tuple)) or len(pos) < 2:
                continue
            try:
                radius = float(pos[2]) if len(pos) >= 3 else 12.0
                points.append((float(pos[0]), float(pos[1]), max(0.0, radius)))
            except (TypeError, ValueError):
                continue
        if not watching:
            hit = None
            for x, y, radius in points:
                if not in_goal_area(
                    (x, y), p0, p1, depth, screen=screen, radius_x=radius, radius_y=radius
                ):
                    continue
                hit = (x, y, radius)
                break
            if hit is None:
                if points:
                    cx, cy = goal_circle_center(p0, p1)
                    x, y, _r = min(
                        points,
                        key=lambda item: math.hypot(item[0] - cx, item[1] - cy),
                    )
                    last_seen = (x, y)
                continue
            x, y, _radius = hit
            watching = True
            prev_xy = (x, y)
            inbound_deg = None
            dir_changed = False
            # Lock inbound from the approach frame → first goal touch.
            if last_seen is not None:
                inbound_deg = _pass_heading_from_step(
                    last_seen[0], last_seen[1], x, y
                )
            last_seen = (x, y)
            continue
        if not points:
            continue
        cx, cy = goal_circle_center(p0, p1)
        x, y, radius = min(
            points,
            key=lambda item: math.hypot(item[0] - cx, item[1] - cy),
        )
        in_goal = in_goal_area(
            (x, y), p0, p1, depth, screen=screen, radius_x=radius, radius_y=radius
        )
        if prev_xy is not None:
            step_deg = _pass_heading_from_step(prev_xy[0], prev_xy[1], x, y)
            if step_deg is not None and inbound_deg is None:
                inbound_deg = step_deg
            elif _pass_reverse_latched(
                inbound_deg, prev_xy, (x, y), in_goal, False
            ):
                dir_changed = True
        prev_xy = (x, y)
        last_seen = (x, y)
        if dir_changed and in_goal:
            return "Correct"
        # Left goal paint without a direction change → Wrong / retry.
        if not in_goal:
            failed = True
            watching = False
            prev_xy = None
            inbound_deg = None
            dir_changed = False
            continue
    return "Wrong" if failed else None


# ------------------------------------------------------------------
# Updated analyze_action_with_context (GOAL uses dedicated late search)
# Includes AE computation and fallback action_end_time
# ------------------------------------------------------------------
def analyze_action_with_context(action_data, goal_lines, action_type, all_data, action_index):
    action_id = action_data.get('id', '')
    screens = action_data['screens']
    data = action_data.get('data', [])
    key = 'p' if action_type == 'PRESS' else 'b'

    end_time_str = action_data.get('end_time')
    if end_time_str:
        try:
            action_end_time = datetime.strptime(end_time_str, "%H:%M:%S.%f")
        except:
            action_end_time = None
    else:
        action_end_time = None

    start_time_str = action_data.get('start_time')
    if start_time_str:
        try:
            session_start_time = datetime.strptime(start_time_str, "%H:%M:%S.%f")
        except:
            session_start_time = None
    else:
        session_start_time = None

    # ----- Fallback for action_end_time if it's None -----
    # Use start_time + last frame t as the action end time
    if action_end_time is None and start_time_str and data:
        try:
            last_t = data[-1].get('t', 0.0)
            start_time = datetime.strptime(start_time_str, "%H:%M:%S.%f")
            action_end_time = start_time + timedelta(seconds=last_t)
        except:
            action_end_time = None

    positions = get_positions_from_data(data, key, SCALE)

    def _planned_on_from_block():
        for k in ("on_sec", "planned_on_sec", "session_on_sec"):
            raw = action_data.get(k)
            if raw is None or raw == "" or raw == "-":
                continue
            try:
                val = float(raw)
            except (TypeError, ValueError):
                continue
            if val > 0:
                return val
        if not CAMERA_QR_ENABLED:
            return float(_cue_on_sec())
        return None

    planned_on = _planned_on_from_block()

    if not positions:
        return {
            'Action ID': action_id,
            'Action': action_type,
            'Screens': ', '.join(screens),
            'Result': 'Wrong',
            'Winning Screen': 'N/A',
            'Min Distance (px)': None,
            'Time of Min (s)': f"{planned_on:.3f}" if planned_on else '-',
            'Session Duration (s)': f"{planned_on:.3f}" if planned_on else '-',
            'Movement (px)': 0,
            'Direction': 'NONE',
            'AEP': 'N/A',
            'proj_t': None,
            'AE': 0.0
        }

    # GOAL uses raw points so nearby screens 1/8 (cameras in front) are not dropped
    # as "static". PASS/TARGET still drop static noise; PRESS uses the player track.
    if action_type == 'GOAL':
        track = positions
    elif action_type == 'PRESS':
        track = positions
    else:
        track = filter_static_ball_positions(positions) or positions

    track_duration = track[-1][0] if track else 0
    wall_session = None
    if action_end_time is not None and session_start_time is not None:
        wall_session = (action_end_time - session_start_time).total_seconds()
    # Image-cue: Session Duration = teammate On time (e.g. 1.5s), NOT last track t
    # (track often ends ~0.7s because keypoints start after a fixed delay).
    if planned_on is not None:
        session_duration = float(planned_on)
    elif wall_session and wall_session > 0:
        session_duration = float(wall_session)
    else:
        session_duration = float(track_duration) if track_duration else 0.0
    short_tempo = is_short_tempo_action(
        action_index, all_data, action_end_time, wall_session=wall_session
    )
    tempo_duration = float(session_duration) if session_duration else float(wall_session or 0)
    movement, direction = analyze_movement(track)
    late_window = dynamic_late_window(
        action_index, all_data, action_end_time, session_duration=tempo_duration
    )
    full_track = extended_track(
        track, action_index, all_data, key, action_end_time, session_start_time,
        window=late_window,
        continue_ball=(action_type in ("PASS", "TARGET")),
    )

    result = 'Wrong'
    winning_screen = 'N/A'
    display_time = '-'
    display_duration = '-'
    min_dist_display = None
    best_proj_t = None

    if action_type == 'GOAL':
        return analyze_goal_with_context(
            action_id, screens, track, full_track, session_duration,
            movement, direction, goal_lines
        )

    if action_type in ('PASS', 'TARGET', 'PRESS'):
        arrival, depth = best_arrival_in_positions(
            track, screens, goal_lines, action_type,
            session_duration=tempo_duration if short_tempo else None,
        )
        if arrival is not None:
            best_eff_dist, best_min_time, best_screen, best_proj_t = arrival
            arrive_t = first_arrival_time(
                track, best_screen, goal_lines, depth, post_radius=post_radius_for(action_type)
            )
            if arrive_t is None:
                arrive_t = best_min_time
            origin = finishing_return_origin(action_type, screens, track)
            came_back = returned_toward_origin(
                full_track, best_screen, screens, goal_lines, arrive_t, depth,
                origin=origin, post_radius=post_radius_for(action_type),
            )
            # Last 10% of the session is Late for every action, including a return.
            # A 3.00s On time is Late from 2.70s onward.
            # Finish-balls tests have one shared clock: a ball in the goal area
            # is a goal. There is no late, miss, or return check.
            finish_balls = bool((action_data or {}).get("finish_balls"))
            late_by_time = (not finish_balls) and arrival_in_late_window(arrive_t, session_duration)
            hip_decision = None
            if str(action_type or "").upper() == "PASS" and is_pass_main_goal(best_screen):
                # The live camera watch is the decision that advances the screen.
                # A saved track that disagrees must not turn that Correct into Wrong.
                flagged = str((action_data or {}).get("pass_hip_result") or "").strip()
                if flagged == "Correct":
                    hip_decision = "Correct"
                else:
                    hip_decision = pass_hip_from_block(
                        action_data, best_screen,
                        *get_screen_info(best_screen, goal_lines),
                        depth,
                    )
                    if hip_decision is None and flagged == "Wrong":
                        hip_decision = flagged
            pass_main = (
                str(action_type or "").upper() == "PASS" and is_pass_main_goal(best_screen)
            )
            if hip_decision == "Wrong" or (pass_main and hip_decision != "Correct"):
                result = "Wrong"
                winning_screen = best_screen
                display_time = f"{(arrive_t if arrive_t is not None else best_min_time):.3f}"
                display_duration = f"{session_duration:.3f}"
                min_dist_display = best_eff_dist
            elif hip_decision == "Correct" or finish_balls or bool((action_data or {}).get("cylinder_correct")):
                result = 'Correct'
                winning_screen = best_screen
                display_time = f"{(arrive_t if arrive_t is not None else best_min_time):.3f}"
                display_duration = f"{session_duration:.3f}"
                min_dist_display = best_eff_dist
            elif late_by_time:
                result = 'Late'
                winning_screen = best_screen
                display_time = f"{(arrive_t if arrive_t is not None else best_min_time):.3f}"
                display_duration = f"{session_duration:.3f}"
                min_dist_display = best_eff_dist
            elif action_type == 'PRESS':
                result = 'Correct'
                winning_screen = best_screen
                display_time = f"{best_min_time:.3f}"
                display_duration = f"{session_duration:.3f}"
                min_dist_display = best_eff_dist
            else:
                # Ball inside the green cylinder is a correct finish (return not required).
                result = 'Correct'
                winning_screen = best_screen
                display_time = f"{best_min_time:.3f}"
                display_duration = f"{session_duration:.3f}"
                min_dist_display = best_eff_dist

            # Short tempo: a weak in-session graze should lose to a clear BETWEEN/peek Late.
            if (
                not finish_balls
                and result in ('Correct', 'Miss')
                and short_tempo
                and action_end_time is not None
                and action_type in ('PASS', 'TARGET')
            ):
                found_late, late_screen, late_time, late_dist, late_proj = search_late_across_blocks(
                    action_index, all_data, screens, goal_lines, key, action_end_time, action_type,
                    late_window=late_window,
                    session_duration=tempo_duration if short_tempo else max(float(tempo_duration), float(SHORT_SESSION_SEC)),
                )
                if found_late and (
                    min_dist_display is None
                    or float(late_dist) + float(LATE_OVER_CORRECT_MARGIN) < float(min_dist_display)
                ):
                    result = 'Late'
                    winning_screen = late_screen
                    display_time = f"{late_time:.3f}"
                    display_duration = f"{session_duration:.3f}"
                    min_dist_display = late_dist
                    best_proj_t = late_proj
        else:
            # Live cylinder already cleared this finish-balls action, but the
            # sampled track never recorded an in-cylinder point.
            hip_flag = str((action_data or {}).get("pass_hip_result") or "").strip()
            finish_balls = bool((action_data or {}).get("finish_balls"))
            if (
                not hip_flag
                and finish_balls
                and str(action_type or "").upper() == "PASS"
                and screens
                and is_pass_main_goal(screens[0])
            ):
                # Static-filter can drop the in-goal samples; still honor the
                # raw pass HIP watch on the stored ball track.
                try:
                    sid0 = str(screens[0])
                    p0h, p1h = get_screen_info(sid0, goal_lines)
                    depth_h = arrival_depth_for(sid0, "PASS")
                    tracked = pass_hip_from_block(action_data, sid0, p0h, p1h, depth_h)
                    if tracked in ("Correct", "Wrong"):
                        hip_flag = tracked
                except Exception:
                    pass
            if hip_flag == "Wrong":
                result = "Wrong"
                winning_screen = str(
                    (action_data or {}).get("cylinder_screen")
                    or ((screens or ["N/A"])[0] if screens else "N/A")
                )
            elif finish_balls and (
                bool((action_data or {}).get("cylinder_correct")) or hip_flag == "Correct"
            ):
                result = 'Correct'
                winning_screen = str(
                    (action_data or {}).get("cylinder_screen")
                    or ((screens or ["N/A"])[0] if screens else "N/A")
                )
                # Ball was already in the approach zone when live advance fired.
                arrive_guess = min(0.80, float(session_duration or 0.80) or 0.80)
                display_time = f"{arrive_guess:.3f}"
                display_duration = (
                    f"{float(session_duration):.3f}" if session_duration else f"{arrive_guess:.3f}"
                )
            elif action_end_time is not None and not bool((action_data or {}).get("finish_balls")):
                found_late, late_screen, late_time, late_dist, late_proj = search_late_across_blocks(
                    action_index, all_data, screens, goal_lines, key, action_end_time, action_type,
                    late_window=late_window,
                    session_duration=tempo_duration if short_tempo else max(float(tempo_duration), float(SHORT_SESSION_SEC)),
                )
                if found_late:
                    result = 'Late'
                    winning_screen = late_screen
                    display_time = f"{late_time:.3f}"
                    display_duration = f"{session_duration:.3f}"
                    min_dist_display = late_dist
                    best_proj_t = late_proj

        if result == 'Wrong':
            # Wrong: keep goal-entry / session when known — high ET is a negative point
            if display_time == '-' and session_duration and float(session_duration) > 0:
                display_time = f"{float(session_duration):.3f}"
            if display_duration == '-' and session_duration and float(session_duration) > 0:
                display_duration = f"{float(session_duration):.3f}"
            winning_screen = winning_screen if winning_screen not in (None, '') else 'N/A'
            min_dist_display = min_dist_display

        # Goal-entry ET must not exceed Session Duration (On)
        if (
            display_time != '-'
            and session_duration
            and float(session_duration) > 0
        ):
            try:
                et_val = float(display_time)
                if et_val > float(session_duration):
                    display_time = f"{float(session_duration):.3f}"
            except (TypeError, ValueError):
                pass
        if display_duration == '-' and session_duration and float(session_duration) > 0:
            display_duration = f"{float(session_duration):.3f}"

        aep = get_aep_orientation(screens, winning_screen)
        finishing_time_val = float(display_time) if display_time != '-' else 0.0
        try:
            efficiency_window = float((action_data or {}).get("efficiency_max_sec") or 0)
        except (TypeError, ValueError):
            efficiency_window = 0.0
        ae = compute_action_efficiency(
            action_type, result, finishing_time_val, movement,
            max_time=efficiency_window or 3.0,
        )
        return {
            'Action ID': action_id,
            'Action': action_type,
            'Screens': ', '.join(screens),
            'Result': result,
            'Winning Screen': winning_screen,
            'Min Distance (px)': round(min_dist_display, 1) if min_dist_display is not None and min_dist_display != float('inf') else None,
            'Time of Min (s)': display_time,
            'Session Duration (s)': display_duration,
            'Movement (px)': movement,
            'Direction': direction,
            'AEP': aep,
            'proj_t': round(best_proj_t, 3) if best_proj_t is not None else None,
            'AE': ae,
            'finish_balls': bool((action_data or {}).get("finish_balls")),
            'budget_elapsed_sec': (action_data or {}).get("budget_elapsed_sec"),
            'budget_total_sec': (action_data or {}).get("budget_total_sec"),
        }

    sd = f"{float(session_duration):.3f}" if session_duration and float(session_duration) > 0 else '-'
    return {
        'Action ID': action_id,
        'Action': action_type,
        'Screens': ', '.join(screens),
        'Result': 'Wrong',
        'Winning Screen': 'N/A',
        'Min Distance (px)': None,
        'Time of Min (s)': sd,
        'Session Duration (s)': sd,
        'Movement (px)': 0,
        'Direction': 'NONE',
        'AEP': 'N/A',
        'proj_t': None,
        'AE': 0.0
    }

# ============================================================================
# HELPERS AND VIDEO WRITER (unchanged)
# ============================================================================

def get_timestamp():
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]

def ensure_directory(path):
    if not os.path.exists(path):
        os.makedirs(path)
    return path

def _read_flag_file(path):
    """Return True/False from a flag file, or None if missing/partial."""
    try:
        if not os.path.exists(path):
            return False
        with open(path, 'r', encoding='utf-8') as f:
            content = f.read().strip().lower()
        if not content:
            return None
        if content in ('true', '1', 'yes', 'on', 'paused'):
            return True
        if content in ('false', '0', 'no', 'off'):
            return False
        return None
    except Exception:
        return None


def parse_visualization_fields(content) -> dict:
    """Map visualization.txt to per-field flags. Legacy true/false means both."""
    raw = str(content or "").strip()
    if not raw:
        return {"A": False, "B": False}
    lower = raw.lower()
    if lower in ("true", "1", "yes", "on"):
        return {"A": True, "B": True}
    if lower in ("false", "0", "no", "off"):
        return {"A": False, "B": False}
    if raw[:1] == "{":
        try:
            data = json.loads(raw) or {}
        except Exception:
            return {"A": False, "B": False}
        return {
            "A": bool(data.get("A") or data.get("a")),
            "B": bool(data.get("B") or data.get("b")),
        }
    tokens = {
        part.strip().upper()[:1]
        for part in raw.replace(";", ",").split(",")
        if part.strip()
    }
    return {"A": "A" in tokens, "B": "B" in tokens}


def read_visualization_fields() -> dict:
    try:
        if not os.path.exists(VIZ_FILE):
            return {"A": False, "B": False}
        with open(VIZ_FILE, "r", encoding="utf-8") as handle:
            return parse_visualization_fields(handle.read())
    except Exception:
        return {"A": False, "B": False}


def read_visualization_setting():
    """True when either field's camera vis is on (legacy callers)."""
    fields = read_visualization_fields()
    return bool(fields.get("A") or fields.get("B"))


def _players_fields_manual_coach() -> bool:
    try:
        path = os.path.join(SIMUST_PLAYER_DIRECTORY, "players_fields.json")
        if not os.path.isfile(path):
            return False
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle) or {}
        return bool(data.get("manual_coach"))
    except Exception:
        return False


def parse_simulation_fields(content) -> dict:
    """Map arena_simulation.txt to per-field flags. Legacy true/false means both."""
    raw = str(content or "").strip()
    if not raw:
        return {"A": False, "B": False}
    lower = raw.lower()
    if lower in ("true", "1", "yes", "on"):
        return {"A": True, "B": True}
    if lower in ("false", "0", "no", "off"):
        return {"A": False, "B": False}
    if raw[:1] == "{":
        try:
            data = json.loads(raw) or {}
        except Exception:
            return {"A": False, "B": False}
        return {
            "A": bool(data.get("A") or data.get("a")),
            "B": bool(data.get("B") or data.get("b")),
        }
    tokens = {
        part.strip().upper()[:1]
        for part in raw.replace(";", ",").split(",")
        if part.strip()
    }
    return {"A": "A" in tokens, "B": "B" in tokens}


def read_simulation_fields() -> dict:
    try:
        if not os.path.exists(SIM_FILE):
            return {"A": False, "B": False}
        with open(SIM_FILE, "r", encoding="utf-8") as handle:
            return parse_simulation_fields(handle.read())
    except Exception:
        return {"A": False, "B": False}


def parse_simulator_score_mode(raw) -> int:
    """Mode 1 = fail unlock scores. Mode 2 = always unlock / level up."""
    try:
        if isinstance(raw, dict):
            raw = raw.get("mode", raw.get("score_mode", 2))
        mode = int(str(raw or "2").strip().split()[0])
    except (TypeError, ValueError):
        mode = SIM_SCORE_MODE_PASS
    if mode not in (SIM_SCORE_MODE_FAIL, SIM_SCORE_MODE_PASS):
        return SIM_SCORE_MODE_PASS
    return mode


def read_simulator_score_mode() -> int:
    try:
        if not os.path.exists(SIM_SCORE_MODE_FILE):
            return SIM_SCORE_MODE_PASS
        with open(SIM_SCORE_MODE_FILE, "r", encoding="utf-8") as handle:
            return parse_simulator_score_mode(handle.read())
    except Exception:
        return SIM_SCORE_MODE_PASS


def read_pause_fields() -> dict:
    """Per-field pause. Legacy true/false still means both fields."""
    try:
        if not os.path.exists(PAUSE_FILE):
            return {"A": False, "B": False}
        with open(PAUSE_FILE, "r", encoding="utf-8") as handle:
            raw = handle.read().strip()
    except Exception:
        return {"A": False, "B": False}
    lower = raw.lower()
    if lower in ("true", "1", "yes", "on", "paused"):
        return {"A": True, "B": True}
    if lower in ("false", "0", "no", "off", ""):
        return {"A": False, "B": False}
    if raw[:1] == "{":
        try:
            data = json.loads(raw) or {}
        except Exception:
            return {"A": False, "B": False}
        return {"A": bool(data.get("A")), "B": bool(data.get("B"))}
    return {"A": False, "B": False}


def read_pause_setting():
    fields = read_pause_fields()
    return bool(fields.get("A") and fields.get("B"))


class ArenaSimulator:
    """Synthetic ball + player for empty-arena testing of the realtime pipeline.

    PASS / TARGET / PRESS:
      Correct — arrive in the goal area during the session and come back.
      Miss    — arrive in the goal area and do not come back, even after the session.
      Late    — first arrival is after the session.
      Wrong   — never arrive.
    Finish-balls tests use one shared clock. Tests 1 to 5 send about
    100%, 80%, 50%, 20%, then 100% of the balls into the goal. After that
    share, the ball stays out, the clock runs out, and the rest are wrong.
    GOAL (cameras face screens 1 and 8; posts count):
      Correct — reach the goal line / proj_t band during the session and do not
                come back toward the send origin.
      Late    — first reach the line after the session and do not come back.
      Wrong   — any other case (including a return toward the origin).
    GOAL shots start at the real send origin and aim at rotating spots
    (corners, up-center, up-corners, through the line) — not only the midpoint.
    GOAL and TARGET include physical camera facts: the ball smears along its
    velocity and YOLO drops some fast/blurred frames. GOAL also grows as it
    nears the camera. PASS / PRESS stay crisp.
    """

    PLAYER_HOME = (280.0, 268.0)
    BALL_HOME = (302.0, 282.0)
    PASS_CYCLE = ("correct", "miss", "late", "wrong")
    OTHER_CYCLE = ("correct", "miss", "late", "wrong")
    GOAL_CYCLE = ("correct", "late", "wrong")
    GOAL_PROBE = False

    def __init__(self, field_id="A"):
        fid = normalize_field(field_id) or "A"
        self.field_id = fid
        cfg = field_config(fid) or {}
        if fid == "B":
            player_home = cfg.get("sim_player_home") or (953.0, 134.0)
            ball_home = cfg.get("sim_ball_home") or (975.0, 148.0)
        else:
            player_home = cfg.get("sim_player_home") or (333.0, 154.0)
            ball_home = cfg.get("sim_ball_home") or (355.0, 168.0)
        self.PLAYER_HOME = (float(player_home[0]), float(player_home[1]))
        self.BALL_HOME = (float(ball_home[0]), float(ball_home[1]))
        self.wrong_xy_default = (self.PLAYER_HOME[0] + 140.0, self.PLAYER_HOME[1] - 68.0)
        self.action = None
        self.screens = []
        self.start_ts = 0.0
        self.active = False
        self.parked = False
        self.late_phase = False
        self.late_start_ts = 0.0
        self.intended = "correct"
        self.outcome_index = 0
        self.target_xy = self.BALL_HOME
        self.miss_xy = self.BALL_HOME
        self.late_hold_xy = self.BALL_HOME
        self.late_start_xy = self.BALL_HOME
        self.late_from_xy = self.BALL_HOME
        self.late_finish_xy = self.BALL_HOME
        self.late_finish_roll_xy = self.BALL_HOME
        self.wrong_xy = self.wrong_xy_default
        self.goal_late_start_xy = self.BALL_HOME
        self.line_p0 = None
        self.line_p1 = None
        self.last_ball = self.BALL_HOME
        self.last_player = self.PLAYER_HOME
        self.start_xy = self.BALL_HOME
        self.hold_finish = False
        self.hold_xy = self.BALL_HOME
        self.hold_player = self.PLAYER_HOME
        self.probe_name = ""
        self.travel_s = 0.70
        self.last_ball_vel = (0.0, 0.0)
        self.last_ball_radius = 6.0
        self.last_blur = 0.0
        self.last_detected = True
        self.last_step_ts = 0.0
        self._prev_ball = None
        self._miss_streak = 0
        self._goal_rng = random.Random(1808)
        self.goal_closeness = 0.0
        self.aim_in_index = 0
        self.aim_out_index = 0
        self.aim_name = ""
        self.border_index = 0
        self.finish_balls = False
        self.always_correct = False
        self.always_fail = False

    def _finish_plan(self, test_num, action_in_set, actions_in_set):
        """Tests 1–5: about 100%, 80%, 50%, 20%, then 100% in the goal."""
        if getattr(self, "always_fail", False):
            return "miss"
        if getattr(self, "always_correct", False):
            return "finish"
        from smart_simust_player import finish_balls_sim_plan
        return finish_balls_sim_plan(test_num, action_in_set, actions_in_set)

    def start_action(self, action, screens, finish_balls=False, action_in_set=0, actions_in_set=0, test_num=0):
        self.parked = False
        self.action = (action or "").upper()
        # Multi-goal cues (HP S3): both cylinders stay lit; aim the first screen
        # first. After that hit, realtime retargets this sim to the remainder.
        all_screens = [str(s) for s in (screens or [])]
        # Dual-goal AP (exactly two screens): keep both mouths so L/R preference
        # is measurable. Other finish_balls multi-cues still aim the first seat.
        if finish_balls and len(all_screens) > 2:
            self.screens = all_screens[:1]
        else:
            self.screens = all_screens
        self.finish_balls = bool(finish_balls)
        self.start_ts = time.time()
        self.active = True
        self.late_phase = False
        self.hold_finish = False
        self.target_xy, self.line_p0, self.line_p1 = self._line_target(self.screens)
        # Stay off the line during the QR. GOAL needs a valid projection (0..1)
        # so late search can run; PASS/TARGET/PRESS stay on the home side so the
        # path never enters FINISH_DIST.
        if self.action == "GOAL":
            origin = goal_send_origin(self.screens)
            self.miss_xy = self._perp_from_mid(78)
            # Late: stay near the send origin so the session never enters the mouth.
            self.late_hold_xy = (origin[0] + 40.0, origin[1])
            self.late_start_xy = origin
            self.goal_late_start_xy = self.late_start_xy
            self.wrong_xy = (origin[0] - 80.0, origin[1] + 10.0)
        else:
            self.miss_xy = self._offset_from_line(78)
            self.late_start_xy, self.late_hold_xy = self._late_local_pair(118.0, 44.0, goal=False)
            self.goal_late_start_xy = self.late_start_xy
            self.wrong_xy = self._far_from_all_screens(240, min_from_home=50)
        self.late_finish_xy = self._closest_screen_mid(self.late_hold_xy)
        self.late_finish_roll_xy = self._along_line_from(self.late_finish_xy, 28.0)
        self.start_xy = self.BALL_HOME
        if self.action == "TARGET" and target_uses_screen8_origin(self.screens):
            origin = target_send_origin(self.screens)
            self.start_xy = origin
            self.late_start_xy = origin
            self.late_hold_xy = (origin[0] + 40.0, origin[1])
            self.wrong_xy = (origin[0] - 80.0, origin[1] + 10.0)
            self.late_finish_xy = self._closest_screen_mid(origin)
            self.late_finish_roll_xy = self._along_line_from(self.late_finish_xy, 28.0)
        if self.action == "PRESS" and self.line_p0 and self.line_p1:
            # Recorded PRESS point is the body center, above the anchor.
            cx, cy = goal_circle_center(self.line_p0, self.line_p1)
            self.late_finish_xy = (cx, cy + 29.0)
        self.probe_name = ""
        self.aim_name = ""
        self.travel_s = 0.70
        self.last_step_ts = 0.0
        self._prev_ball = None
        self._miss_streak = 0
        self.last_ball_vel = (0.0, 0.0)
        self.last_blur = 0.0
        self.last_detected = True
        seed = 1800 + (80 if any(screen_base_id(s) in GOAL_MOUTH_SCREENS for s in self.screens) else 10) + int(self.outcome_index)
        self._goal_rng = random.Random(seed)
        # Screen 1's mouth covers the left-camera baseline; home sits inside it.
        # Start from the pitch side so in-session "late" / "wrong" are not already arrivals.
        if self.action == "GOAL" and self.line_p0 and self.line_p1:
            goal_screen = self.screens[0] if self.screens else "8"
            depth = arrival_depth_for(goal_screen, "GOAL")
            self.start_xy = goal_send_origin(self.screens)
            self.travel_s = GOAL_SHOT_TRAVEL_S
            if self.GOAL_PROBE and not getattr(self, "always_correct", False):
                name = GOAL_PROBE_ZONES[self.outcome_index % len(GOAL_PROBE_ZONES)]
                self.outcome_index += 1
                self.probe_name = name
                self.aim_name = name
                self.target_xy = goal_probe_xy(self.line_p0, self.line_p1, name)
                self.start_xy = goal_send_origin(self.screens)
                self.travel_s = GOAL_PROBE_TRAVEL_S
                self.intended = "correct"
                dist, proj_t, _, _ = compute_projection(self.target_xy, self.line_p0, self.line_p1)
                now_in = in_goal_area(self.target_xy, self.line_p0, self.line_p1, depth)
                print(
                    f"  [SIM] GOAL probe={name} screen={self.screens} target={self.target_xy} "
                    f"dist={dist:.1f} proj_t={proj_t:.3f} band={'IN' if now_in else 'OUT'}"
                )
                return
            self.intended = (
                self._finish_plan(test_num, action_in_set, actions_in_set)
                if self.finish_balls else self._next_outcome(self.action)
            )
            if getattr(self, "always_fail", False):
                self.travel_s = MODE1_OTHER_TRAVEL_S
                self.finish_travel_s = MODE1_OTHER_TRAVEL_S
            aim_as = "wrong" if self.intended == "wrong" else (
                "correct" if self.finish_balls else self.intended
            )
            name, xy = self._next_goal_aim(aim_as)
            self.aim_name = name
            self.probe_name = name
            self.target_xy = xy
            if self.intended == "late":
                self.late_finish_xy = xy
            elif self.intended == "wrong":
                self.wrong_xy = xy
            dist, proj_t, _, _ = compute_projection(xy, self.line_p0, self.line_p1)
            now_in = in_goal_area(xy, self.line_p0, self.line_p1, depth)
            print(
                f"  [SIM] GOAL -> {self.screens} intended={self.intended.upper()} aim={name} "
                f"target={xy} dist={dist:.1f} proj_t={proj_t:.3f} band={'IN' if now_in else 'OUT'}"
            )
            return
        self.intended = (
            self._finish_plan(test_num, action_in_set, actions_in_set)
            if self.finish_balls else self._next_outcome(self.action)
        )
        self.finish_travel_s = 2.40 if self.intended == "slow" else 0.70
        screen = self.screens[0] if self.screens else ""
        depth = arrival_depth_for(screen, self.action) if screen else float(FINISH_DIST)
        # Land just inside the drawn border so a moving frame is still accepted.
        name, xy = self._next_region_border(max(8.0, depth - 12.0))
        self.aim_name = name
        tracked = xy
        if self.action == "PRESS":
            # Recorded player point is the body center, above the anchor.
            xy = (xy[0], xy[1] + 29.0)
        self.target_xy = xy
        if getattr(self, "always_fail", False):
            # Mode 1: no simulated player. The operator drags the ball by hand.
            self.intended = "manual"
            self.aim_name = "manual"
            self._sim_frame = 0
            self._mode1_live = False
            self._mode1_phase = None
            self._mouse_grabbed = False
            self.start_xy = self.BALL_HOME
            self.last_ball = self.BALL_HOME
            self.last_player = self.PLAYER_HOME
            self.target_xy = self.BALL_HOME
            tracked = self.BALL_HOME
        paint_aim = self._paint_aim_xy(screen)
        if getattr(self, "always_correct", False) and (
            (self.line_p0 and self.line_p1) or paint_aim is not None
        ):
            # Mode 2 must score every action quickly and STAY in the goal.
            # Intended "correct" returns home after 0.7s and was burning the
            # clock (Foundation AE ~62%, finish-balls Wrongs → ~64%).
            # "finish" arrives and holds so advance_on_goal / Correct can fire.
            # PRESS: the person track enters the goal paint (not the ball).
            self.intended = "finish"
            self.aim_name = "center"
            # PRESS: player track walks into the goal paint (ball tags along).
            # PASS/GOAL: ball track aims the paint / mouth center.
            if paint_aim is not None:
                self.target_xy = paint_aim
            elif self.line_p0 and self.line_p1:
                self.target_xy = self._center_inside_goal(40.0)
            self._ensure_finish_target_in_goal()
            tracked = self.target_xy
            # Keep AET high enough that PASS Correct AE clears unlock gates.
            self.finish_travel_s = 0.40
        if self.line_p0 and self.line_p1:
            dist, proj_t, _, _ = compute_projection(tracked, self.line_p0, self.line_p1)
            now_in = in_goal_area(
                tracked,
                self.line_p0,
                self.line_p1,
                depth,
                post_radius=post_radius_for(self.action),
                screen=screen,
            )
        else:
            dist, proj_t, now_in = 0.0, 0.5, bool(paint_aim)
        print(
            f"  [SIM] {self.action} -> {self.screens} intended={self.intended.upper()} "
            f"border={name} target={tuple(round(v, 1) for v in tracked)} "
            f"dist={dist:.1f} proj_t={proj_t:.3f} band={'IN' if now_in else 'OUT'} "
            f"depth={depth:.0f}"
        )

    def stop(self):
        """Simulation is off for this field. Leave no player, ball, or late roll."""
        self.active = False
        self.late_phase = False
        self.hold_finish = False
        self.action = None
        self.parked = True

    def end_action(self):
        self.active = False
        if self.intended == "late":
            self.late_phase = True
            self.hold_finish = False
            self.late_start_ts = time.time()
            self.late_from_xy = self.last_ball
        elif self.intended == "miss" or (self.intended == "correct" and self.action == "GOAL"):
            # Stay in the goal after the QR so after-session frames do not look like a return.
            self.late_phase = False
            self.hold_finish = True
            self.hold_xy = self.last_ball
            self.hold_player = self.last_player
        else:
            self.late_phase = False
            self.hold_finish = False
            self.action = None

    def _next_region_border(self, depth):
        """Next acceptance-border point that still counts as inside the band."""
        if not self.line_p0 or not self.line_p1:
            return "line_center", self.target_xy
        points = region_border_points(self.line_p0, self.line_p1, depth, self.BALL_HOME)
        post_r = post_radius_for(self.action)
        inside = []
        for name, xy in points:
            if name == "border_out":
                continue
            clipped = self._clip(xy[0], xy[1])
            if in_goal_area(clipped, self.line_p0, self.line_p1, depth, post_radius=post_r):
                inside.append((name, clipped))
        if not inside:
            return "line_center", self.target_xy
        name, xy = inside[self.border_index % len(inside)]
        self.border_index += 1
        return name, xy

    def _next_outcome(self, action):
        if getattr(self, "always_fail", False):
            return "miss"
        if getattr(self, "always_correct", False):
            return "correct"
        if action == "GOAL":
            cycle = self.GOAL_CYCLE
        elif action == "PASS":
            cycle = self.PASS_CYCLE
        else:
            cycle = self.OTHER_CYCLE
        result = cycle[self.outcome_index % len(cycle)]
        self.outcome_index += 1
        return result

    def _next_goal_aim(self, intended):
        """Rotate GOAL destinations: corners / up-center / through, not only mid."""
        if intended in ("correct", "late"):
            name = GOAL_AIM_IN[self.aim_in_index % len(GOAL_AIM_IN)]
            self.aim_in_index += 1
        else:
            name = GOAL_AIM_OUT[self.aim_out_index % len(GOAL_AIM_OUT)]
            self.aim_out_index += 1
        if name == "sidestep":
            origin = goal_send_origin(self.screens)
            return name, (origin[0] - 80.0, origin[1] + 10.0)
        return name, goal_probe_xy(self.line_p0, self.line_p1, name)

    def _uses_physical_ball(self):
        return self.action in ("GOAL", "TARGET")

    def _paint_aim_xy(self, screen=None):
        """Center of Goal Area paint (Top/Bottom halves land in the painted half)."""
        sid = str(screen or ((self.screens or [""])[0]) or "").strip()
        if not sid:
            return None
        try:
            import simust_goal_paint as goal_paint

            view = goal_paint.paint_view(sid)
        except Exception:
            return None
        if not view:
            return None
        bbox = view.get("bbox")
        if not bbox or len(bbox) < 4:
            return None
        try:
            x0, y0, x1, y1 = (
                float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
            )
        except (TypeError, ValueError):
            return None
        if x1 <= x0 or y1 <= y0:
            return None
        return ((x0 + x1) * 0.5, (y0 + y1) * 0.5)

    def _center_inside_goal(self, dist=40.0):
        """A point inside the drawn green circle, on the home side of its center.

        Elders Focus Top/Bottom goals (A1T/A1B…) must aim at paint-half centers —
        the full-mouth circle center often misses the painted T or B region.
        """
        screen = self.screens[0] if self.screens else ""
        paint_xy = self._paint_aim_xy(screen)
        if paint_xy is not None:
            return paint_xy
        cx, cy = goal_circle_center(self.line_p0, self.line_p1)
        depth = arrival_depth_for(screen, self.action or "PASS") if screen else float(FINISH_DIST)
        radius = goal_circle_radius(depth, self.line_p0, self.line_p1)
        x0, y0 = float(self.line_p0[0]), float(self.line_p0[1])
        x1, y1 = float(self.line_p1[0]), float(self.line_p1[1])
        dx, dy = x1 - x0, y1 - y0
        length = math.hypot(dx, dy) or 1.0
        nx, ny = -dy / length, dx / length
        hx, hy = self.BALL_HOME
        if (hx - cx) * nx + (hy - cy) * ny < 0:
            nx, ny = -nx, -ny
        inset = min(float(dist), max(0.0, radius * 0.45))
        return (cx + nx * inset, cy + ny * inset)

    # Mode 2 finish bounce: hold on target, then reverse far enough that a
    # dropped camera/sim frame still shows a heading flip inside HIP.
    FINISH_BOUNCE_HOLD_S = 0.10
    FINISH_BOUNCE_BACK_PX = 28.0

    def _finish_bounce_xy(self, target_xy, back_px=None):
        """Point a short reverse from the finish target toward the send origin."""
        origin = self.start_xy or self.BALL_HOME
        tx, ty = float(target_xy[0]), float(target_xy[1])
        dx = float(origin[0]) - tx
        dy = float(origin[1]) - ty
        span = math.hypot(dx, dy) or 1.0
        back = float(self.FINISH_BOUNCE_BACK_PX if back_px is None else back_px)
        return (tx + dx / span * back, ty + dy / span * back)

    def _ensure_finish_target_in_goal(self):
        """Nudge the finish target so inbound+turn can Correct inside goal paint.

        Correct no longer depends on the red HIP zone — only goal area.
        Top/Bottom and Field B mouths prefer the paint bbox center first.
        """
        sid = str((self.screens or [""])[0] or "")
        if not sid:
            return
        paint_xy = self._paint_aim_xy(sid)
        if not self.line_p0 or not self.line_p1:
            # Paint-only mouths (A7/B7, or missing line): still aim the paint.
            if paint_xy is not None:
                self.target_xy = paint_xy
            return
        depth = arrival_depth_for(sid, self.action or "PASS")
        back = float(self.FINISH_BOUNCE_BACK_PX)

        def _ok(pt, radius=12.0):
            return bool(
                in_goal_area(
                    pt,
                    self.line_p0,
                    self.line_p1,
                    depth,
                    screen=sid,
                    radius_x=float(radius),
                    radius_y=float(radius),
                )
            )

        if paint_xy is not None:
            bounce = self._finish_bounce_xy(paint_xy, back)
            if _ok(paint_xy, 0.0) or _ok(paint_xy, 12.0):
                # Prefer paint center even if bounce is slightly outside — Mode 2
                # finishes on arrival inside paint for T/B halves.
                self.target_xy = paint_xy
                return

        tx, ty = float(self.target_xy[0]), float(self.target_xy[1])
        bounce = self._finish_bounce_xy((tx, ty), back)

        def _pick(radius):
            if _ok((tx, ty), radius) and _ok(bounce, radius):
                return (tx, ty)
            if paint_xy is not None:
                cx, cy = float(paint_xy[0]), float(paint_xy[1])
            else:
                cx, cy = goal_circle_center(self.line_p0, self.line_p1)
            best = None
            best_d = None
            for ang in range(0, 360, 5):
                rad = math.radians(ang)
                for dist in range(8, 100, 2):
                    x = cx + math.cos(rad) * float(dist)
                    y = cy + math.sin(rad) * float(dist)
                    pt = (x, y)
                    if not _ok(pt, radius):
                        continue
                    if not _ok(self._finish_bounce_xy(pt, back), radius):
                        continue
                    d = math.hypot(x - tx, y - ty)
                    if best_d is None or d < best_d:
                        best_d = d
                        best = pt
            return best

        # Prefer a center-in goal pocket; fall back to a 12px ball touch (B3).
        chosen = _pick(0.0) or _pick(12.0)
        if chosen is not None:
            self.target_xy = chosen

    def _line_target(self, screens):
        # Prefer goal-mouth screens (1/7/8) so area 7 is not skipped for a side keypoint.
        ordered = list(screens or [])
        mouths = [s for s in ordered if screen_base_id(s) in GOAL_MOUTH_SCREENS]
        for screen in mouths + [s for s in ordered if s not in mouths]:
            p0, p1 = get_screen_info(screen, GOAL_LINES)
            if p0 is None:
                continue
            mid = ((p0[0] + p1[0]) / 2.0, (p0[1] + p1[1]) / 2.0)
            return mid, p0, p1
        return (640.0, 280.0), (600.0, 280.0), (680.0, 280.0)

    def _min_dist_to_screens(self, pt):
        best = float("inf")
        for screen in self.screens:
            p0, p1 = get_screen_info(screen, GOAL_LINES)
            if p0 is None:
                continue
            d, _ = get_effective_distance(pt, p0, p1)
            if d < best:
                best = d
        return best

    def _point_line_dist(self, pt):
        if not self.line_p0 or not self.line_p1:
            return float("inf")
        return get_effective_distance(pt, self.line_p0, self.line_p1)[0]

    def _far_from_all_screens(self, min_clearance, min_from_home=50.0):
        """In-frame point at least min_clearance from every listed screen, and not on home."""
        hx, hy = self.BALL_HOME
        saved = (self.line_p0, self.line_p1, self.target_xy)
        samples = [(220.0, 200.0), (400.0, 140.0), (180.0, 310.0), (450.0, 250.0),
                   (350.0, 180.0), (250.0, 120.0), (500.0, 300.0), (320.0, 220.0)]
        for screen in self.screens:
            p0, p1 = get_screen_info(screen, GOAL_LINES)
            if p0 is None:
                continue
            self.line_p0, self.line_p1 = p0, p1
            self.target_xy = ((p0[0] + p1[0]) / 2.0, (p0[1] + p1[1]) / 2.0)
            samples.append(self._offset_from_line(min_clearance))
            samples.append(self._offset_from_line(min_clearance + 70))
        self.line_p0, self.line_p1, self.target_xy = saved
        best = None
        best_score = -1.0
        for raw in samples:
            pt = self._clip(raw[0], raw[1])
            d_screens = self._min_dist_to_screens(pt)
            d_home = math.hypot(pt[0] - hx, pt[1] - hy)
            if d_screens >= min_clearance and d_home >= min_from_home:
                return pt
            score = d_screens + 0.15 * d_home
            if score > best_score:
                best_score = score
                best = pt
        return best if best is not None else self.BALL_HOME

    def _closest_screen_mid(self, pt):
        """Midpoint of the listed screen nearest this point (short late finish)."""
        best_mid = self.target_xy
        best_d = float("inf")
        for screen in self.screens:
            p0, p1 = get_screen_info(screen, GOAL_LINES)
            if p0 is None:
                continue
            d, _ = get_effective_distance(pt, p0, p1)
            if d < best_d:
                best_d = d
                best_mid = ((p0[0] + p1[0]) / 2.0, (p0[1] + p1[1]) / 2.0)
        return best_mid

    def _along_line_from(self, pt, span):
        p0, p1 = self.line_p0, self.line_p1
        nearest = None
        nearest_d = float("inf")
        for screen in self.screens:
            cand0, cand1 = get_screen_info(screen, GOAL_LINES)
            if cand0 is None:
                continue
            d, _ = get_effective_distance(pt, cand0, cand1)
            if d < nearest_d:
                nearest_d = d
                nearest = (cand0, cand1)
        if nearest:
            p0, p1 = nearest
        if not p0 or not p1:
            return self._clip(pt[0] + span, pt[1])
        tx, ty = p1[0] - p0[0], p1[1] - p0[1]
        nlen = math.hypot(tx, ty) or 1.0
        return self._clip(pt[0] + (tx / nlen) * span, pt[1] + (ty / nlen) * span)

    def _late_hold_near_home(self, clearance, goal=False):
        """Closest practical point to home that stays outside FINISH_DIST of every listed screen."""
        if goal:
            return self._perp_from_mid(clearance)
        hx, hy = self.BALL_HOME
        home = (hx, hy)
        if self._min_dist_to_screens(home) >= clearance:
            return home
        nearest = None
        nearest_d = float("inf")
        for screen in self.screens:
            p0, p1 = get_screen_info(screen, GOAL_LINES)
            if p0 is None:
                continue
            d, _ = get_effective_distance(home, p0, p1)
            if d < nearest_d:
                nearest_d = d
                nearest = (p0, p1)
        if not nearest:
            return home
        saved = (self.line_p0, self.line_p1, self.target_xy)
        self.line_p0, self.line_p1 = nearest
        p0, p1 = nearest
        self.target_xy = ((p0[0] + p1[0]) / 2.0, (p0[1] + p1[1]) / 2.0)
        chosen = home
        for dist in range(int(clearance), 280, 6):
            pt = self._offset_from_line(float(dist))
            if self._min_dist_to_screens(pt) >= clearance:
                chosen = pt
                break
            chosen = pt
        self.line_p0, self.line_p1, self.target_xy = saved
        return chosen

    def _late_local_pair(self, clearance, span, goal=False):
        """Two nearby safe points: one short control step, then freeze (no pitch-wide run)."""
        a = self._late_hold_near_home(clearance, goal=goal)
        ax, ay = a
        dirs = []
        if self.line_p0 and self.line_p1:
            tx = self.line_p1[0] - self.line_p0[0]
            ty = self.line_p1[1] - self.line_p0[1]
            nlen = math.hypot(tx, ty) or 1.0
            dirs.append((tx / nlen, ty / nlen))
            dirs.append((-tx / nlen, -ty / nlen))
        dirs.extend([(1.0, 0.0), (0.0, 1.0), (-0.8, 0.6), (0.6, -0.8), (-1.0, 0.0), (0.0, -1.0)])
        min_ok = 108.0
        for ux, uy in dirs:
            b = self._clip(ax + ux * span, ay + uy * span)
            if math.hypot(b[0] - ax, b[1] - ay) < 36:
                continue
            if self._min_dist_to_screens(a) >= min_ok and self._min_dist_to_screens(b) >= min_ok:
                if goal:
                    _d0, t0 = get_effective_distance(a, self.line_p0, self.line_p1)
                    _d1, t1 = get_effective_distance(b, self.line_p0, self.line_p1)
                    if not (0.0 <= t0 <= 1.0 and 0.0 <= t1 <= 1.0):
                        continue
                return a, b
        b = self._clip(ax + span, ay)
        return a, b

    def _offset_from_line(self, dist):
        """Point on the home side of the goal line, still in-frame, ~dist px away."""
        if not self.line_p0 or not self.line_p1:
            return self._lerp(self.target_xy, self.BALL_HOME, 0.45)
        x0, y0 = self.line_p0
        x1, y1 = self.line_p1
        hx, hy = self.BALL_HOME
        _d, proj_t, _, _ = compute_projection((hx, hy), self.line_p0, self.line_p1)
        t_seg = max(0.0, min(1.0, proj_t))
        cx = x0 + t_seg * (x1 - x0)
        cy = y0 + t_seg * (y1 - y0)
        vx, vy = hx - cx, hy - cy
        nlen = math.hypot(vx, vy)
        if nlen < 1e-3:
            vx, vy = -(y1 - y0), (x1 - x0)
            nlen = math.hypot(vx, vy) or 1.0
        vx, vy = vx / nlen, vy / nlen
        min_ok = dist * 0.85
        candidates = []
        for scale in (dist, dist + 40, dist + 80, dist + 120):
            candidates.append((cx + vx * scale, cy + vy * scale))
        candidates.extend([self.BALL_HOME, (220.0, 200.0), (400.0, 140.0), (180.0, 310.0)])
        best = None
        best_d = -1.0
        for raw in candidates:
            clipped = self._clip(raw[0], raw[1])
            d = self._point_line_dist(clipped)
            if d >= min_ok:
                return clipped
            if d > best_d:
                best_d = d
                best = clipped
        return best if best is not None else self.BALL_HOME

    def _perp_from_mid(self, dist):
        """Offset from segment midpoint along the perpendicular that stays in-frame.

        Keeps 0<=proj_t<=1 so GOAL late search is allowed.
        """
        if not self.line_p0 or not self.line_p1:
            return self._offset_from_line(dist)
        x0, y0 = self.line_p0
        x1, y1 = self.line_p1
        mx, my = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        nx, ny = -(y1 - y0), (x1 - x0)
        nlen = math.hypot(nx, ny) or 1.0
        nx, ny = nx / nlen, ny / nlen
        min_ok = dist * 0.85
        best = None
        best_d = -1.0
        for sign in (1.0, -1.0):
            for scale in (dist, dist + 40, dist + 80):
                clipped = self._clip(mx + sign * nx * scale, my + sign * ny * scale)
                d = self._point_line_dist(clipped)
                _eff, proj_t = get_effective_distance(clipped, self.line_p0, self.line_p1)
                if d >= min_ok and 0.0 <= proj_t <= 1.0:
                    return clipped
                if d > best_d and 0.0 <= proj_t <= 1.0:
                    best_d = d
                    best = clipped
        return best if best is not None else self._offset_from_line(dist)

    def blank_half(self):
        frame = np.zeros((SIM_FRAME_HEIGHT, SIM_FRAME_WIDTH // 2, 3), dtype=np.uint8)
        frame[:] = (28, 72, 32)
        cv2.rectangle(frame, (8, 8), (SIM_FRAME_WIDTH // 2 - 8, SIM_FRAME_HEIGHT - 8), (40, 110, 50), 1)
        return frame

    def _lerp(self, a, b, u):
        u = max(0.0, min(1.0, u))
        return (a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u)

    def _clip(self, x, y):
        return (
            max(8.0, min(float(SIM_FRAME_WIDTH - 8), x)),
            max(8.0, min(float(SIM_FRAME_HEIGHT - 8), y)),
        )

    def _point_outside_hip(self, screen, goal):
        """A frame point far enough outside the HIP zone that the ball body is out."""
        try:
            reload_hip_zone_calibration()
        except Exception:
            pass
        gx, gy = float(goal[0]), float(goal[1])
        candidates = (
            (gx, 10.0),
            (gx, float(SIM_FRAME_HEIGHT) - 10.0),
            (16.0, 16.0),
            (float(SIM_FRAME_WIDTH) - 16.0, 16.0),
            (16.0, float(SIM_FRAME_HEIGHT) - 16.0),
            (float(SIM_FRAME_WIDTH) - 16.0, float(SIM_FRAME_HEIGHT) - 16.0),
        )
        for raw_x, raw_y in candidates:
            xy = self._clip(raw_x, raw_y)
            if not ball_overlaps_hip(xy, screen, 36.0):
                return xy
        return self._clip(gx, 10.0)

    def _ball_player_for_outcome(self, t, now):
        target = self.target_xy
        is_press = self.action == "PRESS"
        intended = self.intended

        if self.hold_finish:
            bx, by = self.hold_xy
            px, py = self.hold_player
            return bx, by, px, py

        if self.late_phase:
            elapsed = now - self.late_start_ts
            dest = self.late_finish_xy
            start = self.late_from_xy
            if elapsed <= 0.40:
                pos = self._lerp(start, dest, elapsed / 0.40)
            elif self.action == "GOAL":
                pos = dest
            else:
                pos = self._lerp(dest, self.late_finish_roll_xy, min(1.0, (elapsed - 0.40) / 0.30))
            bx, by = pos
            if is_press:
                px, py = bx - 16, by - 10
            else:
                px, py = self._lerp(self.PLAYER_HOME, dest, 0.10)
            if elapsed > 2.2 and self.action != "GOAL":
                self.late_phase = False
            return bx, by, px, py

        if not self.active:
            wobble = math.sin(now * 1.15)
            rest = self.start_xy or self.BALL_HOME
            px = self.PLAYER_HOME[0] + wobble * 7
            py = self.PLAYER_HOME[1]
            bx = rest[0] + wobble * 5
            by = rest[1]
            return bx, by, px, py

        if intended == "correct":
            if self.action == "GOAL":
                u = min(1.0, t / max(0.20, self.travel_s))
                # Constant world speed looks faster in pixels as the ball nears
                # the camera (bottom of the image). Ease-in matches that.
                u_pix = u ** 1.35
                bx, by = self._lerp(self.start_xy, target, u_pix)
                px, py = self._lerp(self.PLAYER_HOME, target, u * 0.22)
                return bx, by, px, py
            if is_press:
                if t <= 0.70:
                    px, py = self._lerp(self.PLAYER_HOME, target, t / 0.70)
                else:
                    px, py = self._lerp(target, self.PLAYER_HOME, min(1.0, (t - 0.70) / 0.65))
                bx, by = px + 16, py + 10
                return bx, by, px, py
            origin = self.start_xy or self.BALL_HOME
            stepped = self._lerp(self.PLAYER_HOME, target, 0.22)
            if t <= 0.70:
                u = t / 0.70
                bx, by = self._lerp(origin, target, u)
                px, py = self._lerp(self.PLAYER_HOME, stepped, u)
            else:
                u = min(1.0, (t - 0.70) / 0.65)
                bx, by = self._lerp(target, origin, u)
                px, py = self._lerp(stepped, self.PLAYER_HOME, u)
            return bx, by, px, py

        if intended == "manual":
            bx, by = self.last_ball or self.start_xy or self.BALL_HOME
            px, py = self.PLAYER_HOME
            return bx, by, px, py

        if intended == "hip_out" and getattr(self, "_mode1_live", False):
            return self._mode1_hip_position(now)

        if intended == "hip_out":
            # Touch the goal, spend the HIP hold outside the zone (Wrong, same
            # screen), then come back and stay so the next try can finish Correct.
            n = int(getattr(self, "_sim_frame", 1) or 1)
            goal = self.target_xy
            outside = getattr(self, "hip_exit_xy", None) or (float(goal[0]), 12.0)
            origin = self.start_xy or self.BALL_HOME
            # Frame 6 is the touch. The next PASS_HIP_HOLD_FRAMES sit outside.
            back = 6 + int(PASS_HIP_HOLD_FRAMES)
            if n < 6:
                bx, by = self._lerp(origin, goal, (n / 6.0) * 0.55)
            elif n == 6 or n > back:
                bx, by = goal
            else:
                bx, by = outside
            px, py = self._lerp(self.PLAYER_HOME, goal, 0.15)
            return bx, by, px, py

        if intended in ("miss", "finish", "slow"):
            # Arrive in the goal area and stay. A slow ball still counts, but
            # it uses more of the shared clock. Mode 2 uses a shorter finish_travel_s.
            if intended == "slow":
                travel = 2.40
            else:
                try:
                    travel = float(getattr(self, "finish_travel_s", 0.70) or 0.70)
                except (TypeError, ValueError):
                    travel = 0.70
                travel = max(0.35, min(2.40, travel))
            u = min(1.0, t / travel)
            if is_press:
                px, py = self._lerp(self.PLAYER_HOME, target, u)
                bx, by = px + 16, py + 10
            else:
                bx, by = self._lerp(self.start_xy, target, u)
                px, py = self._lerp(self.PLAYER_HOME, target, u * 0.22)
            # After arrival, reverse along the approach so the pass watch sees a
            # heading change while the ball is still in the HIP zone.
            # Hold on the target briefly (wall-clock frames can skip), then bounce
            # far enough that approach→bounce still reads as a heading flip.
            if not is_press and t >= travel:
                dt = float(t) - float(travel)
                if dt < float(self.FINISH_BOUNCE_HOLD_S):
                    bx, by = float(target[0]), float(target[1])
                else:
                    bx, by = self._finish_bounce_xy(target)
            return bx, by, px, py

        if intended == "late":
            # One short control step (~44px), then freeze. Enough for the static
            # filter (>33px), without running across the pitch the way a late
            # player would not.
            u = min(1.0, t / 0.40)
            origin = self.late_start_xy
            hold = self.late_hold_xy
            if is_press:
                px, py = self._lerp(origin, hold, u)
                bx, by = px + 16, py + 10
            else:
                bx, by = self._lerp(origin, hold, u)
                px, py = self._lerp(self.PLAYER_HOME, hold, u * 0.08)
            return bx, by, px, py

        # wrong: move on the home side only — never cross the goal line
        u = min(1.0, t / 0.60)
        origin = self.start_xy
        if is_press:
            px, py = self._lerp(self.PLAYER_HOME, self.wrong_xy, u)
            bx, by = px + 16, py + 10
        else:
            bx, by = self._lerp(origin, self.wrong_xy, u)
            px, py = self._lerp(self.PLAYER_HOME, self.wrong_xy, u * 0.18)
        return bx, by, px, py

    def _goal_closeness(self, x, y):
        """0 at the send origin, 1 at the goal line, >1 past the line toward the camera."""
        origin = self.start_xy or goal_send_origin(self.screens)
        if self.line_p0 and self.line_p1:
            mx = (self.line_p0[0] + self.line_p1[0]) / 2.0
            my = (self.line_p0[1] + self.line_p1[1]) / 2.0
        else:
            mx, my = self.target_xy
        ox, oy = origin
        span = math.hypot(mx - ox, my - oy) or 1.0
        along = ((x - ox) * (mx - ox) + (y - oy) * (my - oy)) / (span * span)
        return max(0.0, min(1.45, along))

    def _shot_closeness(self, x, y):
        """0 at the shot origin, 1 at this action's target."""
        if self.action == "GOAL":
            return self._goal_closeness(x, y)
        origin = self.start_xy or self.BALL_HOME
        dest = self.target_xy or origin
        ox, oy = origin
        span = math.hypot(dest[0] - ox, dest[1] - oy) or 1.0
        along = ((x - ox) * (dest[0] - ox) + (y - oy) * (dest[1] - oy)) / (span * span)
        return max(0.0, min(1.15, along))

    def _physical_should_detect(self, closeness, speed, blur, x, y):
        """YOLO-style dropouts: fast + smeared balls are often missed."""
        if self.action == "TARGET" and (closeness >= 0.86 or closeness <= 0.12):
            return True
        if closeness < 0.14 or speed < 48.0:
            return True
        if x < 18 or y < 18 or x > SIM_FRAME_WIDTH - 18 or y > SIM_FRAME_HEIGHT - 18:
            return self._goal_rng.random() > 0.55
        p_miss = (
            0.08
            + 0.50 * min(1.0, blur / 22.0)
            + 0.22 * min(1.0, closeness) * min(1.0, speed / 380.0)
        )
        if self._miss_streak:
            p_miss = min(0.82, p_miss + 0.22)
        return self._goal_rng.random() > p_miss

    def set_manual_ball_xy(self, x, y):
        """Place the Mode 1 ball in SIM 1280×360 pixels."""
        bx, by = self._clip(float(x), float(y))
        self.last_ball = (bx, by)
        self.start_xy = (bx, by)

    def begin_mode1_return(self):
        """After the missed HIP hold, glide back to the goal instead of jumping."""
        if getattr(self, "intended", "") == "manual":
            return
        if getattr(self, "_mode1_phase", "") in ("return", "stay"):
            return
        self._mode1_phase = "return"
        self._mode1_phase_t = time.time()
        self._mode1_live = True

    def _mode1_short_of_goal(self, origin, goal, u):
        """Point along the pass, held outside the goal area."""
        u = max(0.0, min(1.0, float(u)))
        if not self.line_p0 or not self.line_p1:
            return self._lerp(origin, goal, u * 0.55)
        screen = self.screens[0] if self.screens else ""
        depth = arrival_depth_for(screen, self.action or "PASS") if screen else float(FINISH_DIST)

        def inside(pt):
            return in_goal_area(
                pt, self.line_p0, self.line_p1, depth, radius_x=18.0, radius_y=18.0
            )

        if not inside(self._lerp(origin, goal, u)):
            return self._lerp(origin, goal, u)
        lo, hi = 0.0, u
        for _ in range(10):
            mid = (lo + hi) * 0.5
            if inside(self._lerp(origin, goal, mid)):
                hi = mid
            else:
                lo = mid
        return self._lerp(origin, goal, lo)

    def _mode1_hip_position(self, now):
        """Slow-motion pass: long approach, brief exit, long return, then hold."""
        phase = getattr(self, "_mode1_phase", "approach")
        origin = self.start_xy or self.BALL_HOME
        goal = self.target_xy
        outside = getattr(self, "hip_exit_xy", None) or (float(goal[0]), 12.0)
        phase_t = getattr(self, "_mode1_phase_t", None)
        elapsed = now - (now if phase_t is None else float(phase_t))
        if phase == "approach":
            u = min(1.0, max(0.0, elapsed) / MODE1_APPROACH_S)
            # Glide up to the mouth and wait. The next phase is the one frame inside.
            bx, by = self._mode1_short_of_goal(origin, goal, u)
        elif phase == "touch":
            bx, by = goal
        elif phase == "out":
            bx, by = outside
        elif phase == "return":
            u = min(1.0, max(0.0, elapsed) / MODE1_RETURN_S)
            bx, by = self._lerp(outside, goal, u)
        else:
            bx, by = goal
        px, py = self._lerp(self.PLAYER_HOME, (bx, by), 0.18)
        return bx, by, px, py

    def _advance_mode1_hip(self, now):
        if not getattr(self, "_mode1_phase", None):
            self._mode1_phase = "approach"
            self._mode1_phase_t = now
        phase = self._mode1_phase
        phase_t = getattr(self, "_mode1_phase_t", None)
        elapsed = now - (now if phase_t is None else float(phase_t))
        if phase == "approach" and elapsed >= MODE1_APPROACH_S:
            self._mode1_phase = "touch"
            self._mode1_phase_t = now
        elif phase == "touch":
            self._mode1_phase = "out"
            self._mode1_out_left = PASS_HIP_HOLD_FRAMES
            self._mode1_phase_t = now
        elif phase == "out":
            self._mode1_out_left = int(getattr(self, "_mode1_out_left", PASS_HIP_HOLD_FRAMES) or 0) - 1
            if self._mode1_out_left <= 0:
                self._mode1_phase = "return"
                self._mode1_phase_t = now
        elif phase == "return" and elapsed >= MODE1_RETURN_S:
            self._mode1_phase = "stay"
            self._mode1_phase_t = now

    def step(self, frame_w, frame_h):
        if getattr(self, "parked", False):
            return [], [], (None, None)
        sx = frame_w / float(SIM_FRAME_WIDTH)
        sy = frame_h / float(SIM_FRAME_HEIGHT)
        now = time.time()
        t = now - self.start_ts if self.active else (now - self.late_start_ts if self.late_phase else 0.0)
        manual = bool(getattr(self, "always_fail", False) or self.intended == "manual")
        if self.active and self.intended == "hip_out" and not manual:
            self._mode1_live = True
            self._advance_mode1_hip(now)
        elif self.active and not manual:
            self._mode1_live = False
            self._sim_frame = int(getattr(self, "_sim_frame", 0) or 0) + 1
        else:
            self._mode1_live = False
        bx, by, px, py = self._ball_player_for_outcome(t, now)
        bx, by = self._clip(bx, by)
        px, py = self._clip(px, py)
        if self.last_step_ts <= 0:
            dt = 1.0 / TARGET_FPS
        else:
            dt = max(1e-3, min(0.20, now - self.last_step_ts))
        self.last_step_ts = now
        if self._prev_ball is not None:
            vx = (bx - self._prev_ball[0]) / dt
            vy = (by - self._prev_ball[1]) / dt
        else:
            vx, vy = 0.0, 0.0
        self._prev_ball = (bx, by)
        self.last_ball = (bx, by)
        self.last_player = (px, py)
        self.last_ball_vel = (vx, vy)

        closeness = 0.0
        radius = 9.0
        blur = 0.0
        detected = True
        if self._uses_physical_ball():
            closeness = self._shot_closeness(bx, by)
            if self.action == "GOAL":
                radius = 5.0 + 11.0 * min(1.0, closeness) + 3.0 * max(0.0, closeness - 1.0)
            else:
                radius = 6.0 + 6.0 * min(1.0, closeness)
            speed = math.hypot(vx, vy)
            blur = min(
                42.0,
                speed * (1.0 / 80.0) * (0.75 + 1.55 * min(1.0, closeness))
                + radius * 0.35 * min(1.0, speed / 220.0),
            )
            detected = (
                True
                if getattr(self, "always_correct", False)
                else self._physical_should_detect(closeness, speed, blur, bx, by)
            )
            self._miss_streak = 0 if detected else (self._miss_streak + 1)
        self.last_ball_radius = radius
        self.last_blur = blur
        self.last_detected = detected
        self.goal_closeness = closeness

        bx_s = int(bx * sx)
        by_s = int(by * sy)
        px_s = int(px * sx)
        py_s = int(py * sy)
        bw, bh = max(18, int(36 * sx)), max(50, int(88 * sy))
        x1 = max(0, px_s - bw // 2)
        y1 = max(0, py_s - bh)
        x2 = min(frame_w - 1, px_s + bw // 2)
        y2 = min(frame_h - 1, py_s + 6)
        hip = (float(px_s), float(max(0, py_s - int(28 * sy))))
        r_box = max(6, int(radius * min(sx, sy)))
        stretch = max(0, int(blur * 0.45 * min(sx, sy)))
        balls = []
        if detected:
            conf = 0.96 if not self._uses_physical_ball() else max(0.28, 0.94 - 0.035 * blur)
            balls.append({
                "center": [bx_s, by_s],
                "bbox": [bx_s - r_box - stretch, by_s - r_box, bx_s + r_box + stretch, by_s + r_box],
                "confidence": conf,
                "simulated": True,
            })
        players = []
        # Mode 2 walks a simulated player, and that hip track is the displacement.
        # Mode 1 has no player, so the hip stays empty.
        if getattr(self, "always_correct", False) or not (
            getattr(self, "always_fail", False) or self.intended == "manual"
        ):
            players = [{
                "center": [px_s, py_s - bh // 3],
                "bbox": [x1, y1, x2, y2],
                "confidence": 1.0,
                "simulated": True,
            }]
        return balls, players, hip if players else (None, None)

    def draw_on_frame(self, frame, balls, players):
        if getattr(self, "parked", False):
            return frame
        for player in players:
            x1, y1, x2, y2 = player["bbox"]
            overlay = frame.copy()
            cv2.rectangle(overlay, (x1, y1), (x2, y2), (40, 180, 80), -1)
            frame = cv2.addWeighted(overlay, 0.35, frame, 0.65, 0)
            cv2.ellipse(frame, ((x1 + x2) // 2, y1 + 16), (12, 14), 0, 0, 360, (20, 220, 90), -1)
        if self._uses_physical_ball():
            frame = self._draw_physical_ball(frame)
        else:
            for ball in balls:
                cx, cy = ball["center"]
                cv2.circle(frame, (cx, cy), 11, (0, 0, 0), -1)
                cv2.circle(frame, (cx, cy), 9, (255, 255, 255), -1)
                cv2.circle(frame, (cx, cy), 9, (0, 140, 255), 2)
        if self.action == "GOAL" and self.aim_name and (self.active or self.late_phase or self.hold_finish) and self.line_p0 and self.line_p1:
            dist, proj_t, _, _ = compute_projection(self.last_ball, self.line_p0, self.line_p1)
            screen = self.screens[0] if self.screens else "8"
            depth = arrival_depth_for(screen, "GOAL")
            now_in = in_goal_area(self.last_ball, self.line_p0, self.line_p1, depth)
            det = "DET" if self.last_detected else "MISS"
            label = (
                f"GOAL AIM {self.aim_name}  {self.intended.upper()}  dist={dist:.1f} "
                f"proj_t={proj_t:.2f} band={'IN' if now_in else 'OUT'} {det}"
            )
        elif self._uses_physical_ball() and (self.active or self.late_phase or self.hold_finish):
            det = "DET" if self.last_detected else "MISS"
            label = (
                f"ARENA SIM  {self.action} {self.intended.upper()}  r={self.last_ball_radius:.0f} "
                f"blur={self.last_blur:.0f} {det}"
            )
        elif self.intended == "manual" or getattr(self, "always_fail", False):
            grabbed = "HOLD" if getattr(self, "_mouse_grabbed", False) else "DRAG"
            label = f"MODE 1  hold left click to {grabbed.lower()} the ball"
        elif self.active or self.late_phase or self.hold_finish:
            if self.aim_name and self.line_p0 and self.line_p1:
                dist, proj_t, _, _ = compute_projection(self.last_ball, self.line_p0, self.line_p1)
                screen = self.screens[0] if self.screens else ""
                depth = arrival_depth_for(screen, self.action or "PASS") if screen else float(FINISH_DIST)
                now_in = in_goal_area(
                    self.last_ball, self.line_p0, self.line_p1, depth,
                    post_radius=post_radius_for(self.action or "PASS"),
                )
                label = (
                    f"ARENA SIM  {self.action} {self.aim_name}  {self.intended.upper()}  "
                    f"dist={dist:.0f} band={'IN' if now_in else 'OUT'}"
                )
            else:
                label = f"ARENA SIM  {self.intended.upper()}"
        else:
            label = "ARENA SIMULATION"
        cv2.putText(frame, label, (12, frame.shape[0] - 12),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.50, (0, 220, 255), 2)
        return frame

    def _draw_physical_ball(self, frame):
        """True ball with perspective size and a velocity smear, even on miss frames."""
        h, w = frame.shape[:2]
        sx = w / float(SIM_FRAME_WIDTH)
        sy = h / float(SIM_FRAME_HEIGHT)
        cx = int(self.last_ball[0] * sx)
        cy = int(self.last_ball[1] * sy)
        r = max(3, int(round(self.last_ball_radius * min(sx, sy))))
        vx, vy = self.last_ball_vel
        speed = math.hypot(vx, vy)
        blur = self.last_blur * min(sx, sy)
        overlay = frame.copy()
        if blur > 2.5 and speed > 8.0:
            ux, uy = vx / speed, vy / speed
            n = max(4, min(12, int(blur / 2.5)))
            for i in range(n, 0, -1):
                k = i / float(n)
                px = int(cx - ux * blur * k)
                py = int(cy - uy * blur * k)
                rr = max(2, int(r * (0.55 + 0.45 * (1.0 - k))))
                shade = int(40 + 90 * (1.0 - k))
                cv2.circle(overlay, (px, py), rr + 1, (0, 0, 0), -1)
                cv2.circle(overlay, (px, py), rr, (shade, shade, 255), -1)
            frame = cv2.addWeighted(overlay, 0.55, frame, 0.45, 0)
        alpha = 0.38 if not self.last_detected else 0.85
        core = frame.copy()
        cv2.circle(core, (cx, cy), r + 1, (0, 0, 0), -1)
        cv2.circle(core, (cx, cy), r, (255, 255, 255), -1)
        cv2.circle(core, (cx, cy), max(2, r - 2), (0, 140, 255), 2)
        frame = cv2.addWeighted(core, alpha, frame, 1.0 - alpha, 0)
        if not self.last_detected:
            cv2.putText(frame, "MISS", (cx + r + 6, cy - 4),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.42, (0, 180, 255), 1)
        if self.line_p0 and self.line_p1:
            tx, ty = self.target_xy
            cv2.drawMarker(frame, (int(tx * sx), int(ty * sy)), (0, 140, 255), cv2.MARKER_CROSS, 16, 2)
        return frame

class VideoSaver:
    def __init__(self):
        self.writer = None
        self._ffmpeg = None
        self.frame_count = 0
        self.is_recording = False
        self.output_path = None
        self._out_fps = SAVE_VIDEO_FPS
        self._out_size = (SAVE_VIDEO_WIDTH, SAVE_VIDEO_HEIGHT)

    def start(self, output_path, width=None, height=None, fps=None):
        """Write realtime_recording.mp4 directly (20 FPS H.264). No AVI."""
        import subprocess
        ensure_directory(os.path.dirname(output_path) or ".")
        out_w = int(width or SAVE_VIDEO_WIDTH)
        out_h = int(height or SAVE_VIDEO_HEIGHT)
        out_fps = float(fps if fps is not None else SAVE_VIDEO_FPS)
        self._out_size = (out_w, out_h)
        self._out_fps = out_fps
        final = output_path
        if not final.lower().endswith(".mp4"):
            final = os.path.splitext(final)[0] + ".mp4"
        self.output_path = final
        cmd = [
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "bgr24",
            "-s", f"{out_w}x{out_h}",
            "-r", str(int(out_fps)),
            "-i", "-",
            "-an",
            "-c:v", "libx264", "-preset", "ultrafast",
            "-pix_fmt", "yuv420p",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof",
            final,
        ]
        try:
            self._ffmpeg = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        except Exception as exc:
            print(f"ERROR: ffmpeg MP4 writer failed to start: {exc}")
            self._ffmpeg = None
            return False
        if self._ffmpeg.poll() is not None:
            print("ERROR: ffmpeg exited immediately; MP4 was not opened")
            self._ffmpeg = None
            return False
        self.is_recording = True
        self.frame_count = 0
        print(
            f"Session video save: {out_w}x{out_h} @ {out_fps:.0f} FPS "
            f"→ {final}"
        )
        return True

    def write_frame(self, frame):
        proc = self._ffmpeg
        if proc is None or proc.stdin is None or proc.poll() is not None or frame is None:
            return
        out_w, out_h = self._out_size
        h, w = frame.shape[:2]
        if (w, h) != (out_w, out_h):
            frame = cv2.resize(frame, (out_w, out_h), interpolation=cv2.INTER_AREA)
        try:
            proc.stdin.write(frame.tobytes())
            self.frame_count += 1
        except Exception as exc:
            print(f"MP4 write failed: {exc}")
            self.is_recording = False

    def stop(self):
        """Close ffmpeg stdin and wait so the MP4 is always playable on Stop/exit."""
        proc = self._ffmpeg
        self._ffmpeg = None
        self.writer = None
        self.is_recording = False
        if proc is None:
            return True
        try:
            if proc.stdin:
                try:
                    proc.stdin.flush()
                except Exception:
                    pass
                try:
                    proc.stdin.close()
                except Exception:
                    pass
        except Exception:
            pass
        try:
            # Give libx264 time to write the trailer after stdin closes.
            proc.wait(timeout=45)
        except Exception:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if self.output_path and os.path.isfile(self.output_path):
            size = 0
            try:
                size = os.path.getsize(self.output_path)
            except Exception:
                pass
            print(
                f"Session video MP4 saved ({self.frame_count} frames, "
                f"{size} bytes): {self.output_path}"
            )
        else:
            print("WARNING: Session video MP4 was not written")
        return True

def get_current_time_ms():
    now = datetime.now()
    return now.strftime("%H:%M:%S.") + f"{now.microsecond // 1000:03d}"

def add_offset_to_time(time_str, offset_seconds):
    try:
        parts = time_str.split(':')
        hours = int(parts[0])
        minutes = int(parts[1])
        secs_parts = parts[2].split('.')
        seconds = int(secs_parts[0])
        milliseconds = int(secs_parts[1]) if len(secs_parts) > 1 else 0
        total_seconds = hours * 3600 + minutes * 60 + seconds + milliseconds / 1000.0
        total_seconds += offset_seconds
        if total_seconds >= 86400:
            total_seconds -= 86400
        new_hours = int(total_seconds // 3600)
        new_minutes = int((total_seconds % 3600) // 60)
        new_seconds = total_seconds % 60
        new_ms = int((new_seconds - int(new_seconds)) * 1000)
        new_seconds_int = int(new_seconds)
        return f"{new_hours:02d}:{new_minutes:02d}:{new_seconds_int:02d}.{new_ms:03d}"
    except:
        return time_str

def detect_qr_in_roi(frame, roi):
    """Decode QR inside ROI.

    Disabled when CAMERA_QR_ENABLED is False (image-cue / teammate-flash mode).
    """
    if not CAMERA_QR_ENABLED:
        return "", None
    x1, y1, x2, y2 = roi
    h, w = frame.shape[:2]
    x1 = max(0, min(x1, w - 1))
    y1 = max(0, min(y1, h - 1))
    x2 = max(x1 + 1, min(x2, w))
    y2 = max(y1 + 1, min(y2, h))
    crop = frame[y1:y2, x1:x2]
    if crop.size == 0:
        return "", None

    ch, cw = crop.shape[:2]
    candidates = [crop]
    # Top band: screen QRs sit in the upper player chrome (fixes PASS/7 miss).
    for top_h in (300, 256, max(160, ch // 2)):
        if 40 < top_h < ch:
            candidates.append(crop[0:top_h, :])
    # Mild upscales help small / soft QRs on the right half.
    for scale in (1.5, 2.0):
        try:
            candidates.append(cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_LINEAR))
            top = min(300, ch)
            if top < ch:
                candidates.append(
                    cv2.resize(crop[0:top, :], None, fx=scale, fy=scale, interpolation=cv2.INTER_LINEAR)
                )
        except Exception:
            pass

    detector = cv2.QRCodeDetector()
    for img in candidates:
        try:
            data, bbox, _ = detector.detectAndDecode(img)
            if data and str(data).strip():
                if bbox is not None and len(bbox) > 0:
                    # Bbox is in candidate coords; only remap when 1:1 with crop
                    if img.shape[0] == ch and img.shape[1] == cw:
                        bbox = bbox.astype(int)
                        bbox[:, :, 0] += x1
                        bbox[:, :, 1] += y1
                    else:
                        bbox = None
                return str(data).strip(), bbox
            ok, datas, points, _ = detector.detectAndDecodeMulti(img)
            if ok and datas:
                for i, raw in enumerate(datas):
                    if raw and str(raw).strip():
                        bbox = None
                        if points is not None and i < len(points):
                            if img.shape[0] == ch and img.shape[1] == cw:
                                bbox = np.array([points[i]], dtype=int)
                                bbox[:, :, 0] += x1
                                bbox[:, :, 1] += y1
                        return str(raw).strip(), bbox
        except Exception:
            continue
    return "", None

def parse_qr_data(raw_data):
    action = ""
    screens = []
    keypoints = []

    if not raw_data:
        return action, screens, keypoints

    try:
        qr = json.loads(raw_data)
        action = str(qr.get("action", "")).strip()
        val = qr.get("screens_index", [])
        if isinstance(val, str):
            screens = [s.strip() for s in val.split(',') if s.strip()]
        elif isinstance(val, (list, tuple)):
            screens = [str(s).strip() for s in val if s is not None]

        kp_val = qr.get("keypoints", [])
        if isinstance(kp_val, list):
            keypoints = [str(k).strip() for k in kp_val if k]
        elif isinstance(kp_val, str):
            keypoints = [kp.strip() for kp in kp_val.split(',') if kp.strip()]

        if action:
            return action.upper(), screens, keypoints
    except Exception:
        pass

    patterns = [
        (r'"action"\s*:\s*"([^"]*)"', r'"screens_index"\s*:\s*\[([^\]]*)\]'),
        (r'action\s*[:=]\s*["\']?([^,"\'}\s]+)', r'screens_index\s*[:=]\s*["\']?([^,"\'}\s]+)'),
    ]

    for action_pattern, screens_pattern in patterns:
        if not action:
            m = re.search(action_pattern, raw_data, re.IGNORECASE)
            if m:
                action = m.group(1).strip().upper()
        if not screens:
            m = re.search(screens_pattern, raw_data, re.IGNORECASE)
            if m:
                content = m.group(1).strip('[]').strip('"\'')
                items = [item.strip().strip('"\'').strip() for item in content.split(',') if item.strip()]
                screens = [s for s in items if s]
        if action and screens:
            break

    if action and not screens:
        numbers = re.findall(r'\b([0-9]+)\b', raw_data)
        if numbers:
            screens = numbers

    if not action:
        m = re.match(
            r'^\s*([A-Za-z_]+)\s*[,:]\s*([0-9]+(?:\s*,\s*[0-9LRlr]+)*)\s*$',
            raw_data,
        )
        if m:
            action = m.group(1).strip().upper()
            screens = [s.strip() for s in re.split(r'\s*,\s*', m.group(2)) if s.strip()]

    return action.upper(), screens, keypoints

# ============================================================================
# PER-FIELD RUNTIME (Field A left / Field B right)
# ============================================================================

class FieldRuntime:
    """Independent QR session + recognition/results for one arena half."""

    def __init__(self, field_id):
        self.field_id = normalize_field(field_id) or "A"
        cfg = field_config(self.field_id)
        self.label = cfg.get("label", f"Field {self.field_id}")
        self.qr_roi = tuple(cfg.get("qr_roi") or qr_roi_for_field(self.field_id))
        self.polygon = list(cfg.get("polygon") or polygon_for_field(self.field_id))
        self.allowed_screens = set(cfg.get("screens") or screens_for_field(self.field_id))
        self.subdir_name = f"field_{self.field_id}"
        self.recording_subdir = None

        self.pending_start = None
        self.pending_start_time = 0
        self.pending_end = False
        self.pending_end_time = 0
        self.pending_end_time_str = ""

        self.session_active = False
        self.between_sessions_active = False
        self.current_action = None
        self.current_screens = []
        self.current_keypoints = []
        self.current_block_id = None
        self.active_goal_lines = {}
        self.session_start_timestamp = 0
        self.session_frame_count = 0
        self.session_fps_sum = 0
        # Image-cue: paint On-box frames at 30 FPS (1.0s On → 30 keypoint frames)
        self.keypoint_hold_frames = 0
        self.keypoint_frames_shown = 0
        self.keypoint_clear_armed = False
        self.keypoint_hold_until = 0.0
        # Frame-counted delays on the saved-video loop (not wall-clock side thread).
        self.kp_appear_frames_left = None  # countdown after cue ON
        self.kp_clear_frames_left = None   # countdown while holding (On frames)
        self._pending_cue_info = None      # action/screens/on_sec waiting to start
        self._frame_sync_cue_raw = None    # last cue raw that armed appear
        self.between_session_start_time = 0
        self.between_session_start_ts = 0.0
        self.between_session_end_time = ""

        self.session_data = []
        self.between_session_data = []
        self.qr_blocks = []
        self.current_qr_block = None
        self.block_counter = 0

        self.qr_state = {
            "last_raw_data": None,
            "last_detection_time": 0,
            "cooldown": QR_COOLDOWN,
            "detection_count": 0,
            "missing_since": None,
        }
        self.stats = {"sessions_completed": 0, "action_counts": {}, "results": []}
        self.all_player_positions = []
        self.pending_analysis = None
        self.analysis_timer = None
        self._recent_between_gap = None
        self._last_session_duration = None
        self._planned_on_sec = None
        self.analysis_started_at = 0
        self._paused_analysis_remaining = None
        self._cylinder_goal_seq = None

    def reset_for_recording(self, parent_dir):
        self.recording_subdir = os.path.join(parent_dir, self.subdir_name)
        ensure_directory(self.recording_subdir)
        self.session_data = []
        self.between_session_data = []
        self.qr_blocks = []
        self.block_counter = 0
        self.session_active = False
        self.between_sessions_active = False
        self.pending_start = None
        self.pending_end = False
        self.current_qr_block = None
        self.keypoint_hold_frames = 0
        self.keypoint_frames_shown = 0
        self.keypoint_clear_armed = False
        self.keypoint_hold_until = 0.0
        self.kp_appear_frames_left = None
        self.kp_clear_frames_left = None
        self._pending_cue_info = None
        self._frame_sync_cue_raw = None
        self.all_player_positions = []
        self.pending_analysis = None
        self.analysis_timer = None
        self._recent_between_gap = None
        self._last_session_duration = None
        self._planned_on_sec = None
        self.stats = {"sessions_completed": 0, "action_counts": {}, "results": []}
        self.qr_state = {
            "last_raw_data": None,
            "last_detection_time": 0,
            "cooldown": QR_COOLDOWN,
            "detection_count": 0,
            "missing_since": None,
        }
        self.start_between_sessions()

    def start_between_sessions(self):
        current_time = get_current_time_ms()
        self.between_sessions_active = True
        self.between_session_data = []
        self.between_session_start_time = current_time
        self.between_session_start_ts = time.time()
        self.between_session_end_time = ""

    def screens_belong(self, screens):
        allowed = {str(s) for s in (self.allowed_screens or [])}
        cabinets = {geometry_screen_id(s) for s in allowed}
        saw = False
        for raw in screens or []:
            text = str(raw).strip()
            if not text:
                continue
            saw = True
            if text in allowed or text.upper() in allowed:
                return True
            if geometry_screen_id(text) in cabinets:
                return True
            if simust_fields is not None:
                name = simust_fields.canonical_screen(text)
                if name and name in allowed:
                    return True
        return not saw


# ============================================================================
# SIMUST REALTIME CAMERA (with pose-based tracking + polygon drawing)
# ============================================================================

class SimustRealtimeCamera:
    def __init__(self):
        print("=" * 60)
        print("SIMUST REALTIME PLAYER - Dual Field A / Field B")
        print("=" * 60)
        print("Ball detection: BOTH halves (Camera 1 + Camera 8)")
        print("Player tracking: Pose-based hip point (Field A + Field B)")
        print("QR: Field A ROI left | Field B ROI right (3840x1080 grab)")
        print("REAL-TIME RESULTS ANALYSIS DISPLAYED (A left / B right)")
        print("=" * 60)

        fields = read_simulation_fields()
        self.simulation_fields = {"A": bool(fields.get("A")), "B": bool(fields.get("B"))}
        self.simulation_enabled = bool(self.simulation_fields["A"] or self.simulation_fields["B"])
        self.simulator_score_mode = read_simulator_score_mode()
        self.simulator_a = ArenaSimulator(field_id="A")
        self.simulator_b = ArenaSimulator(field_id="B")
        self.simulator = self.simulator_a  # back-compat alias
        self.simulators = {"A": self.simulator_a, "B": self.simulator_b}
        both_sim = bool(self.simulation_fields["A"] and self.simulation_fields["B"])
        self.tracker = DetectionTracker(require_models=not both_sim)
        self.visualization_fields = read_visualization_fields()
        self.visualization_enabled = bool(
            self.visualization_fields.get("A") or self.visualization_fields.get("B")
        )

        self.session_lock = threading.RLock()
        self._live_file_lock = threading.Lock()
        self.channels = {"A": FieldRuntime("A"), "B": FieldRuntime("B")}
        self.active_fields = set(("A", "B"))
        self._refresh_active_fields()
        self._sync_simulator_partner_mode()
        print(
            "Simulator score mode: "
            f"{self.simulator_score_mode} "
            f"({'fail unlock' if self.simulator_score_mode == SIM_SCORE_MODE_FAIL else 'always unlock'})"
        )

        # Back-compat aliases → Field A (legacy single-field call sites)
        ch_a = self.channels["A"]
        self.pending_start = None
        self.pending_start_time = 0
        self.pending_end = False
        self.pending_end_time = 0
        self.session_active = False
        self.between_sessions_active = False
        self.current_action = None
        self.current_screens = []
        self.current_keypoints = []
        self.current_block_id = None
        self.active_goal_lines = {}
        self.session_start_timestamp = 0
        self.session_frame_count = 0
        self.session_fps_sum = 0
        self.between_session_start_time = 0
        self.between_session_start_ts = 0.0
        self.between_session_end_time = ""
        self.session_data = []
        self.between_session_data = []
        self.qr_blocks = []
        self.current_qr_block = None
        self.qr_state = ch_a.qr_state
        self.stats = ch_a.stats
        self.block_counter = 0
        self.frame_counter = 0
        self.shared_action_index = 0  # keeps Field A / Field B action numbers aligned
        self._shared_cue_raw = None

        self.video_index = 1
        self.last_video_index = 1

        self.recording_dir = None
        self.video_saver = VideoSaver()
        self.video_started = False
        self.recording_active = False

        self.window_name = "SIMUST REALTIME - Camera Feed"
        self.window_created = False
        # OpenCV on Windows often reports WND_PROP_VISIBLE < 1 for a few pumps
        # after namedWindow — do not treat that as the user hitting X.
        self._viz_seen_visible = False
        self._viz_open_grace_until = 0.0

        lab = {}
        if simust_homography is not None:
            lab = getattr(simust_homography, "LAB_CAMERAS", None) or {}
        self.cameras = {name: {"address": url} for name, url in lab.items()}

        self.frame_buffers = {}
        self.frame_locks = {}
        self.frame_queues = {}
        self.camera_running = True

        for cam in self.cameras:
            self.frame_buffers[cam] = None
            self.frame_locks[cam] = threading.Lock()
            self.frame_queues[cam] = queue.Queue(maxsize=2)

        # Dual-monitor player surface: Field A then Field B (lab desktop often starts at x=1920)
        self.screen_monitor = {"left": 1920, "top": 0, "width": 3840, "height": 1080}
        self.qr_roi = QR_ROI_A
        self.qr_rois = {"A": QR_ROI_A, "B": QR_ROI_B}
        self.screen_capture_running = True

        self.all_player_positions = []

        self.pending_analysis = None
        self.analysis_timer = None
        self._recent_between_gap = None
        self._last_session_duration = None
        self.analysis_started_at = 0
        self.operator_paused = False
        self._pause_lock = threading.Lock()
        self._pause_started_at = 0
        self._paused_analysis_remaining = None

        ensure_directory(DEFAULT_RECORDINGS_DIR)

        signal.signal(signal.SIGINT, self.signal_handler)
        signal.signal(signal.SIGTERM, self.signal_handler)
        atexit.register(self.cleanup)

        print(f"Detection: {DETECTION_ENGINE_PATH} (TensorRT)")
        print(f"Pose model: {POSE_ENGINE_PATH if os.path.exists(POSE_ENGINE_PATH) else 'Not found – pose will be skipped'}")
        print(f"Detection Confidence: {DETECTION_CONF}")
        print(f"Recordings: {DEFAULT_RECORDINGS_DIR}")
        print(
            "Visualization: "
            f"A={'ON' if self.visualization_fields.get('A') else 'OFF'} "
            f"B={'ON' if self.visualization_fields.get('B') else 'OFF'}"
        )
        print(
            "Arena simulation: "
            f"A={'ON' if self.simulation_fields.get('A') else 'OFF'} "
            f"B={'ON' if self.simulation_fields.get('B') else 'OFF'}"
        )
        print(
            f"Action cues: {'image_action_cue.json only (camera QR OFF)' if not CAMERA_QR_ENABLED else 'camera QR + image cue'}"
        )
        on_sec, gap_sec = _read_teammate_on_gap()
        hold_frames = _on_hold_frames(on_sec)
        print(
            f"Keypoints: On={on_sec}s → {hold_frames} frames @ {IMAGE_CUE_FPS:.0f} FPS | "
            f"Gap={gap_sec}s | cue ON only → shift {IMAGE_CUE_EDGE_SHIFT_FRAMES}f "
            f"then hold {hold_frames}f and clear (cue OFF ignored)"
        )
        try:
            os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
            with open(os.path.join(SIMUST_PLAYER_DIRECTORY, "keypoint_timing.json"), "w", encoding="utf-8") as f:
                json.dump({
                    "teammate_on_sec": on_sec,
                    "teammate_gap_sec": gap_sec,
                    "on_hold_frames": hold_frames,
                    "start_frames": _start_offset_frames(),
                    "start_sec": _start_offset_seconds(),
                    "end_frames": _end_offset_frames(),
                    "end_sec": _end_offset_seconds(),
                    "cue_fps": IMAGE_CUE_FPS if not CAMERA_QR_ENABLED else TARGET_FPS,
                    "camera_qr": CAMERA_QR_ENABLED,
                    "ignore_teammate_paint": not CAMERA_QR_ENABLED,
                    "pid": os.getpid(),
                    "timestamp": time.time(),
                }, f, indent=2)
        except Exception as exc:
            print(f"Could not write keypoint_timing.json: {exc}")
        print("-" * 60)

    def signal_handler(self, signum, frame):
        print()
        print(f"Signal {signum} — saving session video before exit…")
        self.camera_running = False
        self.screen_capture_running = False
        try:
            self.cleanup()
        except Exception as exc:
            print(f"Cleanup after signal failed: {exc}")
        sys.exit(0)

    def _finalize_video_now(self, reason: str = "") -> None:
        """Always close the MP4 (and session files) as soon as Stop/exit is asked."""
        why = f" ({reason})" if reason else ""
        try:
            if self.recording_active:
                print(f"Finalizing realtime recording{why}…")
                self.stop_recording()
            elif getattr(self, "video_saver", None) is not None and self.video_saver.is_recording:
                print(f"Finalizing open MP4{why}…")
                self.video_saver.stop()
        except Exception as exc:
            print(f"Video finalize failed{why}: {exc}")
        try:
            if os.path.isfile(STOP_SAVE_FILE):
                os.remove(STOP_SAVE_FILE)
        except Exception:
            pass

    def _players_fields_path(self):
        return os.path.join(SIMUST_PLAYER_DIRECTORY, "players_fields.json")

    def _refresh_active_fields(self):
        """Load which fields have a selected player (A only / B only / both)."""
        try:
            active = load_active_fields(self._players_fields_path())
        except Exception:
            active = set(("A", "B"))
        if not active:
            active = set(("A", "B"))
        self.active_fields = set(active)
        return self.active_fields

    def _sync_active_fields_for_phase(self):
        """Re-read players_fields active list (Field A phase → Field B phase).

        Activates recording folders for newly live fields; ends sessions on fields
        that are no longer in the current phase.
        """
        prev = set(self.active_fields or ())
        active = set(self._refresh_active_fields())
        if active == prev:
            return
        print(f"[FIELDS] Phase active {sorted(prev)} → {sorted(active)}")
        now_ts = time.time()
        now_str = get_current_time_ms()
        with self.session_lock:
            for fid in sorted(prev - active):
                ch = self.channels.get(fid)
                if ch is None:
                    continue
                if ch.session_active:
                    self._end_session_locked(now_str, now_ts, ch)
                ch.pending_start = None
                ch.pending_end = False
                ch.active_goal_lines = {}
            for fid in sorted(active - prev):
                ch = self.channels.get(fid)
                if ch is None:
                    continue
                if self.recording_dir and not ch.recording_subdir:
                    ch.reset_for_recording(self.recording_dir)
                    print(f"[FIELDS] Activated recording for Field {fid}")
        self._sync_aliases_from_channel(
            self.channels.get("A" if "A" in active else ("B" if "B" in active else "A"))
        )
        self._sync_simulator_partner_mode()

    def _field_is_active(self, fid):
        return (normalize_field(fid) or fid) in self.active_fields

    def _field_is_simulated(self, fid):
        key = str(normalize_field(fid) or fid or "").upper()[:1]
        return bool((getattr(self, "simulation_fields", None) or {}).get(key))

    def _sync_simulator_partner_mode(self):
        """Apply admin simulator score mode to each simulated field.

        Mode 2: every finish is Correct (always unlock / level up).
        Mode 1: every finish is Miss (cannot reach unlock thresholds).
        """
        mode = int(getattr(self, "simulator_score_mode", SIM_SCORE_MODE_PASS) or SIM_SCORE_MODE_PASS)
        if mode not in (SIM_SCORE_MODE_FAIL, SIM_SCORE_MODE_PASS):
            mode = read_simulator_score_mode()
            self.simulator_score_mode = mode
        for fid, sim in (self.simulators or {}).items():
            if sim is None:
                continue
            simulated = self._field_is_simulated(fid)
            if not simulated:
                sim.always_correct = False
                sim.always_fail = False
                continue
            if mode == SIM_SCORE_MODE_FAIL:
                sim.always_correct = False
                sim.always_fail = True
            else:
                sim.always_correct = True
                sim.always_fail = False

    def _mask_inactive_half(self, frame):
        """Black out the unused half so saved/live video has no inactive-field content."""
        if frame is None:
            return frame
        active = set(self.active_fields) if self.active_fields else {"A", "B"}
        if active >= {"A", "B"}:
            return frame
        h, w = frame.shape[:2]
        mid = w // 2
        out = frame
        if "A" not in active:
            out = frame.copy()
            out[:, :mid] = 0
        if "B" not in active:
            if out is frame:
                out = frame.copy()
            out[:, mid:] = 0
        return out

    def start_new_recording(self):
        timestamp = get_timestamp()
        self.recording_dir = os.path.join(DEFAULT_RECORDINGS_DIR, f"realtime_{timestamp}")
        ensure_directory(self.recording_dir)

        self.frame_counter = 0
        self.video_index = 1
        self.last_video_index = 1
        self.recording_active = True
        self.video_started = False
        try:
            if os.path.isfile(STOP_SAVE_FILE):
                os.remove(STOP_SAVE_FILE)
        except Exception:
            pass
        self.tracker.total_balls_detected = 0
        self.tracker.total_players_detected = 0

        active = self._refresh_active_fields()
        for fid, ch in self.channels.items():
            if fid in active:
                ch.reset_for_recording(self.recording_dir)
            else:
                # Keep channel idle: no QR sessions, no results.json, no field_* folder.
                ch.recording_subdir = None
                ch.session_data = []
                ch.between_session_data = []
                ch.qr_blocks = []
                ch.block_counter = 0
                ch.session_active = False
                ch.between_sessions_active = False
                ch.pending_start = None
                ch.pending_end = False
                ch.current_qr_block = None
                ch.current_action = None
                ch.current_screens = []
                ch.current_keypoints = []
                ch.current_block_id = None
                ch.all_player_positions = []
                ch.pending_analysis = None
                ch.analysis_timer = None
                ch.stats = {"sessions_completed": 0, "action_counts": {}, "results": []}
                ch.qr_state = {
                    "last_raw_data": None,
                    "last_detection_time": 0,
                    "cooldown": QR_COOLDOWN,
                    "detection_count": 0,
                    "missing_since": None,
                }

        self.shared_action_index = 0
        self._shared_cue_raw = None
        # Keep top-level aliases pointing at Field A for legacy helpers
        primary = "A" if "A" in active else ("B" if "B" in active else "A")
        self._sync_aliases_from_channel(self.channels[primary])

        if simust_homography is not None:
            store = simust_homography.load_store()
            for cam in (simust_homography.LEFT_CAMERA, simust_homography.RIGHT_CAMERA):
                rec = simust_homography.public_camera_status(
                    cam, simust_homography.camera_record(store, cam)
                )
                print(f"Homography {cam}: {rec['status']}")

        print(f"Recording: {self.recording_dir}")
        print(f"  Active fields: {', '.join(sorted(active))}")
        for fid in ("A", "B"):
            ch = self.channels[fid]
            if fid in active:
                print(f"  Field {fid} → {ch.recording_subdir}")
            else:
                print(f"  Field {fid} → inactive (no player selected)")

    def _sync_aliases_from_channel(self, ch):
        if ch is None:
            return
        self.session_active = ch.session_active
        self.between_sessions_active = ch.between_sessions_active
        self.current_action = ch.current_action
        self.current_screens = ch.current_screens
        self.current_keypoints = ch.current_keypoints
        self.current_block_id = ch.current_block_id
        self.active_goal_lines = ch.active_goal_lines
        self.session_start_timestamp = ch.session_start_timestamp
        self.session_data = ch.session_data
        self.between_session_data = ch.between_session_data
        self.qr_blocks = ch.qr_blocks
        self.current_qr_block = ch.current_qr_block
        self.qr_state = ch.qr_state
        self.stats = ch.stats
        self.all_player_positions = ch.all_player_positions
        self.pending_analysis = ch.pending_analysis
        self.analysis_timer = ch.analysis_timer

    def start_between_sessions(self):
        for fid, ch in self.channels.items():
            if not self._field_is_active(fid):
                continue
            ch.start_between_sessions()
        primary = "A" if self._field_is_active("A") else "B"
        self._sync_aliases_from_channel(self.channels[primary])

    def save_between_sessions_block(self, ch=None):
        if ch is None:
            primary = "A" if self._field_is_active("A") else "B"
            ch = self.channels[primary]
        if not self._field_is_active(ch.field_id):
            return
        if not ch.between_session_data:
            return

        end_time = ch.between_session_end_time if ch.between_session_end_time else get_current_time_ms()

        block = {
            "action": "BETWEEN_SESSIONS",
            "screens": [],
            "field": ch.field_id,
            "start_time": ch.between_session_start_time,
            "end_time": end_time,
            "data": ch.between_session_data
        }
        ch.qr_blocks.append(block)
        try:
            start = datetime.strptime(block["start_time"], "%H:%M:%S.%f")
            end = datetime.strptime(end_time, "%H:%M:%S.%f")
            ch._recent_between_gap = max(0.0, (end - start).total_seconds())
        except Exception:
            n = len(block.get("data") or [])
            if n:
                ch._recent_between_gap = n / float(IMAGE_CUE_FPS)
        ch.between_session_data = []
        self.save_recognition_json(ch)
        print(f"  [{ch.label}] Between sessions: {len(block['data'])} frames ({block['start_time']} -> {block['end_time']})")

    def stop_recording(self):
        if not self.recording_active:
            return

        with self.session_lock:
            for ch in self.channels.values():
                self._flush_pending_analysis_locked(ch)

        now_str = get_current_time_ms()
        now_ts = time.time()
        for ch in self.channels.values():
            if ch.session_active:
                self._execute_end(now_str, now_ts, ch)

        for ch in self.channels.values():
            if ch.between_sessions_active and ch.between_session_data:
                self.save_between_sessions_block(ch)
                ch.between_sessions_active = False

        # Flush hips to disk before stamping distances so mid/final rings
        # never read a truncated recognition.json from an in-progress write.
        for ch in self.channels.values():
            self.save_recognition_json(ch)

        print("\n[DEBUG] Computing per-video hip distance per field...")
        for ch in self.channels.values():
            try:
                self._write_per_video_distances(ch)
            except Exception as e:
                print(f"[DEBUG] Error writing distances for {ch.label}: {e}")

        self.video_saver.stop()
        self._write_combined_results_index()
        self.recording_active = False
        self.video_started = False
        self.video_saver = VideoSaver()

    def _write_per_video_distances(self, ch=None):
        """Stamp total_distance on each result from hips of that video only."""
        if ch is None:
            ch = self.channels["A"]
        if simust_homography is None:
            return
        base = ch.recording_subdir or self.recording_dir
        results_json_path = os.path.join(base, "results.json")
        recognition_path = os.path.join(base, "recognition.json")
        if not os.path.exists(results_json_path) or not os.path.exists(recognition_path):
            return
        with open(results_json_path, "r", encoding="utf-8") as f:
            all_results = json.load(f)
        with open(recognition_path, "r", encoding="utf-8") as f:
            blocks = json.load(f)
        if not all_results:
            return
        by_video = compute_distances_by_video(blocks, all_results)
        for row in all_results:
            vid = int(row.get("video_index") or 1)
            row["total_distance"] = float(by_video.get(vid, 0.0))
            row["field"] = ch.field_id
        _atomic_replace_json(results_json_path, all_results)
        ch.stats["results"] = all_results
        for vid, metres in sorted(by_video.items()):
            print(f"[DEBUG] [{ch.label}] Video {vid} hip distance: {metres:.2f} m")

    def save_recognition_json(self, ch=None):
        if ch is None:
            # Save both active fields
            ok = True
            for channel in self.channels.values():
                if not self._field_is_active(channel.field_id):
                    continue
                if not channel.recording_subdir:
                    continue
                if not self.save_recognition_json(channel):
                    ok = False
            return ok

        if not self._field_is_active(ch.field_id) or not ch.recording_subdir:
            return False

        base = ch.recording_subdir
        if not base:
            return False

        json_path = os.path.join(base, "recognition.json")
        sorted_blocks = sorted(ch.qr_blocks, key=lambda x: x.get("start_time", ""))
        output_data = []
        for block in sorted_blocks:
            block_data = {
                "id": block.get("id", ""),
                "action": block.get("action", ""),
                "screens": block.get("screens", []),
                "field": block.get("field", ch.field_id),
                "start_time": block.get("start_time", ""),
                "end_time": block.get("end_time", ""),
                "data": block.get("data", [])
            }
            output_data.append(block_data)

        try:
            # Atomic replace so create-video-results never reads a truncated file
            # (empty recognition → Displacement shows "-" on the rings).
            _atomic_replace_json(json_path, output_data)
            # Keep root recognition.json current so smart player can find a report mid-session
            if self.recording_dir and ch.recording_subdir:
                try:
                    self._write_combined_results_index()
                except Exception:
                    pass
            return True
        except Exception as e:
            print(f"Error saving JSON ({ch.label}): {e}")
            return False

    def _write_combined_results_index(self):
        """Root-level index + merged recognition/results for legacy player/report paths."""
        if not self.recording_dir:
            return
        index = {
            "fields": {
                fid: {
                    "subdir": ch.subdir_name,
                    "results": list(ch.stats.get("results") or []),
                    "sessions_completed": ch.stats.get("sessions_completed", 0),
                }
                for fid, ch in self.channels.items()
            }
        }
        path = os.path.join(self.recording_dir, "fields_index.json")
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(index, f, indent=2, ensure_ascii=False)
        except Exception as e:
            print(f"Error writing fields_index.json: {e}")
        # recognition.json / results.json stay only under field_A and field_B

    def cleanup(self):
        if self.recording_active:
            self.stop_recording()
        self.destroy_window()

    def get_goal_lines(self, screens, action, keypoints):
        # Pick up Settings saves without restarting the camera process.
        reload_goal_line_calibration()
        lines = {}
        action_u = (action or "").upper()
        # Union screens + keypoints so area 7 still gets a mouth line when the
        # QR lists it only under keypoints (common for PRESS / goal markers).
        # Keep A1T / A1B ids intact so only that Top/Bottom paint lights.
        candidates = []
        for src in (screens or [], keypoints or []):
            for screen in src:
                raw = str(screen or "").strip().upper()
                body, suffix = _split_side_suffix(raw)
                if suffix in ("T", "B") and body:
                    nid = f"{body}{suffix}"
                else:
                    nid = display_screen_id(screen)
                if nid and nid not in candidates:
                    candidates.append(nid)
        # PRESS may use QR keypoints instead of the software line — but still
        # draw software lines for goal-mouth screens (1/7/8) so area 7 is visible.
        use_keypoints_only = action_u == "PRESS" and keypoints
        for screen_str in candidates:
            body, tb = _split_side_suffix(screen_str)
            geom = geometry_screen_id(screen_str)
            base = geom.rstrip("LR")
            side = geom[len(base):] if geom != base else ""
            if use_keypoints_only and base not in GOAL_MOUTH_SCREENS and geom not in GOAL_MOUTH_SCREENS:
                continue
            # Top/Bottom: keep the T/B key so paint_view(A1T) is used, not A1.
            if tb in ("T", "B"):
                if screen_str in GOAL_LINES:
                    lines[screen_str] = GOAL_LINES[screen_str]
                elif geom in GOAL_LINES:
                    lines[screen_str] = GOAL_LINES[geom]
                elif body in GOAL_LINES:
                    lines[screen_str] = GOAL_LINES[body]
                elif base in GOAL_LINES:
                    lines[screen_str] = GOAL_LINES[base]
                continue
            if geom in GOAL_LINES:
                lines[screen_str] = GOAL_LINES[geom]
            elif side and base in GOAL_LINES:
                # Prefer a calibrated side mouth; otherwise fall back to full mouth.
                lines[screen_str] = GOAL_LINES[base]
            elif base in GOAL_LINES:
                lines[screen_str] = GOAL_LINES[base]
        # GOAL / TARGET / PASS / COLOR always need software lines for listed screens
        if action_u in ("GOAL", "TARGET", "PASS", "COLOR"):
            for screen_str in candidates:
                body, tb = _split_side_suffix(screen_str)
                geom = geometry_screen_id(screen_str)
                base = geom.rstrip("LR")
                if screen_str in lines:
                    continue
                if tb in ("T", "B"):
                    if screen_str in GOAL_LINES:
                        lines[screen_str] = GOAL_LINES[screen_str]
                    elif geom in GOAL_LINES:
                        lines[screen_str] = GOAL_LINES[geom]
                    elif body in GOAL_LINES:
                        lines[screen_str] = GOAL_LINES[body]
                    elif base in GOAL_LINES:
                        lines[screen_str] = GOAL_LINES[base]
                elif geom in GOAL_LINES:
                    lines[screen_str] = GOAL_LINES[geom]
                elif base in GOAL_LINES:
                    lines[screen_str] = GOAL_LINES[base]
        # Always expose mouth geometry when any mouth id is present
        for screen_str in candidates:
            body, tb = _split_side_suffix(screen_str)
            if tb in ("T", "B"):
                continue  # never replace T/B paint keys with bare mouth lines
            geom = geometry_screen_id(screen_str)
            base = geom.rstrip("LR")
            if base in GOAL_MOUTH_SCREENS and base in GOAL_LINES:
                lines[screen_str] = GOAL_LINES[base]
        return lines

    def _peer_channel(self, ch):
        other = "B" if ch.field_id == "A" else "A"
        if not self._field_is_active(other):
            return None
        return self.channels.get(other)

    def _parse_block_num(self, block_id):
        try:
            return int(str(block_id or "").lstrip("SsCc") or 0)
        except (TypeError, ValueError):
            return 0

    def _field_completed_block(self, ch, block_id):
        """True if this field already finished (or is playing) this action id."""
        if not block_id:
            return False
        if ch.current_block_id == block_id and (ch.session_active or ch.pending_start):
            return True
        for block in ch.qr_blocks or []:
            if block.get("id") == block_id:
                return True
        return False

    def _sessions_paired(self, ch, peer):
        """True when A/B are the same physical action (same id or started together)."""
        if not ch or not peer:
            return False
        if not (ch.session_active and peer.session_active):
            # Pending end / active peer still counts while ending
            if not (ch.session_active or peer.session_active):
                return False
        if (
            ch.current_block_id
            and peer.current_block_id
            and ch.current_block_id == peer.current_block_id
        ):
            return True
        a_ts = getattr(ch, "session_start_timestamp", None)
        b_ts = getattr(peer, "session_start_timestamp", None)
        if a_ts and b_ts and abs(float(a_ts) - float(b_ts)) <= (QR_PAIR_WINDOW_SEC + 1.0):
            return True
        return False

    def _peer_join_info(self, ch, current_timestamp):
        """If peer already owns this action, return join clocks so we do not bump S{n}.

        Join is only for a late ROI decode of the *same* action — never to re-enter a
        block this field already finished (that caused Field A duplicate S1/S3/S5 and
        Field B missing even sessions on SF-60N).
        """
        peer = self._peer_channel(ch)
        if not peer:
            return None
        # New QR while we are still in a session means "next action", not join.
        if ch.session_active or ch.pending_start:
            return None
        if peer.pending_end:
            return None
        window = QR_PAIR_WINDOW_SEC + _start_offset_seconds() + 0.5
        if peer.pending_start:
            block_id = peer.pending_start.get("block_id")
            if self._field_completed_block(ch, block_id):
                return None
            det = float(peer.pending_start.get("detected_timestamp") or peer.pending_start_time or 0)
            if current_timestamp - det <= window:
                return {
                    "block_id": block_id,
                    "pending_start_time": float(peer.pending_start_time),
                    "offset_start_time_str": peer.pending_start.get("offset_start_time_str"),
                    "paired_session_start": float(peer.pending_start_time),
                    "detected_timestamp": det,
                }
        if peer.session_active and peer.session_start_timestamp:
            block_id = peer.current_block_id
            if self._field_completed_block(ch, block_id):
                return None
            age = current_timestamp - float(peer.session_start_timestamp)
            if age <= window:
                return {
                    "block_id": block_id,
                    "pending_start_time": float(peer.session_start_timestamp),
                    "offset_start_time_str": (peer.current_qr_block or {}).get("start_time"),
                    "paired_session_start": float(peer.session_start_timestamp),
                    "detected_timestamp": float(peer.session_start_timestamp) - _start_offset_seconds(),
                }
        return None

    def _end_paired_sessions_now(self, current_time_str, current_timestamp, ch):
        """End this field and the peer if they share the same action id."""
        if not ch or not ch.session_active:
            return
        block_id = ch.current_block_id
        peer = self._peer_channel(ch)
        self._end_session_locked(current_time_str, current_timestamp, ch)
        if (
            peer
            and peer.session_active
            and block_id
            and peer.current_block_id == block_id
        ):
            peer.pending_end = False
            self._end_session_locked(current_time_str, current_timestamp, peer)

    def _align_pending_start_to_peer(self, ch, peer):
        """Make late Field share the earlier peer's start clock / block id."""
        if not ch.pending_start or not peer:
            return
        peer_pending = peer.pending_start
        if peer_pending:
            t = min(float(ch.pending_start_time), float(peer.pending_start_time))
            ch.pending_start_time = t
            peer.pending_start_time = t
            # Prefer the earlier detection's offset string
            if float(peer_pending.get("detected_timestamp") or 0) <= float(
                ch.pending_start.get("detected_timestamp") or 0
            ):
                ch.pending_start["offset_start_time_str"] = peer_pending.get(
                    "offset_start_time_str", ch.pending_start.get("offset_start_time_str")
                )
                ch.pending_start["block_id"] = peer_pending.get("block_id", ch.pending_start.get("block_id"))
                ch.current_block_id = ch.pending_start["block_id"]
                ch.block_counter = self._parse_block_num(ch.pending_start["block_id"])
            else:
                peer_pending["offset_start_time_str"] = ch.pending_start.get(
                    "offset_start_time_str", peer_pending.get("offset_start_time_str")
                )
                peer_pending["block_id"] = ch.pending_start.get("block_id", peer_pending.get("block_id"))
                peer.block_counter = self._parse_block_num(peer_pending["block_id"])
            return
        if peer.session_active and peer.session_start_timestamp:
            # Peer already running — join immediately on peer's clock
            ch.pending_start_time = float(peer.session_start_timestamp)
            ch.pending_start["paired_session_start"] = float(peer.session_start_timestamp)
            ch.pending_start["offset_start_time_str"] = (
                (peer.current_qr_block or {}).get("start_time")
                or ch.pending_start.get("offset_start_time_str")
            )
            if peer.current_block_id:
                ch.pending_start["block_id"] = peer.current_block_id
                ch.block_counter = self._parse_block_num(peer.current_block_id)

    def schedule_session_start(self, action, screens, keypoints, block_id, detected_time_str, detected_timestamp, ch,
                               paired_session_start=None, paired_offset_str=None, on_sec=None, efficiency_max_sec=None,
                               finish_balls=False, budget_elapsed_sec=None, budget_total_sec=None,
                               action_in_set=None, actions_in_set=None, test_num=None,
                               combined_field=False, aep_dual_pass=None, ap_action=None):
        offset_start_time_str = paired_offset_str or add_offset_to_time(detected_time_str, _start_offset_seconds())
        with self.session_lock:
            ch.pending_start = {
                "action": action.upper(),
                "screens": screens,
                "keypoints": keypoints,
                "block_id": block_id,
                "goal_lines": self.get_goal_lines(screens, action, keypoints),
                "offset_start_time_str": offset_start_time_str,
                "detected_timestamp": detected_timestamp,
                "field": ch.field_id,
            }
            if combined_field:
                ch.pending_start["combined_field"] = True
            if aep_dual_pass is not None or ap_action is not None:
                dual = bool(
                    aep_dual_pass if aep_dual_pass is not None else ap_action
                )
                ch.pending_start["aep_dual_pass"] = dual
                ch.pending_start["ap_action"] = dual
            if on_sec is not None:
                try:
                    cap = 3600.0 if finish_balls else 60.0
                    ch.pending_start["on_sec"] = max(0.1, min(cap, float(on_sec)))
                except (TypeError, ValueError):
                    pass
            if efficiency_max_sec is not None:
                try:
                    ch.pending_start["efficiency_max_sec"] = max(0.1, float(efficiency_max_sec))
                except (TypeError, ValueError):
                    pass
            if finish_balls:
                ch.pending_start["finish_balls"] = True
            if budget_elapsed_sec is not None:
                try:
                    ch.pending_start["budget_elapsed_sec"] = max(0.0, float(budget_elapsed_sec))
                except (TypeError, ValueError):
                    pass
            if budget_total_sec is not None:
                try:
                    ch.pending_start["budget_total_sec"] = max(0.0, float(budget_total_sec))
                except (TypeError, ValueError):
                    pass
            if action_in_set is not None:
                try:
                    ch.pending_start["action_in_set"] = int(action_in_set)
                except (TypeError, ValueError):
                    pass
            if actions_in_set is not None:
                try:
                    ch.pending_start["actions_in_set"] = int(actions_in_set)
                except (TypeError, ValueError):
                    pass
            if test_num is not None:
                try:
                    ch.pending_start["test_num"] = int(test_num)
                except (TypeError, ValueError):
                    pass
            if paired_session_start is not None:
                ch.pending_start["paired_session_start"] = float(paired_session_start)
                # Start as soon as check_pending runs (catch-up)
                ch.pending_start_time = float(paired_session_start)
            else:
                ch.pending_start_time = detected_timestamp + _start_offset_seconds()
            peer = self._peer_channel(ch)
            if peer is not None:
                self._align_pending_start_to_peer(ch, peer)

    def schedule_session_end(self, current_time_str, current_timestamp, ch):
        if ch.session_active:
            end_off = _end_offset_seconds()
            end_frames = _end_offset_frames()
            offset_end_time_str = add_offset_to_time(current_time_str, end_off)
            with self.session_lock:
                ch.pending_end = True
                ch.pending_end_time = current_timestamp + end_off
                ch.pending_end_time_str = offset_end_time_str
                print(
                    f"[{ch.label}] END scheduled in {end_frames} frames "
                    f"({end_off:.2f}s) → keypoints clear at {offset_end_time_str}"
                )
                peer = self._peer_channel(ch)
                if peer is None or not peer.session_active:
                    return
                # Keep A/B endings locked for the same physical action
                paired = self._sessions_paired(ch, peer)
                peer_qr_gone = peer.qr_state.get("missing_since") is not None
                if paired or peer_qr_gone or peer.pending_end:
                    if peer.pending_end:
                        t = min(float(ch.pending_end_time), float(peer.pending_end_time))
                        ch.pending_end_time = t
                        peer.pending_end_time = t
                    else:
                        peer.pending_end = True
                        peer.pending_end_time = ch.pending_end_time
                        peer.pending_end_time_str = offset_end_time_str

    def _sync_peer_pending_clocks_locked(self):
        """Caller holds session_lock. Align pending start/end times across A/B."""
        a, b = self.channels.get("A"), self.channels.get("B")
        if not a or not b:
            return
        if a.pending_start and b.pending_start:
            t = min(float(a.pending_start_time), float(b.pending_start_time))
            a.pending_start_time = t
            b.pending_start_time = t
            # Same block id / start string from earlier detection
            a_det = float(a.pending_start.get("detected_timestamp") or 0)
            b_det = float(b.pending_start.get("detected_timestamp") or 0)
            early, late = (a, b) if a_det <= b_det else (b, a)
            late.pending_start["offset_start_time_str"] = early.pending_start.get(
                "offset_start_time_str", late.pending_start.get("offset_start_time_str")
            )
            late.pending_start["block_id"] = early.pending_start.get(
                "block_id", late.pending_start.get("block_id")
            )
            late.block_counter = self._parse_block_num(late.pending_start["block_id"])
        if a.pending_end and b.pending_end:
            t = min(float(a.pending_end_time), float(b.pending_end_time))
            a.pending_end_time = t
            b.pending_end_time = t

    def check_pending(self, current_timestamp, current_time_str):
        with self.session_lock:
            self._sync_peer_pending_clocks_locked()
            # Image-cue: clear is driven by _tick_image_cue_frame_sync (saved-frame
            # clock). Wall-clock pending_end would cut KP ~14f early / cancel lag.
            ending = []
            if CAMERA_QR_ENABLED:
                for ch in self.channels.values():
                    if not self._field_is_active(ch.field_id):
                        continue
                    if ch.pending_end and current_timestamp >= ch.pending_end_time:
                        ending.append(ch)
            if ending:
                end_ids = {ch.field_id for ch in ending}
                for ch in list(ending):
                    peer = self._peer_channel(ch)
                    if (
                        peer
                        and peer.session_active
                        and peer.field_id not in end_ids
                        and (peer.pending_end or self._sessions_paired(ch, peer))
                    ):
                        peer.pending_end = True
                        peer.pending_end_time = min(
                            float(getattr(peer, "pending_end_time", current_timestamp) or current_timestamp),
                            float(ch.pending_end_time),
                        )
                        ending.append(peer)
                        end_ids.add(peer.field_id)
                for ch in ending:
                    if ch.session_active:
                        self._end_session_locked(current_time_str, current_timestamp, ch)
                    ch.pending_end = False
            for ch in self.channels.values():
                if not self._field_is_active(ch.field_id):
                    continue
                if ch.pending_start and current_timestamp >= ch.pending_start_time:
                    self._execute_start(current_timestamp, ch)
                    ch.pending_start = None

    def _blocks_for_late_analysis(self, ch):
        """Rebuild block list at analysis time so post-QR (late) frames are included."""
        combined = list(ch.qr_blocks)
        if ch.between_session_data:
            combined.append({
                "id": "BETWEEN",
                "action": "BETWEEN_SESSIONS",
                "screens": [],
                "field": ch.field_id,
                "start_time": ch.between_session_start_time,
                "end_time": get_current_time_ms(),
                "data": list(ch.between_session_data),
            })
        return combined

    def _perform_late_analysis(self, field_id="A"):
        """Delayed analysis (timer thread). Acquires session_lock."""
        with self.session_lock:
            ch = self.channels.get(field_id) or self.channels["A"]
            self._perform_late_analysis_locked(ch)

    def _perform_late_analysis_locked(self, ch=None):
        """Compute one pending result. Caller must hold session_lock."""
        if ch is None:
            ch = self.channels["A"]
        if ch.pending_analysis is None:
            return
        if not self._field_is_active(ch.field_id) or not ch.recording_subdir:
            ch.pending_analysis = None
            ch.analysis_timer = None
            return

        action_data = ch.pending_analysis['action_data']
        action_type = ch.pending_analysis['action_type']
        video_index = ch.pending_analysis['video_index']
        block_id = ch.pending_analysis['block_id']
        screens = ch.pending_analysis['screens']

        combined_blocks = self._blocks_for_late_analysis(ch)
        action_index = 0
        for i, block in enumerate(combined_blocks):
            if block.get("id") == block_id:
                action_index = i
                break

        analysis_result = analyze_action_with_context(
            action_data,
            GOAL_LINES,
            action_type,
            combined_blocks,
            action_index
        )

        result_entry = {
            'id': block_id,
            'action': action_type,
            'screens': screens,
            'field': ch.field_id,
            'result': analysis_result['Result'],
            'winning_screen': analysis_result['Winning Screen'],
            'min_dist': analysis_result['Min Distance (px)'],
            'movement': analysis_result['Movement (px)'],
            'direction': analysis_result['Direction'],
            'aep': analysis_result.get('AEP', 'N/A'),
            'session_duration': analysis_result['Session Duration (s)'],
            'video_index': video_index,
            'finishing_time': analysis_result.get('Time of Min (s)', 0.0),
            'total_distance': 0.0,
            'ae': analysis_result.get('AE', 0.0),
            'video_start_sec': (action_data or {}).get('video_start_sec'),
        }
        sim = (getattr(self, "simulators", None) or {}).get(ch.field_id)
        mode2_sim = bool(sim is not None and getattr(sim, "always_correct", False))
        qr_block = getattr(ch, "current_qr_block", None) or {}
        # Carry AP dual-goal flag so results rings only count ~40% AP actions.
        # Also recover from two cue screens / win-on-other-half when the playlist
        # flag was dropped on the Mode 2 path (Activated C1 AP showed L0/R0).
        _dual_flag = (action_data or {}).get("aep_dual_pass")
        if _dual_flag is None:
            _dual_flag = (action_data or {}).get("ap_action")
        if _dual_flag is None:
            _dual_flag = qr_block.get("aep_dual_pass") if isinstance(qr_block, dict) else None
        if _dual_flag is None:
            _dual_flag = (ch.pending_analysis or {}).get("aep_dual_pass")
        _screen_list = list(screens or [])
        _win_early = str(analysis_result.get("Winning Screen") or "").strip()
        if _dual_flag is True or (
            len(_screen_list) == 2
        ) or (
            _win_early
            and _win_early.upper() not in ("", "N/A", "-", "NONE")
            and len(_screen_list) == 1
            and str(_screen_list[0]).strip().upper() != _win_early.upper()
        ):
            result_entry["aep_dual_pass"] = True
            result_entry["ap_action"] = True
        elif _dual_flag is False:
            result_entry["aep_dual_pass"] = False
            result_entry["ap_action"] = False
        # Stamp playlist length so results rings cannot treat a short file as 100%.
        try:
            actions_in_set = int(
                (action_data or {}).get("actions_in_set")
                or qr_block.get("actions_in_set")
                or (ch.pending_analysis or {}).get("actions_in_set")
                or 0
            )
        except (TypeError, ValueError):
            actions_in_set = 0
        if actions_in_set > 0:
            result_entry["actions_in_set"] = actions_in_set
        if (
            bool((action_data or {}).get("combined_field"))
            or bool(qr_block.get("combined_field"))
            or bool((ch.pending_analysis or {}).get("combined_field"))
        ):
            result_entry["combined_field"] = True
        finish_balls = bool(
            analysis_result.get("finish_balls")
            or (action_data or {}).get("finish_balls")
            or qr_block.get("finish_balls")
            or mode2_sim
        )
        if finish_balls:
            elapsed_known = False
            elapsed = 0.0
            for raw_elapsed in (
                analysis_result.get("budget_elapsed_sec"),
                (action_data or {}).get("budget_elapsed_sec"),
                qr_block.get("budget_elapsed_sec"),
            ):
                if raw_elapsed is None or raw_elapsed == "":
                    continue
                try:
                    elapsed = float(raw_elapsed)
                    elapsed_known = True
                    break
                except (TypeError, ValueError):
                    continue
            total = 0.0
            for raw in (
                analysis_result.get("budget_total_sec"),
                (action_data or {}).get("budget_total_sec"),
                qr_block.get("budget_total_sec"),
                analysis_result.get("efficiency_max_sec"),
                (action_data or {}).get("efficiency_max_sec"),
                qr_block.get("efficiency_max_sec"),
            ):
                try:
                    cand = float(raw or 0)
                except (TypeError, ValueError):
                    cand = 0.0
                if cand > total:
                    total = cand
            if total <= 0 and mode2_sim:
                # Entry/Activated default: 6 actions × 3.0s On.
                try:
                    n_act = int(
                        (action_data or {}).get("actions_in_set")
                        or qr_block.get("actions_in_set")
                        or 6
                    )
                except (TypeError, ValueError):
                    n_act = 6
                total = float(max(1, n_act)) * 3.0
            arrive = None
            try:
                raw_arrive = result_entry.get("finishing_time")
                if raw_arrive not in (None, "", "-", "0", 0):
                    arrive = float(raw_arrive)
            except (TypeError, ValueError):
                arrive = None
            # Cue ON is 17 frames before the session clock. The shared
            # stopwatch starts at the first screen, so add that delay once.
            shift = 17.0 / 20.0
            if mode2_sim:
                # Mode 2: Correct + ideal clock for unlock AE only.
                # balls_clock_sec must be real shared-clock time (last ball in
                # goal) so Execution Time is not stuck at action×0.4 / budget
                # (e.g. always 2.40s / 60.00s on S3).
                result_entry["result"] = "Correct"
                # Analysis often leaves winning_screen=N/A when the sampled
                # track misses the mouth — Mode 2 still finishes on the aimed
                # goal (sim screens[0] / first cue screen). Without this AP/FAP
                # stay at 0% on Activated Players.
                win = str(result_entry.get("winning_screen") or "").strip()
                # First cylinder hit is the AP choice — prefer it over a
                # retargeted sim screens[0] after the dual pair was trimmed.
                cylinder_win = str(
                    (action_data or {}).get("cylinder_screen") or ""
                ).strip()
                if cylinder_win and cylinder_win.upper() not in ("", "N/A", "-", "NONE"):
                    result_entry["winning_screen"] = cylinder_win
                    win = cylinder_win
                elif win.upper() in ("", "N/A", "-", "NONE"):
                    aimed = None
                    try:
                        sim_screens = list(getattr(sim, "screens", None) or [])
                        if sim_screens:
                            aimed = sim_screens[0]
                    except Exception:
                        aimed = None
                    cue_screens = list(result_entry.get("screens") or screens or [])
                    result_entry["winning_screen"] = str(
                        aimed or (cue_screens[0] if cue_screens else "N/A")
                    )
                try:
                    result_entry["aep"] = get_aep_orientation(
                        list(result_entry.get("screens") or screens or []),
                        result_entry.get("winning_screen"),
                    )
                except Exception:
                    pass
                if arrive is None:
                    arrive = float(getattr(sim, "finish_travel_s", 0.40) or 0.40)
                ideal_clock = mode2_finish_balls_clock_sec(
                    action_data=action_data,
                    qr_block=qr_block,
                    elapsed_sec=elapsed,
                    arrive_sec=arrive,
                    travel_sec=getattr(sim, "finish_travel_s", 0.40),
                )
                result_entry["movement"] = 100.0
                if total > 0:
                    aet_pct = max(
                        0.0,
                        min(100.0, (1.0 - (float(ideal_clock) / float(total))) * 100.0),
                    )
                else:
                    aet_pct = 85.0
                result_entry["ae"] = mode2_pass_finish_ae(aet_pct, 100.0)
                result_entry["mode2_sim"] = True
                result_entry["finishing_time"] = float(
                    getattr(sim, "finish_travel_s", 0.40) or 0.40
                )
                if elapsed_known or elapsed > 0.05:
                    # Stamp the answer clock at the goal. Do not add the camera
                    # shift: that delay is outside the answer screens.
                    clock = finish_balls_answer_clock_sec(elapsed, arrive)
                else:
                    clock = float(ideal_clock)
            elif str(result_entry.get("result") or "") == "Correct" and arrive is not None:
                clock = finish_balls_answer_clock_sec(elapsed, arrive)
            else:
                clock = total if total > 0 else elapsed
            if total > 0 and clock > total:
                clock = float(total)
            result_entry["finish_balls"] = True
            result_entry["balls_budget_sec"] = total
            result_entry["balls_clock_sec"] = clock

        ch.stats['results'].append(result_entry)
        # A pass that has not yet stayed in the HIP zone must not move the screen.
        if self._pass_hip_watch_accepted(
            action_type, result_entry.get("winning_screen"), action_data
        ):
            self._publish_live_result(
                ch.field_id,
                result_entry.get("result"),
                result_entry.get("screens"),
                result_entry.get("winning_screen"),
                result_entry.get("id"),
                seq=(ch.pending_analysis or {}).get("seq"),
            )
        session_folder = ch.recording_subdir
        try:
            payload = {
                'session_folder': session_folder,
                'action_result': result_entry
            }
            requests.post('http://127.0.0.1:8000/save-results-to-json', json=payload, timeout=1)
        except Exception as e:
            print(f"Failed to save result to results.json: {e}")

        print(
            f"  [{ch.label}] RESULT {block_id} {action_type}: {result_entry['result']} "
            f"(video {video_index}, dur={result_entry['session_duration']})"
        )
        ch.pending_analysis = None
        ch.analysis_timer = None
        ch._recent_between_gap = None
        ch._last_session_duration = None
        self._write_analysis_status()

    def _schedule_live_display(self, ch):
        """Score the action in the background so the gap mark is already written."""
        if ch is None or not self._field_is_active(ch.field_id):
            return
        if getattr(ch, "_live_display_busy", False):
            return
        now = time.time()
        if now - float(getattr(ch, "_live_display_at", 0) or 0) < 0.12:
            return
        if ch.session_active and ch.current_qr_block is not None:
            block = ch.current_qr_block
            action_type = ch.current_action
            screens = list(ch.current_screens or [])
            block_id = ch.current_block_id
            seq = int(getattr(ch, "_display_seq", 0) or 0)
            between = []
            between_start = None
        elif ch.pending_analysis is not None:
            block = ch.pending_analysis.get("action_data")
            action_type = ch.pending_analysis.get("action_type")
            screens = list(ch.pending_analysis.get("screens") or [])
            block_id = ch.pending_analysis.get("block_id")
            seq = int(ch.pending_analysis.get("seq") or 0)
            between = list(ch.between_session_data or [])
            between_start = ch.between_session_start_time
        else:
            return
        if not isinstance(block, dict) or not action_type or not block_id:
            return
        data_copy = list(block.get("data") or [])
        if len(data_copy) < 2:
            return
        snap = dict(block)
        snap["data"] = data_copy
        if not snap.get("end_time"):
            snap["end_time"] = get_current_time_ms()
        ch._live_display_busy = True
        ch._live_display_at = now
        threading.Thread(
            target=self._run_live_display,
            args=(ch.field_id, snap, action_type, screens, block_id, between, between_start, seq),
            daemon=True,
        ).start()

    def _run_live_display(self, field_id, snap, action_type, screens, block_id, between, between_start, seq):
        """Write the current finish without waiting for the post-gap analysis timer."""
        try:
            blocks = [snap]
            if between:
                blocks.append({
                    "id": "BETWEEN",
                    "action": "BETWEEN_SESSIONS",
                    "screens": [],
                    "field": field_id,
                    "start_time": between_start or get_current_time_ms(),
                    "data": between,
                })
            preview = analyze_action_with_context(
                snap, GOAL_LINES, action_type, blocks, 0
            )
            # A ball still on the way is not a wrong finish. Wrong is published
            # only when the session track has actually ended.
            # Pass mouths advance only after the live HIP watch says Correct.
            # This background pass must not switch a real-test screen on its own.
            if str(preview.get("Result") or "").strip().lower() == "wrong":
                return
            if not self._pass_hip_watch_accepted(
                action_type, preview.get("Winning Screen"), snap
            ):
                return
            self._publish_live_result(
                field_id,
                preview.get("Result"),
                screens,
                preview.get("Winning Screen"),
                block_id,
                seq=seq,
            )
        except Exception as exc:
            print(f"  [Field {field_id}] Live display failed: {exc}")
        finally:
            ch = self.channels.get(field_id)
            if ch is not None:
                ch._live_display_busy = False

    def _pass_hip_watch_accepted(self, action_type, winning_screen, block) -> bool:
        """finish_balls / Manual PASS advances only after the live goal-heading watch.

        Camera and sim share that watch (goal paint + >15° turn). A background
        analyze Correct must not switch the screen on goal entry alone (or when
        winning_screen / screens are blank and the mouth check would otherwise
        be skipped). Red HIP zone is not part of this gate.
        """
        if str(action_type or "").upper() != "PASS":
            return True
        if bool((block or {}).get("finish_balls") or (block or {}).get("manual_coach")):
            return str((block or {}).get("pass_hip_result") or "").strip() == "Correct"
        # Non-finish_balls mouths still need the live watch when identified.
        screens = list((block or {}).get("screens") or [])
        mouth = is_pass_main_goal(winning_screen) or any(
            is_pass_main_goal(s) for s in screens
        )
        if mouth:
            return str((block or {}).get("pass_hip_result") or "").strip() == "Correct"
        return True

    def _publish_live_result(self, field, result, screens, winning_screen, block_id, seq=0, finish_decided=False):
        """Latest finish for the gap screen. One entry per field, replaced in place."""
        path = LIVE_ACTION_RESULT_FILE
        try:
            new_seq = int(seq or 0)
        except (TypeError, ValueError):
            new_seq = 0
        fid = str(field or "A").upper()[:1]
        with self._live_file_lock:
            payload = {"fields": {}}
            try:
                if os.path.isfile(path):
                    with open(path, "r", encoding="utf-8") as handle:
                        loaded = json.load(handle) or {}
                    if isinstance(loaded, dict) and isinstance(loaded.get("fields"), dict):
                        payload = loaded
            except Exception:
                payload = {"fields": {}}
            fields = payload.setdefault("fields", {})
            existing = fields.get(fid) if isinstance(fields.get(fid), dict) else {}
            try:
                old_seq = int((existing or {}).get("seq") or 0)
            except (TypeError, ValueError):
                old_seq = 0
            try:
                old_ts = float((existing or {}).get("ts") or 0)
            except (TypeError, ValueError):
                old_ts = 0
            # A late score for the previous action must not cover the one on screen now.
            # It is still kept under its own seq so that screen can update.
            # A new playlist starts again at seq 1, so an old file must not block it.
            entry = {
                "result": str(result or ""),
                "screens": [str(s) for s in (screens or [])],
                "winning_screen": str(winning_screen or ""),
                "block_id": str(block_id or ""),
                "seq": new_seq,
                "ts": time.time(),
                # Player clears the pass image as soon as this flag is seen.
                "clear_now": str(result or "").strip().lower() == "correct",
                # Leaving the HIP zone does not end the action. The same screen stays up.
                "finish_decided": bool(finish_decided),
            }
            by_seq = existing.get("by_seq") if isinstance(existing.get("by_seq"), dict) else {}
            by_seq = dict(by_seq)
            if new_seq:
                by_seq[str(new_seq)] = entry
                fresh = []
                for key in list(by_seq):
                    try:
                        fresh.append(int(key))
                    except (TypeError, ValueError):
                        by_seq.pop(key, None)
                if fresh:
                    newest = max(fresh)
                    for num in fresh:
                        if newest - num > 40:
                            by_seq.pop(str(num), None)
            keep_latest = not (
                new_seq and old_seq and new_seq < old_seq and (time.time() - old_ts) < 15.0
            )
            if keep_latest:
                stored = dict(entry)
            else:
                stored = {
                    "result": existing.get("result", ""),
                    "screens": existing.get("screens") or [],
                    "winning_screen": existing.get("winning_screen", ""),
                    "block_id": existing.get("block_id", ""),
                    "seq": old_seq,
                    "ts": old_ts,
                }
            stored["by_seq"] = by_seq
            fields[fid] = stored
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle)
                os.replace(tmp, path)
            except OSError as exc:
                print(f"Could not write live action result: {exc}")

    def _publish_session_preview_locked(self, ch):
        """Score the session that just ended so the gap can show it at once."""
        block = ch.pending_analysis or {}
        action_data = block.get("action_data")
        action_type = block.get("action_type")
        if not action_data or not action_type:
            return
        try:
            combined = self._blocks_for_late_analysis(ch)
            action_index = 0
            block_id = block.get("block_id")
            for index, item in enumerate(combined):
                if item.get("id") == block_id:
                    action_index = index
                    break
            preview = analyze_action_with_context(
                action_data, GOAL_LINES, action_type, combined, action_index
            )
        except Exception as exc:
            print(f"  [{ch.label}] Gap preview failed: {exc}")
            return
        # Wrong is only the starting value until the ball is found. The gap
        # search still running can turn that into Correct or Late, so a cross
        # is not shown until that search has finished.
        if str(preview.get("Result") or "").strip().lower() == "wrong":
            return
        if not self._pass_hip_watch_accepted(
            action_type, preview.get("Winning Screen"), action_data
        ):
            return
        self._publish_live_result(
            ch.field_id,
            preview.get("Result"),
            block.get("screens"),
            preview.get("Winning Screen"),
            block_id,
            seq=(ch.pending_analysis or {}).get("seq"),
        )

    def _write_analysis_status(self):
        """Tell the results page whether the last action is still being scored."""
        active = False
        pending = False
        fields = {}
        for ch in self.channels.values():
            if not self._field_is_active(ch.field_id):
                continue
            fid = str(ch.field_id or "").upper()[:1]
            field_pending = ch.pending_analysis is not None or ch.analysis_timer is not None
            fields[fid] = {
                "session_active": bool(ch.session_active),
                "pending": bool(field_pending),
            }
            if ch.session_active:
                active = True
            if field_pending:
                pending = True
        path = os.path.join(SIMUST_PLAYER_DIRECTORY, "analysis_status.json")
        try:
            os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(
                    {
                        "session_active": active,
                        "pending": pending,
                        "fields": fields,
                        "ts": time.time(),
                    },
                    handle,
                )
            os.replace(tmp, path)
        except OSError:
            pass

    def _flush_pending_analysis_locked(self, ch=None):
        """Finish the previous shot before scheduling the next (required for T1.2)."""
        if ch is None:
            for channel in self.channels.values():
                self._flush_pending_analysis_locked(channel)
            return
        if ch.analysis_timer:
            try:
                ch.analysis_timer.cancel()
            except Exception:
                pass
            ch.analysis_timer = None
        if ch.pending_analysis is not None:
            self._perform_late_analysis_locked(ch)

    def _schedule_late_analysis_locked(self, ch, delay=None):
        if delay is None:
            delay = dynamic_analysis_delay(
                recent_gap_sec=getattr(ch, "_recent_between_gap", None),
                session_duration=getattr(ch, "_last_session_duration", None),
            )
        delay = float(delay)
        ch.analysis_started_at = time.time()
        field_id = ch.field_id
        ch.analysis_timer = threading.Timer(delay, lambda: self._perform_late_analysis(field_id))
        ch.analysis_timer.daemon = True
        ch.analysis_timer.start()
        self._write_analysis_status()

    def _end_session_locked(self, current_time_str, current_timestamp, ch=None):
        """End the active session. Must be called with self.session_lock held."""
        if ch is None:
            ch = self.channels["A"]
        if not ch.session_active:
            return
        ch.stats["sessions_completed"] += 1
        action_key = ch.current_action
        ch.stats["action_counts"][action_key] = ch.stats["action_counts"].get(action_key, 0) + 1
        ch.session_active = False
        ch.kp_clear_frames_left = None
        # Do not clear kp_appear_frames_left / _pending_cue_info / _frame_sync_cue_raw.
        # The next pass arms its 17f delay while this hold is still running.
        # Wiping that countdown here restarted it late, so S2 slipped 8f and S3 16f.
        if self._field_is_simulated(ch.field_id):
            sim = self.simulators.get(ch.field_id)
            if sim is not None:
                sim.end_action()

        if getattr(ch, "qr_state", None) is not None:
            ch.qr_state["last_raw_data"] = None
            ch.qr_state["missing_since"] = None

        offset_end_time_str = add_offset_to_time(current_time_str, _end_offset_seconds())

        if ch.current_qr_block:
            if ch.session_data:
                ch.current_qr_block["data"] = ch.session_data

            ch.current_qr_block["end_time"] = offset_end_time_str
            ch.current_qr_block["field"] = ch.field_id

            block_copy = ch.current_qr_block.copy()
            ch.qr_blocks.append(block_copy)

            video_index_file = os.path.join(SIMUST_PLAYER_DIRECTORY, "current_video_index.txt")
            file_index = 1
            if os.path.exists(video_index_file):
                try:
                    with open(video_index_file, 'r') as f:
                        file_index = int(f.read().strip())
                except Exception:
                    file_index = 1
            from smart_simust_player import _result_video_index
            block_test = (ch.current_qr_block or {}).get("test_num")
            video_index = _result_video_index(block_test, file_index)

            self._flush_pending_analysis_locked(ch)

            # Wall clock often equals On − keypoint delay (~0.72s when On=1.5).
            # Reported session length is always the planned On box value.
            planned = getattr(ch, "_planned_on_sec", None)
            if planned is None and ch.current_qr_block:
                for k in ("on_sec", "planned_on_sec"):
                    raw = ch.current_qr_block.get(k)
                    if raw is not None and raw != "" and raw != "-":
                        try:
                            planned = float(raw)
                            break
                        except (TypeError, ValueError):
                            pass
            duration = current_timestamp - ch.session_start_timestamp
            if planned is not None and float(planned) > 0:
                ch._last_session_duration = float(planned)
            else:
                ch._last_session_duration = float(duration)
            # Prefer the arm-time screen list for AP dual goals (current_screens
            # may already be trimmed to the unscored copy after the first hit).
            analysis_screens = list(ch.current_screens or [])
            start_screens = list(getattr(ch, "_session_start_screens", None) or [])
            if (
                bool((ch.current_qr_block or {}).get("aep_dual_pass")
                     or (ch.current_qr_block or {}).get("ap_action"))
                and len(start_screens) >= 2
            ):
                analysis_screens = list(start_screens)
                if isinstance(ch.current_qr_block, dict):
                    ch.current_qr_block["screens"] = list(start_screens)
            ch.pending_analysis = {
                'action_data': ch.current_qr_block,
                'screens': analysis_screens,
                'action_type': ch.current_action,
                'block_id': ch.current_block_id,
                'video_index': video_index,
                'seq': int(getattr(ch, "_display_seq", 0) or 0),
            }
            self._publish_session_preview_locked(ch)
            self._schedule_late_analysis_locked(ch)

            ch.current_qr_block = None

            session_fps_avg = ch.session_fps_sum / ch.session_frame_count if ch.session_frame_count > 0 else 0

            print(f"{'-'*50}")
            print(
                f"[{ch.label}] SESSION END - Frames: {ch.session_frame_count} | "
                f"Wall: {duration:.2f}s | Session Duration (On): "
                f"{ch._last_session_duration:.2f}s | Avg FPS: {session_fps_avg:.1f}"
            )
            print(f"End: {offset_end_time_str}")
            print(
                f"Analysis scheduled "
                f"(delay={dynamic_analysis_delay(ch._recent_between_gap, ch._last_session_duration):.2f}s, "
                f"gap_hint={ch._recent_between_gap})."
            )
            print(f"{'='*50}\n")

            self.save_recognition_json(ch)

        ch.active_goal_lines = {}
        ch.current_action = None
        ch.current_screens = []
        ch.current_keypoints = []
        ch.current_block_id = None
        ch.session_data = []
        ch.session_fps_sum = 0
        ch.session_frame_count = 0
        ch.keypoint_hold_frames = 0
        ch.keypoint_frames_shown = 0
        ch.keypoint_clear_armed = False
        ch.keypoint_hold_until = 0.0
        ch._planned_on_sec = None

        ch.between_sessions_active = True
        ch.between_session_data = []
        ch.between_session_start_time = offset_end_time_str
        ch.between_session_start_ts = current_timestamp
        ch.between_session_end_time = ""

    def _execute_end(self, current_time_str, current_timestamp, ch=None):
        """Public method: acquires lock and calls _end_session_locked."""
        with self.session_lock:
            if ch is None:
                for channel in self.channels.values():
                    if channel.session_active:
                        self._end_session_locked(current_time_str, current_timestamp, channel)
            else:
                self._end_session_locked(current_time_str, current_timestamp, ch)

    def _execute_start(self, current_timestamp, ch):
        p = ch.pending_start
        if not p:
            return

        if ch.between_sessions_active:
            ch.between_session_end_time = p["offset_start_time_str"]
            self.save_between_sessions_block(ch)
            ch.between_sessions_active = False

        ch.current_action = p["action"]
        ch.current_screens = p["screens"]
        # Snapshot lit goals at arm time — cylinder hits trim current_screens,
        # but AP dual-goal results must keep the original pair.
        ch._session_start_screens = [str(s) for s in (p.get("screens") or [])]
        ch.current_keypoints = p["keypoints"]
        ch.current_block_id = p["block_id"]
        ch.active_goal_lines = p["goal_lines"]
        ch.session_active = True
        ch._gap_display_sent = False
        ch._cylinder_scored_screens = set()
        ch._cylinder_goal_seq = None
        ch._goal_ball_trail = []
        ch._pass_hip_pending = {}
        ch._hidden_goal_lines = {}
        # t=0 is cue ON (teammate image appear), not keypoint paint delay.
        # Otherwise Session Duration ≈ On − delay (~0.72s when On=1.5).
        try:
            detected_ts = float(p.get("detected_timestamp") or 0)
        except (TypeError, ValueError):
            detected_ts = 0.0
        if detected_ts > 0:
            ch.session_start_timestamp = detected_ts
        else:
            ch.session_start_timestamp = current_timestamp
        ch.session_frame_count = 0
        ch.session_fps_sum = 0
        ch.session_data = []

        ch.current_qr_block = {
            "id": ch.current_block_id,
            "action": ch.current_action,
            "screens": ch.current_screens,
            "keypoints": ch.current_keypoints,
            "field": ch.field_id,
            "start_time": p["offset_start_time_str"],
            "end_time": "",
            "data": []
        }
        # Goal Area + HIP watch (Entry Players/Numbers style) must arm for every
        # finish_balls band — Elite / Activated / HP / WC included.
        if p.get("finish_balls"):
            ch.current_qr_block["finish_balls"] = True
        if p.get("combined_field"):
            ch.current_qr_block["combined_field"] = True
        if "aep_dual_pass" in p or "ap_action" in p:
            dual = bool(p.get("aep_dual_pass") or p.get("ap_action"))
            ch.current_qr_block["aep_dual_pass"] = dual
            ch.current_qr_block["ap_action"] = dual
        if p.get("action_in_set") is not None:
            ch.current_qr_block["action_in_set"] = p.get("action_in_set")
        if p.get("actions_in_set") is not None:
            ch.current_qr_block["actions_in_set"] = p.get("actions_in_set")
        if p.get("test_num") is not None:
            ch.current_qr_block["test_num"] = p.get("test_num")
        saver = getattr(self, "video_saver", None)
        fps = float(getattr(saver, "_out_fps", 0) or SAVE_VIDEO_FPS) or float(SAVE_VIDEO_FPS)
        frames = int(getattr(saver, "frame_count", 0) or 0)
        recording = bool(getattr(saver, "is_recording", False))
        ch.current_qr_block["video_start_sec"] = round((frames / fps) if recording else 0.0, 3)

        if self._field_is_simulated(ch.field_id):
            sim = self.simulators.get(ch.field_id)
            if sim is not None:
                sim.start_action(
                    ch.current_action,
                    ch.current_screens,
                    finish_balls=bool(p.get("finish_balls")),
                    action_in_set=p.get("action_in_set") or 0,
                    actions_in_set=p.get("actions_in_set") or 0,
                    test_num=p.get("test_num") or 0,
                )

        # Image-cue: hold On frames from this appear, then clear.
        # Cue false is not used.
        if not CAMERA_QR_ENABLED:
            on_sec = p.get("on_sec")
            if on_sec is None:
                on_sec = _cue_on_sec()
            try:
                # finish_balls / Manual coach wait for a live ball — allow long holds.
                cap = 3600.0 if p.get("finish_balls") else 60.0
                on_sec = max(0.1, min(cap, float(on_sec)))
            except (TypeError, ValueError):
                on_sec, _ = _read_teammate_on_gap()
            ch._planned_on_sec = float(on_sec)
            ch.current_qr_block["on_sec"] = float(on_sec)
            ch.current_qr_block["planned_on_sec"] = float(on_sec)
            try:
                eff = float(p.get("efficiency_max_sec") or 0)
            except (TypeError, ValueError):
                eff = 0.0
            if eff > 0:
                ch.current_qr_block["efficiency_max_sec"] = eff
            if p.get("budget_elapsed_sec") is not None:
                ch.current_qr_block["budget_elapsed_sec"] = p.get("budget_elapsed_sec")
            if p.get("budget_total_sec") is not None:
                ch.current_qr_block["budget_total_sec"] = p.get("budget_total_sec")
            hold_frames = max(1, int(round(float(on_sec) * IMAGE_CUE_FPS)))
            ch.keypoint_hold_frames = hold_frames
            ch.keypoint_frames_shown = 0
            ch.keypoint_clear_armed = False
            ch.keypoint_hold_until = 0.0
            ch.kp_clear_frames_left = int(hold_frames)
            ch.pending_end = False
            ch.pending_end_time = 0
            print(
                f"[{ch.label}] Keypoints ON | hold {hold_frames}f "
                f"({on_sec:.2f}s) then clear — cue OFF ignored"
            )

        print(f"\n{'='*50}")
        print(f"[{ch.label}] SESSION {ch.current_block_id} - {ch.current_action}")
        print(f"Screens: {ch.current_screens}")
        print(f"Start: {p['offset_start_time_str']}")
        print(f"{'-'*50}")

    # ---- Drawing and UI methods ----
    def draw_goal_lines(self, frame, ch=None):
        """While keypoints are up, fill a circle on the goal line."""
        channels = [ch] if ch is not None else [
            c for fid, c in self.channels.items() if self._field_is_active(fid)
        ]
        h, w = frame.shape[:2]
        sx = w / float(SIM_FRAME_WIDTH)
        sy = h / float(SIM_FRAME_HEIGHT)
        line_marks = []
        for channel in channels:
            if not channel.session_active or not channel.active_goal_lines:
                continue
            action = str(channel.current_action or "PASS").upper()
            for screen_name, line_data in channel.active_goal_lines.items():
                x1, y1 = line_data['p0']
                x2, y2 = line_data['p1']
                depth = arrival_depth_for(str(screen_name), action)
                # Mesh geometry stays in SIM 1280×360; scale only when drawing.
                cx_sim, cy_sim = goal_circle_center((x1, y1), (x2, y2))
                radius_sim = float(
                    goal_circle_radius(depth, (x1, y1), (x2, y2), screen=screen_name)
                )
                height_sim = float(
                    finish_cylinder_height_sim((x1, y1), (x2, y2), screen=screen_name)
                )
                # Painted goal: one mask blit. No paint: a few ellipse calls.
                _draw_goal_area_light(
                    frame,
                    screen_name,
                    cx_sim,
                    cy_sim,
                    radius_sim,
                    height_sim,
                    sx,
                    sy,
                )
                line_marks.append((
                    action,
                    screen_name,
                    (int(x1 * sx), int(y1 * sy)),
                    (int(x2 * sx), int(y2 * sy)),
                ))
        for action, screen_name, p0, p1 in line_marks:
            # Goal line stays visible; triangle mesh is the only goal volume.
            cv2.line(frame, p0, p1, COLOR_GOAL_LINE, 3)
            cv2.circle(frame, p0, 5, (0, 0, 255), -1)
            cv2.circle(frame, p1, 5, (0, 0, 255), -1)
            cv2.putText(
                frame,
                f"{action} {screen_name}",
                ((p0[0] + p1[0]) // 2 - 40, p0[1] - 10),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.4,
                (255, 255, 255),
                1,
            )
        return frame

    def _tick_image_cue_frame_sync(self, current_time_str, current_timestamp):
        """Start keypoints only from cue active=true.

        Mid-action cue false is ignored so On hold can finish. force_end (player
        silenced the cabinet for beginning-info) clears pending appears and any
        live cylinder immediately. A new true cue arms appear, then keypoints
        stay for On frames (3s → 90) and clear by that countdown.
        """
        if CAMERA_QR_ENABLED:
            return
        shift = int(IMAGE_CUE_EDGE_SHIFT_FRAMES)
        cue = self._read_image_action_cue()
        if isinstance(cue, dict) and cue.get("force_end"):
            # Beginning-info / idle: drop leftover finish-balls before logos end.
            for fid, ch in self.channels.items():
                if not self._field_is_active(fid):
                    continue
                ch.kp_appear_frames_left = None
                ch._pending_cue_info = None
                ch._frame_sync_cue_raw = None
                ch.pending_start = None
                ch._next_goal_immediate = False
                if ch.session_active or ch.active_goal_lines:
                    self._clear_goal_area_now(ch, current_timestamp)
            return
        cue_active = bool(isinstance(cue, dict) and cue.get("active"))

        paused_fields = set(getattr(self, "_paused_fields", None) or set())
        for fid, ch in self.channels.items():
            if not self._field_is_active(fid):
                continue
            if str(fid).upper()[:1] in paused_fields:
                continue

            hit = self._image_cue_for_field(cue, fid) if cue_active else None
            field_on = bool(hit and hit.get("raw") and hit.get("screens"))
            cue_raw = hit.get("raw") if field_on else None
            manual_coach = bool((cue or {}).get("manual_coach"))
            finish_balls_cue = bool((cue or {}).get("finish_balls"))
            # Manual / finish_balls: cue still wants screens but cylinders/session
            # are gone (hard-clear / sibling rewrite) — force a re-arm so the
            # parked half is not frozen while the cue file still lists the screen.
            # Do not re-arm a screen that already scored; the player is about to
            # advance that half.
            scored_now = set(getattr(ch, "_cylinder_scored_screens", None) or set())
            cue_screens_now = [str(s) for s in ((hit or {}).get("screens") or [])]
            already_scored = bool(cue_screens_now) and all(
                s in scored_now for s in cue_screens_now
            )
            if (
                (manual_coach or finish_balls_cue)
                and field_on
                and not already_scored
                and not ch.session_active
                and not ch.pending_start
                and ch.kp_appear_frames_left is None
                and not (ch.active_goal_lines or {})
            ):
                ch._frame_sync_cue_raw = None

            # Stale cue gaps (join opening >5s without heartbeat) clear field_on.
            # When the cue returns — even with the same raw — re-arm if this
            # field's session already ended; otherwise cylinders stay frozen.
            was_cue_off = bool(getattr(ch, "_image_cue_was_off", False))
            if not field_on:
                ch._image_cue_was_off = True
                # This half was taken out of the cue (results / its own opening).
                # Drop its appear and live cylinder. A sibling that is still
                # listed in the cue is not touched. A global force_end is the
                # only path that clears every field, and the player must not
                # send that while the other half is mid-test.
                if ch.kp_appear_frames_left is not None or ch._pending_cue_info is not None:
                    ch.kp_appear_frames_left = None
                    ch._pending_cue_info = None
                    ch._frame_sync_cue_raw = None
                if ch.pending_start:
                    ch.pending_start = None
                if ch.session_active or ch.active_goal_lines:
                    self._clear_goal_area_now(ch, current_timestamp)
            else:
                ch._image_cue_was_off = False

            # New cue arms its own 17f delay immediately, but the current 60f hold
            # keeps running. Ending it here cut every action to ~2.6s (next pass
            # arrives during the tail of the 3s hold).
            just_armed = False
            same_raw = bool(cue_raw and cue_raw == getattr(ch, "_frame_sync_cue_raw", None))
            recover_after_stale = bool(
                field_on
                and cue_raw
                and was_cue_off
                and same_raw
                and not ch.session_active
                and not ch.pending_start
                and ch.kp_appear_frames_left is None
            )
            if field_on and cue_raw and (not same_raw or recover_after_stale):
                # The other field rewrites this cue on every goal. A new seq
                # for the same screen must not restart this cylinder.
                block = ch.current_qr_block if isinstance(ch.current_qr_block, dict) else {}
                finish_balls = bool((cue or {}).get("finish_balls"))
                new_screens = [str(s) for s in (hit.get("screens") or [])]
                old_screens = [str(s) for s in (ch.current_screens or [])]
                same_action = False
                soft_multi_goal = False
                scored = set(getattr(ch, "_cylinder_scored_screens", None) or set())
                if ch.session_active and block and not recover_after_stale:
                    try:
                        same_test = int(hit.get("test_num") or 0) == int(block.get("test_num") or 0)
                        same_step = int(hit.get("action_in_set") or 0) == int(block.get("action_in_set") or 0)
                    except (TypeError, ValueError):
                        same_test = False
                        same_step = False
                    same_screens = new_screens == old_screens
                    same_action = bool(same_test and same_step and same_screens)
                    # Manual coach / multi-goal: expanding or shrinking the lit
                    # set must keep already-drawn cylinders (no clear → reappear).
                    # A new finish-balls action can reuse or shrink the previous
                    # goal set. That is the next ball, not a soft cylinder update.
                    new_finish_step = bool(
                        finish_balls
                        and not manual_coach
                        and not (same_test and same_step)
                    )
                    if (
                        (finish_balls or manual_coach)
                        and new_screens
                        and not same_screens
                        and not new_finish_step
                    ):
                        old_set = set(old_screens)
                        new_set = set(new_screens)

                        def _goal_body(name):
                            body, suf = _split_side_suffix(name)
                            return body if suf else str(name)

                        old_bodies = {_goal_body(s) for s in old_set}
                        new_bodies = {_goal_body(s) for s in new_set}
                        scored_bodies = {_goal_body(s) for s in scored}
                        # Elders COLOR: A2T → A2B is the same screen, new half.
                        # Treat parent-body swaps as soft so each screen keeps
                        # its own Settings Goal Area paint (not a full wipe).
                        tb_parent_soft = bool(
                            old_screens
                            and new_bodies
                            and new_bodies.issubset(old_bodies | scored_bodies)
                        )
                        if manual_coach or (
                            old_screens
                            and (
                                old_set.issubset(new_set)
                                or new_set.issubset(old_set | scored)
                                or tb_parent_soft
                            )
                        ):
                            soft_multi_goal = True
                if same_action:
                    ch._frame_sync_cue_raw = cue_raw
                elif soft_multi_goal:
                    ch._frame_sync_cue_raw = cue_raw
                    added = [s for s in new_screens if s not in set(old_screens)]
                    removed = set(old_screens) - set(new_screens)
                    # Elders independent: the same Top/Bottom id may re-light after
                    # a Correct (next color action on that screen alone).
                    rearm = [s for s in new_screens if str(s) in scored]
                    if rearm:
                        scored = set(scored) - set(str(s) for s in rearm)
                        ch._cylinder_scored_screens = scored
                        for s in rearm:
                            if s not in added:
                                added.append(s)
                    lines = {
                        name: data
                        for name, data in (ch.active_goal_lines or {}).items()
                        if str(name) not in removed and str(name) not in scored
                    }
                    # Manual: delay NEW cylinders with Foundation appear shift so
                    # they land with the wall pass (do not draw ahead of the image).
                    pending_add = []
                    if manual_coach and added:
                        pending_add = list(added)
                    elif added:
                        extra = self.get_goal_lines(
                            added, hit.get("action") or ch.current_action or "PASS", []
                        )
                        lines.update(extra or {})
                    # Re-draw any lit screens that lost their line after a wipe
                    # (non-Manual finish_balls only — Manual waits on appear).
                    missing = [
                        s for s in new_screens
                        if s not in lines and s not in scored and s not in pending_add
                    ]
                    if missing and not manual_coach:
                        extra = self.get_goal_lines(
                            missing,
                            hit.get("action") or ch.current_action or "PASS",
                            [],
                        )
                        lines.update(extra or {})
                    elif missing and manual_coach:
                        for s in missing:
                            if s not in pending_add:
                                pending_add.append(s)
                    ch.active_goal_lines = lines
                    ch.current_screens = list(new_screens)
                    if isinstance(ch.current_qr_block, dict):
                        ch.current_qr_block["screens"] = list(new_screens)
                        if hit.get("actions_in_set") is not None:
                            try:
                                ch.current_qr_block["actions_in_set"] = int(
                                    hit.get("actions_in_set")
                                )
                            except (TypeError, ValueError):
                                pass
                    try:
                        new_seq = int(hit.get("seq") if hit.get("seq") is not None else 0)
                        if new_seq:
                            ch._display_seq = new_seq
                    except (TypeError, ValueError):
                        pass
                    if pending_add:
                        on_sec = hit.get("on_sec")
                        if on_sec is None:
                            on_sec = _cue_on_sec(cue)
                        hold_frames = _on_hold_frames(on_sec)
                        ch._pending_cue_info = {
                            "manual_add_only": True,
                            "action": hit.get("action") or ch.current_action or "PASS",
                            "screens": list(pending_add),
                            "all_screens": list(new_screens),
                            "on_sec": on_sec,
                            "hold_frames": hold_frames,
                            "seq": hit.get("seq") if hit.get("seq") is not None else (cue or {}).get("seq", 0),
                        }
                        ch.kp_appear_frames_left = shift
                        just_armed = True
                        print(
                            f"[{ch.label}] manual soft-add {pending_add} "
                            f"→ cylinder in {shift}f (Foundation sync)"
                        )
                    elif self._field_is_simulated(fid):
                        self._manual_or_finish_retarget_sim(
                            fid,
                            ch,
                            list(new_screens),
                            scored,
                            force=bool(added or missing),
                        )
                    if not pending_add:
                        print(
                            f"[{ch.label}] finish_balls soft-update screens "
                            f"{old_screens} → {new_screens} (cylinders kept)"
                        )
                else:
                    # Manual coach: keep live cylinders; delay only NEW screens
                    # with the Foundation appear shift (pass + cylinder together).
                    if ch.session_active and (finish_balls or manual_coach) and manual_coach and new_screens:
                        ch._frame_sync_cue_raw = cue_raw
                        lines = dict(ch.active_goal_lines or {})
                        missing = [
                            s for s in new_screens
                            if s not in lines and s not in scored
                        ]
                        removed = set(old_screens) - set(new_screens)
                        if removed:
                            lines = {
                                name: data
                                for name, data in lines.items()
                                if str(name) not in removed
                            }
                        ch.active_goal_lines = lines
                        ch.current_screens = list(new_screens)
                        if isinstance(ch.current_qr_block, dict):
                            ch.current_qr_block["screens"] = list(new_screens)
                        if missing:
                            on_sec = hit.get("on_sec")
                            if on_sec is None:
                                on_sec = _cue_on_sec(cue)
                            hold_frames = _on_hold_frames(on_sec)
                            ch._pending_cue_info = {
                                "manual_add_only": True,
                                "action": hit.get("action") or ch.current_action or "PASS",
                                "screens": list(missing),
                                "all_screens": list(new_screens),
                                "on_sec": on_sec,
                                "hold_frames": hold_frames,
                                "seq": hit.get("seq") if hit.get("seq") is not None else (cue or {}).get("seq", 0),
                            }
                            ch.kp_appear_frames_left = shift
                            just_armed = True
                            print(
                                f"[{ch.label}] manual merge-add {missing} "
                                f"→ cylinder in {shift}f (Foundation sync)"
                            )
                        elif self._field_is_simulated(fid):
                            self._manual_or_finish_retarget_sim(
                                fid, ch, list(new_screens), scored, force=True
                            )
                        if not missing:
                            print(
                                f"[{ch.label}] manual_coach merge screens "
                                f"{old_screens} → {new_screens} (no wipe)"
                            )
                    else:
                        if ch.session_active and finish_balls and not manual_coach:
                            self._clear_goal_area_now(ch, current_timestamp)
                        on_sec = hit.get("on_sec")
                        if on_sec is None:
                            on_sec = _cue_on_sec(cue)
                        hold_frames = _on_hold_frames(on_sec)
                        ch._frame_sync_cue_raw = cue_raw
                        ch._pending_cue_info = {
                            "action": hit["action"],
                            "screens": list(hit["screens"]),
                            "keypoints": list(hit.get("keypoints") or []),
                            "on_sec": on_sec,
                            "efficiency_max_sec": hit.get("efficiency_max_sec")
                            if hit.get("efficiency_max_sec") is not None
                            else (cue or {}).get("efficiency_max_sec"),
                            "finish_balls": bool((cue or {}).get("finish_balls")),
                            "manual_coach": bool((cue or {}).get("manual_coach")),
                            "budget_elapsed_sec": hit.get("budget_elapsed_sec")
                            if hit.get("budget_elapsed_sec") is not None
                            else (cue or {}).get("budget_elapsed_sec"),
                            "budget_total_sec": hit.get("budget_total_sec")
                            if hit.get("budget_total_sec") is not None
                            else (cue or {}).get("budget_total_sec"),
                            "action_in_set": hit.get("action_in_set") if hit.get("action_in_set") is not None else (cue or {}).get("action_in_set"),
                            "actions_in_set": hit.get("actions_in_set") if hit.get("actions_in_set") is not None else (cue or {}).get("actions_in_set"),
                            "test_num": hit.get("test_num") if hit.get("test_num") is not None else (cue or {}).get("test_num"),
                            "combined_field": bool(
                                hit.get("combined_field")
                                if hit.get("combined_field") is not None
                                else (cue or {}).get("combined_field")
                            ),
                            # Keep None when cue omits AP — do not bool(None)→False
                            # (that stamped every Mode 2 row aep_dual_pass=False).
                            "aep_dual_pass": (
                                hit.get("aep_dual_pass")
                                if hit.get("aep_dual_pass") is not None
                                else (cue or {}).get("aep_dual_pass")
                            ),
                            "ap_action": (
                                hit.get("ap_action")
                                if hit.get("ap_action") is not None
                                else (
                                    hit.get("aep_dual_pass")
                                    if hit.get("aep_dual_pass") is not None
                                    else (cue or {}).get(
                                        "ap_action", (cue or {}).get("aep_dual_pass")
                                    )
                                )
                            ),
                            "raw": cue_raw,
                            "seq": hit.get("seq") if hit.get("seq") is not None else (cue or {}).get("seq", 0),
                            "hold_frames": hold_frames,
                        }
                        # A correct finish already switched the wall. Draw this
                        # goal on the same frame the new cue is seen. The first
                        # action of a test still waits the usual appear shift.
                        if (
                            bool((cue or {}).get("finish_balls"))
                            and getattr(ch, "_next_goal_immediate", False)
                        ):
                            appear = 0
                            ch._next_goal_immediate = False
                            ch.kp_appear_frames_left = 0
                            just_armed = False
                        else:
                            appear = shift
                            ch.kp_appear_frames_left = appear
                            just_armed = True
                        recover_note = " [recover after stale]" if recover_after_stale else ""
                        print(
                            f"[{ch.label}] cue ON -> keypoints in {appear}f, "
                            f"then hold {hold_frames}f ({on_sec:.2f}s) and clear"
                            f"{recover_note}"
                        )

            # --- Appear countdown runs even while the previous hold is still up ---
            if not just_armed and ch.kp_appear_frames_left is not None:
                if ch.kp_appear_frames_left <= 1:
                    info = ch._pending_cue_info or {}
                    ch.kp_appear_frames_left = None
                    ch._pending_cue_info = None
                    # Manual soft-add: only light new cylinders after Foundation
                    # appear delay — keep the existing session (do not restart).
                    if info.get("manual_add_only") and ch.session_active:
                        add_screens = [str(s) for s in (info.get("screens") or [])]
                        scored = set(getattr(ch, "_cylinder_scored_screens", None) or set())
                        add_screens = [s for s in add_screens if s not in scored]
                        if add_screens:
                            extra = self.get_goal_lines(
                                add_screens,
                                info.get("action") or ch.current_action or "PASS",
                                [],
                            )
                            lines = dict(ch.active_goal_lines or {})
                            lines.update(extra or {})
                            ch.active_goal_lines = lines
                        all_screens = [
                            str(s) for s in (info.get("all_screens") or ch.current_screens or [])
                        ]
                        if all_screens:
                            ch.current_screens = list(all_screens)
                            if isinstance(ch.current_qr_block, dict):
                                ch.current_qr_block["screens"] = list(all_screens)
                        try:
                            new_seq = int(info.get("seq") or 0)
                            if new_seq:
                                ch._display_seq = new_seq
                        except (TypeError, ValueError):
                            pass
                        if self._field_is_simulated(fid):
                            self._manual_or_finish_retarget_sim(
                                fid,
                                ch,
                                list(ch.current_screens or []),
                                scored,
                                force=True,
                            )
                        print(
                            f"[{ch.label}] manual cylinder sync with pass "
                            f"on {add_screens or all_screens}"
                        )
                        continue
                    if ch.session_active:
                        ch.kp_clear_frames_left = None
                        with self.session_lock:
                            if ch.session_active:
                                self._end_session_locked(
                                    current_time_str, current_timestamp, ch
                                )
                    try:
                        ch._display_seq = int(info.get("seq") or 0)
                    except (TypeError, ValueError):
                        ch._display_seq = 0
                    # One S-number per pass. Field raw includes the screen
                    # (A=12, B=5), so keying on raw counted A as S1 and B as S2
                    # and the overlay showed only the odds: S1, S3, S5.
                    cue_key = f"SEQ|{info.get('seq')}|{info.get('action') or 'PASS'}"
                    if cue_key and getattr(self, "_shared_cue_raw", None) == cue_key:
                        pass
                    else:
                        self._shared_cue_raw = cue_key
                        self.shared_action_index = int(
                            getattr(self, "shared_action_index", 0) or 0
                        ) + 1
                    ch.block_counter = int(self.shared_action_index)
                    block_id = f"S{ch.block_counter}"
                    self.schedule_session_start(
                        info.get("action") or "PASS",
                        info.get("screens") or [],
                        info.get("keypoints") or [],
                        block_id,
                        current_time_str,
                        current_timestamp,
                        ch,
                        paired_session_start=current_timestamp,
                        paired_offset_str=current_time_str,
                        on_sec=info.get("on_sec"),
                        efficiency_max_sec=info.get("efficiency_max_sec"),
                        finish_balls=bool(info.get("finish_balls")),
                        budget_elapsed_sec=info.get("budget_elapsed_sec"),
                        budget_total_sec=info.get("budget_total_sec"),
                        action_in_set=info.get("action_in_set"),
                        actions_in_set=info.get("actions_in_set"),
                        test_num=info.get("test_num"),
                        combined_field=bool(info.get("combined_field")),
                        aep_dual_pass=info.get("aep_dual_pass"),
                        ap_action=info.get("ap_action"),
                    )
                    with self.session_lock:
                        if ch.pending_start:
                            self._execute_start(current_timestamp, ch)
                            ch.pending_start = None
                    hold = int(info.get("hold_frames") or ch.kp_clear_frames_left or 0)
                    if hold > 0:
                        ch.kp_clear_frames_left = hold
                    print(
                        f"[{ch.label}] keypoints APPEAR → clear in "
                        f"{ch.kp_clear_frames_left}f"
                    )
                else:
                    ch.kp_appear_frames_left -= 1

            # A simulated field counts its own frames. A real field waits for the ball.
            if (
                ch.kp_clear_frames_left is not None
                and ch.session_active
                and self._field_is_simulated(fid)
            ):
                if (
                    ch.kp_clear_frames_left == int(IMAGE_CUE_EDGE_SHIFT_FRAMES)
                    and not getattr(ch, "_gap_display_sent", False)
                ):
                    ch._gap_display_sent = True
                    ch._live_display_at = 0
                    ch._live_display_busy = False
                    self._schedule_live_display(ch)
                if ch.kp_clear_frames_left <= 0:
                    # Manual coach / finish_balls hold until each lit screen gets
                    # a ball — never tear cylinders down on the On countdown alone.
                    # Entry/Activated later actions were losing the mesh (or scoring
                    # against a cleared zone) when sim On expired mid-wait.
                    hold_for_ball = bool(
                        manual_coach
                        or bool((cue or {}).get("manual_coach"))
                        or bool((cue or {}).get("finish_balls"))
                        or bool(
                            isinstance(ch.current_qr_block, dict)
                            and ch.current_qr_block.get("finish_balls")
                        )
                    )
                    if hold_for_ball:
                        ch.kp_clear_frames_left = max(
                            1, _on_hold_frames(_cue_on_sec(cue))
                        )
                    else:
                        ch.kp_clear_frames_left = None
                        with self.session_lock:
                            if ch.session_active:
                                self._end_session_locked(
                                    current_time_str, current_timestamp, ch
                                )
                        print(f"[{ch.label}] keypoints CLEAR (On countdown done)")
                else:
                    ch.kp_clear_frames_left -= 1

    def _tick_keypoint_hold(self, ch, current_timestamp=None):
        """Hold keypoints for On; image-cue mode clears on cue OFF instead."""
        if CAMERA_QR_ENABLED or ch is None:
            return
        # Pass image and keypoints share the cue file — clear only when cue goes OFF
        # (see process_qr_detection Pass 3). Do not end early on a parallel timer.
        return

    def draw_results_overlay(self, frame):
        """Results labels only for active fields."""
        h, w = frame.shape[:2]
        mid = w // 2
        # BGR orange, bold
        label_color = (0, 165, 255)
        thickness = 2
        panels = []
        if self._field_is_active("A"):
            panels.append(("A", 10))
        if self._field_is_active("B"):
            panels.append(("B", mid + 10))
        for fid, left_x in panels:
            ch = self.channels.get(fid)
            if ch is None:
                continue
            results = ch.stats['results'][-8:] if ch.stats['results'] else []
            cv2.putText(frame, f"RESULTS {ch.label}", (left_x + 10, 25),
                       cv2.FONT_HERSHEY_SIMPLEX, 0.55, label_color, thickness)
            cv2.line(frame, (left_x + 10, 30), (left_x + 330, 30), label_color, 2)
            for i, result in enumerate(results):
                action_id = display_content_action_id(result.get('id', ''))
                action_type = result.get('action', '')
                action_result = result.get('result', '')
                winning = result.get('winning_screen', '')
                text = f"{action_id} {action_type}: {action_result}"
                if winning and winning != 'N/A':
                    text += f" -> {winning}"
                cv2.putText(frame, text, (left_x + 10, 50 + i * 28),
                           cv2.FONT_HERSHEY_SIMPLEX, 0.48, label_color, thickness)
        return frame

    def draw_all_annotations(self, frame, balls, players):
        h, w = frame.shape[:2]
        mid_x = w // 2
        active = set(self.active_fields) if self.active_fields else {"A", "B"}

        frame = self.draw_goal_lines(frame)

        reload_hip_zone_calibration()
        sx = w / float(SIM_FRAME_WIDTH) if w else 1.0
        sy = h / float(SIM_FRAME_HEIGHT) if h else 1.0
        for fid, poly in (("A", POLYGON_POINTS_A), ("B", POLYGON_POINTS_B)):
            if fid not in active:
                continue
            color = (0, 0, 255) if fid == "A" else (0, 80, 255)
            strokes = []
            hidden = False
            try:
                import simust_hip_calibrate as _hip_paint

                strokes = _hip_paint.zone_strokes(fid)
                hidden = _hip_paint.zone_hidden(fid)
            except Exception:
                strokes = []
                hidden = False
            if strokes:
                # Same pencil pixels saved in Settings, scaled onto this frame.
                _hip_paint.draw_strokes(frame, strokes, sx, sy, color)
                continue
            if hidden:
                continue
            if poly:
                pts = np.array(
                    [[int(round(p[0] * sx)), int(round(p[1] * sy))] for p in poly],
                    dtype=np.int32,
                )
                cv2.polylines(frame, [pts], True, color, 2)

        any_active = any(
            ch.session_active for fid, ch in self.channels.items() if fid in active
        )
        if any_active:
            cv2.putText(frame, "SESSION ACTIVE", (w // 2 - 80, 30),
                       cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 255), 1)
        else:
            cv2.putText(frame, "BETWEEN SESSIONS", (w // 2 - 90, 30),
                       cv2.FONT_HERSHEY_SIMPLEX, 0.5, (100, 255, 100), 1)

        # Only draw detections belonging to active fields
        for i, ball in enumerate(balls):
            if ball.get("field") and ball.get("field") not in active:
                continue
            if not ball.get("field"):
                cx = ball['center'][0]
                if (cx < mid_x and "A" not in active) or (cx >= mid_x and "B" not in active):
                    continue
            cx, cy = ball['center']
            cv2.circle(frame, (cx, cy), 8, COLOR_BALL, -1)
            cv2.putText(frame, f"B{i+1}", (cx-15, cy-10), cv2.FONT_HERSHEY_SIMPLEX, 0.5, COLOR_BALL, 2)

        for player_idx, player in enumerate(players):
            fid = player.get("field")
            if fid and fid not in active:
                continue
            if not fid:
                cx = player['center'][0]
                if (cx < mid_x and "A" not in active) or (cx >= mid_x and "B" not in active):
                    continue
            cv2.rectangle(frame, (player['bbox'][0], player['bbox'][1]),
                         (player['bbox'][2], player['bbox'][3]), COLOR_PLAYER, 2)
            tag = fid or ""
            cv2.putText(frame, f"P{player_idx+1}{tag}", (player['bbox'][0], player['bbox'][1] - 5),
                       cv2.FONT_HERSHEY_SIMPLEX, 0.5, COLOR_PLAYER, 1)

        fps = self.tracker.current_fps
        fps_color = (0, 255, 0) if fps >= 20 else ((0, 255, 255) if fps >= 12 else (0, 0, 255))
        cv2.putText(frame, f"FPS: {fps:.1f}", (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.6, fps_color, 2)

        for ch in self.channels.values():
            if not self._field_is_active(ch.field_id) or not ch.session_active:
                continue
            x0 = 15 if ch.field_id == "A" else mid_x + 15
            overlay = frame.copy()
            cv2.rectangle(overlay, (x0 - 5, 50), (x0 + 340, 80), (0, 0, 0), -1)
            frame = cv2.addWeighted(overlay, 0.7, frame, 0.3, 0)
            cv2.putText(frame, f"{ch.label} {display_content_action_id(ch.current_block_id)} - {ch.current_action}", (x0, 68),
                       cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 255), 1)

        if "A" in active:
            cv2.putText(frame, "FIELD A", (w // 4 - 50, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 0), 2)
        if "B" in active:
            cv2.putText(frame, "FIELD B", (w // 4 * 3 - 50, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 200, 255), 2)
        if "A" in active and "B" in active:
            cv2.line(frame, (mid_x, 0), (mid_x, h), (255, 255, 255), 2)
        return frame

    # ---- Frame processing (with hip-point tracking) ----
    def _detections_for_frame(self, frame, current_timestamp):
        active = set(self.active_fields) if self.active_fields else {"A", "B"}
        sim_ids = {fid for fid in ("A", "B") if fid in active and self._field_is_simulated(fid)}
        real_ids = {fid for fid in ("A", "B") if fid in active and fid not in sim_ids}
        balls, players = [], []
        hips = {"A": (None, None), "B": (None, None)}
        h, w = frame.shape[:2]
        # Only park a simulator that is actually off. Stopping a simulated Field B
        # while it is not active yet left it parked after B joined, so step()
        # returned no ball for the rest of that session.
        for fid in ("A", "B"):
            if fid in sim_ids:
                continue
            sim = (self.simulators or {}).get(fid)
            if sim is None or self._field_is_simulated(fid):
                continue
            if not getattr(sim, "parked", False):
                sim.stop()
        if real_ids:
            balls, players = self.tracker.detect_objects(frame, active_fields=real_ids)
            for fid in real_ids:
                ch = self.channels[fid]
                sx, sy = self.tracker.get_player_tracking_point_for_field(
                    frame, players, fid, current_timestamp, ch.session_start_timestamp or current_timestamp
                )
                hips[fid] = (sx, sy)
        paused = {str(name).upper()[:1] for name in (getattr(self, "_paused_fields", None) or set())}
        for fid in sim_ids:
            if fid in paused:
                continue
            sim = self.simulators.get(fid)
            if sim is None:
                continue
            if getattr(sim, "parked", False):
                ch = self.channels.get(fid)
                block = getattr(ch, "current_qr_block", None) if ch is not None else None
                if (
                    ch is not None
                    and getattr(ch, "session_active", False)
                    and isinstance(block, dict)
                    and hasattr(sim, "start_action")
                ):
                    sim.start_action(
                        getattr(ch, "current_action", None) or block.get("action") or "PASS",
                        list(getattr(ch, "current_screens", None) or block.get("screens") or []),
                        finish_balls=bool(block.get("finish_balls")),
                        action_in_set=block.get("action_in_set") or 0,
                        actions_in_set=block.get("actions_in_set") or 0,
                        test_num=block.get("test_num") or 0,
                    )
                else:
                    # Field A parked B while B's sim was off. Turning Sim B on
                    # (Mode 1) must show the ball without waiting for a new session.
                    sim.parked = False
                    if int(getattr(self, "simulator_score_mode", 0) or 0) == SIM_SCORE_MODE_FAIL:
                        sim.always_fail = True
                        sim.intended = "manual"
                        sim.active = True
                        sim.action = sim.action or "PASS"
                        sim.last_ball = getattr(sim, "BALL_HOME", (0.0, 0.0))
                        sim.start_xy = sim.last_ball
            b, p, hip = sim.step(w, h)
            for item in b:
                item = dict(item)
                item["field"] = fid
                balls.append(item)
            for item in p:
                item = dict(item)
                item["field"] = fid
                players.append(item)
            hips[fid] = hip
            frame = sim.draw_on_frame(frame, b, p)
        return frame, balls, players, hips

    def _append_frame_data(self, ch, balls, players, hip, current_timestamp, into_session):
        sx, sy = hip if hip else (None, None)
        if sx is not None and sy is not None:
            origin = ch.session_start_timestamp if into_session else (ch.between_session_start_ts or 0.0)
            rel_time = current_timestamp - origin if origin else 0.0
            ch.all_player_positions.append((rel_time, sx, sy))

        if into_session:
            origin = ch.session_start_timestamp
        else:
            origin = getattr(ch, "between_session_start_ts", 0.0) or 0.0
        rel_time = current_timestamp - origin if origin else 0.0
        mid_x = int(HALF_WIDTH)
        field_players = [p for p in players if p.get("field") == ch.field_id]
        tagged = [b for b in balls if b.get("field")]
        if tagged:
            field_balls = [b for b in balls if b.get("field") == ch.field_id]
        else:
            field_balls = [
                b for b in balls
                if (ch.field_id == "A" and b["center"][0] < mid_x)
                or (ch.field_id == "B" and b["center"][0] >= mid_x)
            ]

        ball_rows = []
        for ball in field_balls:
            # Store the same SIM 1280×360 point the live goal / HIP test uses,
            # so a real camera frame that is not already 1280 wide still scores
            # the same way in the saved track.
            body = self._ball_sim_body(ball)
            if body is None:
                continue
            xy, half_w, half_h = body
            radius = max(4.0, min(48.0, max(float(half_w), float(half_h))))
            ball_rows.append([
                round(float(xy[0]), 1),
                round(float(xy[1]), 1),
                round(radius, 1),
            ])
        frame_data = {
            't': round(rel_time, 3),
            'b': ball_rows,
            'p': [[c[0], c[1]] for c in [player['center'] for player in field_players]],
            'hp': [sx, sy] if (sx is not None and sy is not None) else None,
            'field': ch.field_id,
        }
        if into_session:
            ch.session_data.append(frame_data)
            ch.session_frame_count += 1
            if ch.current_qr_block is not None:
                ch.current_qr_block["data"].append(frame_data)
            self._tick_keypoint_hold(ch, current_timestamp)
            self._publish_goal_if_in_cylinder(ch, field_balls, current_timestamp)
        else:
            ch.between_session_data.append(frame_data)
        return sx, sy

    def _clear_goal_area_now(self, ch, current_timestamp):
        """Drop the goal line and cylinder on this frame (finish-balls screen change)."""
        ch.kp_clear_frames_left = None
        ch.active_goal_lines = {}
        ch._hidden_goal_lines = {}
        ch.current_keypoints = []
        ch._goal_ball_trail = []
        ch._pass_hip_pending = {}
        now_str = get_current_time_ms()
        with self.session_lock:
            if ch.session_active:
                self._end_session_locked(now_str, current_timestamp, ch)
            else:
                ch.active_goal_lines = {}
                ch.current_keypoints = []

    def _manual_or_finish_retarget_sim(
        self, fid, ch, screens, scored=None, force: bool = False
    ):
        """Aim sim at the next unscored lit screen without restarting mid-flight.

        Rapid Manual taps used to call start_action on every expand, which reset
        the ball and starved later screens. Only retarget when idle, the current
        aim was scored/removed, or force=True after a confirmed hit.
        """
        if not self._field_is_simulated(fid):
            return
        sim = (self.simulators or {}).get(fid)
        if sim is None:
            return
        scored_set = set(scored or getattr(ch, "_cylinder_scored_screens", None) or set())
        remaining = [str(s) for s in (screens or []) if str(s) not in scored_set]
        if not remaining:
            try:
                sim.end_action()
            except Exception:
                pass
            return
        aimed = [str(s) for s in (getattr(sim, "screens", None) or [])]
        aim_live = bool(
            getattr(sim, "active", False)
            and aimed
            and aimed[0] in remaining
        )
        if aim_live and not force:
            return
        # Force only when the current aim is no longer valid (or sim idle).
        if force and aim_live and aimed and aimed[0] == remaining[0]:
            return
        sim.start_action(
            ch.current_action or "PASS",
            list(remaining),
            finish_balls=True,
            action_in_set=(ch.current_qr_block or {}).get("action_in_set") or 0,
            actions_in_set=(ch.current_qr_block or {}).get("actions_in_set") or 0,
            test_num=(ch.current_qr_block or {}).get("test_num") or 0,
        )

    def _ball_sim_body(self, ball):
        """Ball center and box reach in SIM 1280×360 pixels."""
        center = ball.get("center") if isinstance(ball, dict) else None
        if not center or len(center) < 2:
            return None
        try:
            hit_xy = (float(center[0]), float(center[1]))
        except (TypeError, ValueError):
            return None
        fw = float(getattr(self, "_live_frame_w", 0) or 0)
        fh = float(getattr(self, "_live_frame_h", 0) or 0)
        scale_x = scale_y = 1.0
        if fw > 1.0 and fh > 1.0 and (
            abs(fw - float(SIM_FRAME_WIDTH)) > 0.5
            or abs(fh - float(SIM_FRAME_HEIGHT)) > 0.5
        ):
            scale_x = float(SIM_FRAME_WIDTH) / fw
            scale_y = float(SIM_FRAME_HEIGHT) / fh
            hit_xy = (hit_xy[0] * scale_x, hit_xy[1] * scale_y)
        half_w, half_h = 9.0, 9.0
        bbox = ball.get("bbox") if isinstance(ball, dict) else None
        if bbox and len(bbox) >= 4:
            try:
                half_w = abs(float(bbox[2]) - float(bbox[0])) * 0.5 * scale_x
                half_h = abs(float(bbox[3]) - float(bbox[1])) * 0.5 * scale_y
            except (TypeError, ValueError):
                half_w, half_h = 9.0, 9.0
        half_w = max(4.0, min(48.0, float(half_w)))
        half_h = max(4.0, min(48.0, float(half_h)))
        return hit_xy, half_w, half_h

    def _commit_goal_finish(self, ch, block, sid, result, seq, scored, current_timestamp):
        """Close one goal. Pass mouths may already have waited out the HIP watch."""
        ch._goal_ball_trail = []
        ch._pass_hip_pending = {}
        scored = set(scored or [])
        scored.add(sid)
        ch._cylinder_scored_screens = scored
        decided_wrong = str(result or "").strip().lower() == "wrong"
        block["cylinder_screen"] = sid
        block["pass_hip_result"] = "Wrong" if decided_wrong else "Correct"
        if not decided_wrong:
            block["cylinder_correct"] = True
        try:
            hit_seq = int(seq) + len(scored) - 1
        except (TypeError, ValueError):
            hit_seq = seq
        remaining_lines = {
            name: data
            for name, data in (ch.active_goal_lines or {}).items()
            if str(name) not in scored
        }
        self._publish_live_result(
            ch.field_id,
            "Wrong" if decided_wrong else "Correct",
            list(ch.current_screens or []),
            sid,
            ch.current_block_id,
            seq=hit_seq,
            finish_decided=decided_wrong,
        )
        if remaining_lines and not decided_wrong:
            ch.active_goal_lines = remaining_lines
            ch.current_screens = [
                s for s in (ch.current_screens or [])
                if str(s) not in scored
            ]
            if isinstance(ch.current_qr_block, dict):
                ch.current_qr_block["screens"] = list(ch.current_screens)
            if self._field_is_simulated(ch.field_id):
                self._manual_or_finish_retarget_sim(
                    ch.field_id,
                    ch,
                    list(ch.current_screens),
                    scored,
                    force=True,
                )
            print(
                f"  [{ch.label}] cylinder hit {sid} — "
                f"{len(remaining_lines)} goal(s) still lit"
            )
            return
        if not decided_wrong:
            ch._cylinder_goal_seq = seq
            # Player is about to load the next action. Skip the 17-frame appear wait.
            ch._next_goal_immediate = True
        else:
            print(f"  [{ch.label}] pass {sid} left the goal area — Wrong")
        self._clear_goal_area_now(ch, current_timestamp)

    def _retry_pass_after_hip_exit(self, ch, sid):
        """Ball left goal without a ≥15° turn — Wrong try, same action stays up."""
        ch._pass_hip_pending = {}
        ch._goal_ball_trail = []
        self._show_goal_area_again(ch, sid)
        print(f"  [{ch.label}] pass {sid} left without direction change — Wrong, same screen, try again")
        if not self._field_is_simulated(ch.field_id):
            return
        sim = (self.simulators or {}).get(ch.field_id)
        if sim is None or getattr(sim, "intended", "") != "hip_out":
            return
        if getattr(sim, "_mode1_live", False):
            sim.begin_mode1_return()
            return
        # Discrete script: jump to the stay-in-goal phase.
        sim._sim_frame = max(int(getattr(sim, "_sim_frame", 0) or 0), 11)

    def _hide_goal_area_for_watch(self, ch, sid):
        """Stop drawing this goal the frame the ball enters. The session stays up."""
        lines = dict(ch.active_goal_lines or {})
        hidden = dict(getattr(ch, "_hidden_goal_lines", None) or {})
        line = lines.pop(str(sid), None)
        if isinstance(line, dict):
            hidden[str(sid)] = line
            ch.active_goal_lines = lines
        ch._hidden_goal_lines = hidden

    def _show_goal_area_again(self, ch, sid):
        """Put the goal back after a failed HIP hold so the same action can be retried."""
        hidden = dict(getattr(ch, "_hidden_goal_lines", None) or {})
        line = hidden.pop(str(sid), None)
        ch._hidden_goal_lines = hidden
        if not isinstance(line, dict):
            return
        lines = dict(ch.active_goal_lines or {})
        lines[str(sid)] = line
        ch.active_goal_lines = lines

    def _pass_goal_line(self, ch, sid):
        """Active or hidden goal segment for this pass mouth."""
        key = str(sid)
        for bag in (
            getattr(ch, "active_goal_lines", None),
            getattr(ch, "_hidden_goal_lines", None),
        ):
            if isinstance(bag, dict) and key in bag:
                line = bag.get(key)
                if isinstance(line, dict):
                    return line
        return None

    def _pass_in_goal(self, ch, sid, xy, radius) -> bool:
        """True while the tracked ball still overlaps this pass mouth's goal paint."""
        line = self._pass_goal_line(ch, sid)
        if not isinstance(line, dict):
            return False
        p0, p1 = line.get("p0"), line.get("p1")
        if p0 is None or p1 is None:
            return False
        reach = max(0.0, float(radius or 0.0))
        action = str(getattr(ch, "current_action", None) or "PASS").upper()
        return bool(
            in_goal_area(
                xy,
                p0,
                p1,
                approach_finish_depth(str(sid), action),
                screen=str(sid),
                radius_x=reach,
                radius_y=reach,
            )
        )

    def _pass_stay_zone_ok(self, ch, sid, xy, radius) -> bool:
        """True while finishing: ball still in the goal paint (no red-zone gate)."""
        return self._pass_in_goal(ch, sid, xy, radius)

    def _advance_pass_hip_watch(self, ch, block, field_balls, action, seq, scored, current_timestamp):
        """After a goal-area hit, track heading every frame (goal paint only).

        Frame 1 in goal locks inbound. Later frames update position. As soon as
        heading changes >15° while still inside the goal area → Correct and
        advance. Leaving the goal area without that turn → Wrong / retry.
        No HIP / red-zone dependency. Missing detections are not exits.
        """
        pending = dict(getattr(ch, "_pass_hip_pending", None) or {})
        if not pending or str(action or "").upper() != "PASS":
            return False
        bodies = []
        for ball in field_balls or []:
            if not isinstance(ball, dict):
                continue
            if not self._field_is_simulated(ch.field_id) and ball.get("simulated"):
                continue
            body = self._ball_sim_body(ball)
            if body is not None:
                bodies.append(body)
        for sid, watch in list(pending.items()):
            anchor = watch.get("anchor") or (0.0, 0.0)
            radius = float(watch.get("radius") or 9.0)
            seen = None
            seen_r = radius
            best_d = None
            # Prefer a ball still in this goal; otherwise nearest tracked exit.
            candidates = []
            for xy, half_w, half_h in bodies:
                reach = max(float(half_w), float(half_h))
                dist = math.hypot(float(xy[0]) - float(anchor[0]), float(xy[1]) - float(anchor[1]))
                if dist > float(PASS_BALL_TRACK_PX):
                    continue
                in_this_goal = self._pass_in_goal(ch, sid, xy, reach)
                candidates.append((0 if in_this_goal else 1, dist, xy, reach))
            if candidates:
                candidates.sort(key=lambda item: (item[0], item[1]))
                _rank, best_d, seen, seen_r = candidates[0]
            tracked = seen is not None and best_d is not None
            if not tracked:
                # One missed frame is not an exit. A gap this long means the
                # ball left while YOLO was busy (Field B joined) — put the goal back.
                now = float(current_timestamp if current_timestamp is not None else time.time())
                miss_since = watch.get("miss_since")
                if miss_since is None:
                    watch["miss_since"] = now
                elif now - float(miss_since) >= float(PASS_HIP_MISS_RESTORE_SEC):
                    ch._pass_hip_pending = pending
                    self._retry_pass_after_hip_exit(ch, sid)
                    return True
                ch._pass_hip_pending = pending
                continue
            watch["miss_since"] = None
            prev = watch.get("prev_xy") or anchor
            step_deg = _pass_heading_from_step(prev[0], prev[1], seen[0], seen[1])
            in_goal = self._pass_in_goal(ch, sid, seen, seen_r)
            inbound = watch.get("inbound_deg")
            if step_deg is not None and inbound is None:
                watch["inbound_deg"] = float(step_deg)
            elif _pass_reverse_latched(
                inbound, prev, seen, in_goal, False
            ):
                watch["dir_changed"] = True
            watch["prev_xy"] = (float(seen[0]), float(seen[1]))
            watch["anchor"] = seen
            watch["radius"] = seen_r
            ch._pass_hip_pending = pending
            if watch.get("dir_changed") and in_goal:
                self._commit_goal_finish(
                    ch, block, sid, "Correct", seq, scored, current_timestamp
                )
                return True
            # Left goal paint with no direction change → Wrong attempt, retry.
            if not in_goal:
                self._retry_pass_after_hip_exit(ch, sid)
                return True
        ch._pass_hip_pending = pending
        return False

    def _ball_hits_active_goal(self, ch, xy, half_w, half_h) -> bool:
        """True when this detection already meets a lit goal area."""
        action = str(getattr(ch, "current_action", None) or "PASS").upper()
        reach = max(float(half_w or 0), float(half_h or 0), 9.0)
        for sid, line in (getattr(ch, "active_goal_lines", None) or {}).items():
            if not isinstance(line, dict):
                continue
            p0, p1 = line.get("p0"), line.get("p1")
            if p0 is None or p1 is None:
                continue
            if in_goal_area(
                xy,
                p0,
                p1,
                approach_finish_depth(str(sid), action),
                screen=str(sid),
                radius_x=reach,
                radius_y=reach,
            ):
                return True
        return False

    def _balls_in_play(self, ch, field_balls):
        """Balls used for Correct finish — Goal Area first, no red-zone logic.

        - If any detection is inside a lit Goal Area, only those balls count
          (outside multi-ball noise is ignored).
        - While a pass watch is pending, also keep the ball nearest each watch
          anchor so leaving the goal can still register Wrong.
        - Before any goal touch, keep normal detections so approach trail /
          first entry still works.

        Removed: red HIP / second-ball / moving-ball / false-spot selection.
        """
        pending = dict(getattr(ch, "_pass_hip_pending", None) or {})
        anchors = []
        for watch in pending.values():
            if not isinstance(watch, dict):
                continue
            anchor = watch.get("anchor") or watch.get("prev_xy")
            if anchor is None:
                continue
            try:
                anchors.append((float(anchor[0]), float(anchor[1])))
            except (TypeError, ValueError, IndexError):
                continue
        in_goal = []
        outside = []
        for ball in field_balls or []:
            if not isinstance(ball, dict):
                continue
            if not self._field_is_simulated(ch.field_id) and ball.get("simulated"):
                continue
            body = self._ball_sim_body(ball)
            if body is None:
                continue
            xy, half_w, half_h = body
            if self._ball_hits_active_goal(ch, xy, half_w, half_h):
                in_goal.append(ball)
                continue
            if anchors:
                near = False
                for ax, ay in anchors:
                    if math.hypot(float(xy[0]) - ax, float(xy[1]) - ay) <= float(
                        PASS_BALL_TRACK_PX
                    ):
                        near = True
                        break
                if near:
                    in_goal.append(ball)
                    continue
            outside.append(ball)
        if in_goal or pending:
            return in_goal
        return outside

    def _publish_goal_if_in_cylinder(self, ch, field_balls, current_timestamp=None):
        """Finish-balls: a ball in the goal scores Correct.

        Pass mouths A1–A6 and B1–B6 hide the goal on entry, then track heading
        every frame. Heading change >15° while still in goal paint → Correct
        (no hold wait, no red HIP zone). Leaving goal paint without that turn
        → Wrong / retry. Multi-goal (HP S3): both cylinders stay lit until each
        is hit. The first hit drops only that cylinder; the session keeps the
        remaining goal(s). The last hit ends the session as before.
        """
        if self.operator_paused or not ch.session_active:
            return
        if str(ch.field_id).upper()[:1] in getattr(self, "_paused_fields", set()):
            return
        block = ch.current_qr_block
        if not isinstance(block, dict) or not block.get("finish_balls"):
            return
        field_balls = self._balls_in_play(ch, field_balls)
        try:
            seq = int(getattr(ch, "_display_seq", 0) or 0)
        except (TypeError, ValueError):
            seq = 0
        scored = set(getattr(ch, "_cylinder_scored_screens", None) or set())
        action = str(ch.current_action or "PASS").upper()
        lines = dict(ch.active_goal_lines or {})
        if self._advance_pass_hip_watch(
            ch, block, field_balls, action, seq, scored, current_timestamp
        ):
            return
        for screen_name, line_data in list(lines.items()):
            if not isinstance(line_data, dict):
                continue
            sid = str(screen_name)
            if sid in scored:
                continue
            p0, p1 = line_data.get("p0"), line_data.get("p1")
            if p0 is None or p1 is None:
                continue
            # Screens 1/6: require real cylinder entry. Other screens keep a
            # small approach band so display can clear ahead of camera lag.
            approach = approach_finish_depth(sid, action)
            trail = list(getattr(ch, "_goal_ball_trail", None) or [])
            next_trail = []
            for ball in field_balls or []:
                center = ball.get("center") if isinstance(ball, dict) else None
                if center is None:
                    continue
                if not self._field_is_simulated(ch.field_id) and ball.get("simulated"):
                    continue
                # Ball detections are in live-frame pixels; mesh/line are SIM 1280×360.
                hit_xy = (float(center[0]), float(center[1]))
                fw = float(getattr(self, "_live_frame_w", 0) or 0)
                fh = float(getattr(self, "_live_frame_h", 0) or 0)
                scale_x = scale_y = 1.0
                if fw > 1.0 and fh > 1.0 and (
                    abs(fw - float(SIM_FRAME_WIDTH)) > 0.5
                    or abs(fh - float(SIM_FRAME_HEIGHT)) > 0.5
                ):
                    scale_x = float(SIM_FRAME_WIDTH) / fw
                    scale_y = float(SIM_FRAME_HEIGHT) / fh
                    hit_xy = (hit_xy[0] * scale_x, hit_xy[1] * scale_y)
                half_w, half_h = 9.0, 9.0
                bbox = ball.get("bbox") if isinstance(ball, dict) else None
                if bbox and len(bbox) >= 4:
                    try:
                        half_w = abs(float(bbox[2]) - float(bbox[0])) * 0.5 * scale_x
                        half_h = abs(float(bbox[3]) - float(bbox[1])) * 0.5 * scale_y
                    except (TypeError, ValueError):
                        half_w, half_h = 9.0, 9.0
                # Distance from the box center to each edge. Cap a broken box.
                half_w = max(4.0, min(48.0, float(half_w)))
                half_h = max(4.0, min(48.0, float(half_h)))
                samples = [hit_xy]
                nearest = None
                nearest_d = 1e9
                for prev in trail:
                    try:
                        dist = math.hypot(float(prev[0]) - hit_xy[0], float(prev[1]) - hit_xy[1])
                    except (TypeError, ValueError, IndexError):
                        continue
                    if dist < nearest_d:
                        nearest, nearest_d = prev, dist
                # Fast balls can cross the mesh between frames. Sample that flight.
                if nearest is not None and 2.0 < nearest_d <= PASS_BALL_JUMP_PX:
                    px, py = float(nearest[0]), float(nearest[1])
                    for frac in (0.25, 0.5, 0.75):
                        samples.append((
                            px + frac * (hit_xy[0] - px),
                            py + frac * (hit_xy[1] - py),
                        ))
                next_trail.append(hit_xy)
                hit = False
                for sample in samples:
                    if in_goal_area(
                        sample,
                        p0,
                        p1,
                        approach,
                        screen=sid,
                        radius_x=half_w,
                        radius_y=half_h,
                    ):
                        hit = True
                        break
                if not hit:
                    continue
                if _pass_needs_hip_watch(action, sid, block):
                    if sid in (getattr(ch, "_pass_hip_pending", None) or {}):
                        break
                    reach = max(half_w, half_h)
                    contact = hit_xy
                    for sample in samples:
                        if not in_goal_area(
                            sample,
                            p0,
                            p1,
                            approach,
                            screen=sid,
                            radius_x=half_w,
                            radius_y=half_h,
                        ):
                            continue
                        contact = sample
                        break
                    # First recognized inbound heading (>=1 deg any angle) from approach.
                    inbound_deg = None
                    if nearest is not None:
                        inbound_deg = _pass_heading_from_step(
                            nearest[0], nearest[1], contact[0], contact[1]
                        )
                    pending = dict(getattr(ch, "_pass_hip_pending", None) or {})
                    pending[sid] = {
                        "anchor": contact,
                        "prev_xy": (float(contact[0]), float(contact[1])),
                        "radius": reach,
                        "inbound_deg": (
                            float(inbound_deg) if inbound_deg is not None else None
                        ),
                        "dir_changed": False,
                    }
                    ch._pass_hip_pending = pending
                    ch._goal_ball_trail = []
                    self._hide_goal_area_for_watch(ch, sid)
                    break
                self._commit_goal_finish(
                    ch, block, sid, "Correct", seq, scored, current_timestamp
                )
                return
            ch._goal_ball_trail = next_trail[-8:]

    def process_dual_fields_frame(self, frame, current_timestamp):
        self.tracker.increment_frame_count()
        try:
            self._live_frame_h, self._live_frame_w = frame.shape[:2]
        except Exception:
            self._live_frame_w = float(SIM_FRAME_WIDTH)
            self._live_frame_h = float(SIM_FRAME_HEIGHT)
        frame, balls, players, hips = self._detections_for_frame(frame, current_timestamp)

        for fid, ch in self.channels.items():
            if not self._field_is_active(fid):
                continue
            hip = hips.get(fid, (None, None))
            into_session = bool(ch.session_active)
            sx, sy = self._append_frame_data(ch, balls, players, hip, current_timestamp, into_session)
            if sx is not None and sy is not None:
                cv2.circle(frame, (int(sx), int(sy)), 6, COLOR_HIP, -1)
                cv2.putText(frame, f"HIP {fid}", (int(sx) - 20, int(sy) - 10),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.45, COLOR_HIP, 1)
            if into_session:
                ch.session_fps_sum += self.tracker.current_fps
            self._schedule_live_display(ch)

        self.frame_counter += 1
        self.tracker.update_fps()
        frame = self.draw_all_annotations(frame, balls, players)
        return frame

    def _read_image_action_cue(self):
        """Optional PASS cue from image-based smart player (teammate flash)."""
        try:
            if not os.path.isfile(IMAGE_ACTION_CUE_FILE):
                return None
            with open(IMAGE_ACTION_CUE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return None
            return data
        except Exception:
            return None

    def _image_cue_for_field(self, cue, field_id):
        """Synthetic action detection from image player cue file.

        When CAMERA_QR_ENABLED is False, always returns a detection dict
        (empty when no active cue) so camera QR is never used.
        """
        empty = {
            "raw": "",
            "action": "",
            "screens": [],
            "keypoints": [],
            "bbox": None,
        }
        if not cue:
            return empty if not CAMERA_QR_ENABLED else None
        # Stale cue (player crashed / hung): ignore after the cue age window.
        # finish_balls keeps a longer window; plain cues expire at 5s unless the
        # smart player heartbeat refreshes the timestamp during a join opening.
        try:
            ts = float(cue.get("timestamp") or 0)
            if ts and (time.time() - ts) > 3.0 and not cue.get("active"):
                return empty if not CAMERA_QR_ENABLED else None
            if ts and (time.time() - ts) > _image_cue_stale_sec(cue):
                return empty if not CAMERA_QR_ENABLED else None
        except Exception:
            pass
        if not cue.get("active"):
            return empty
        fields = cue.get("fields") or {}
        entry = fields.get(str(field_id).upper()) or fields.get(str(field_id))
        if not entry:
            return empty
        action = str(entry.get("action") or "PASS").strip().upper()
        screens = entry.get("screens") or []
        if isinstance(screens, str):
            screens = [s.strip() for s in screens.split(",") if s.strip()]
        else:
            screens = [str(s).strip() for s in screens if s is not None and str(s).strip()]
        if not action or not screens:
            return empty
        seq = cue.get("seq", 0)
        if entry.get("seq") is not None:
            try:
                seq = int(entry.get("seq"))
            except (TypeError, ValueError):
                seq = cue.get("seq", 0)
        raw = f"IMAGE|{seq}|{action}|{','.join(screens)}"
        def _field_int(key):
            if entry.get(key) is None:
                return None
            try:
                return int(entry.get(key))
            except (TypeError, ValueError):
                return None

        test_num = _field_int("test_num")
        action_in_set = _field_int("action_in_set")
        if test_num is not None or action_in_set is not None:
            # Same seq must not restart the field that is still on this action.
            raw += f"|t{0 if test_num is None else test_num}|a{0 if action_in_set is None else action_in_set}"

        def _field_float(key):
            if entry.get(key) is None:
                return None
            try:
                return float(entry.get(key))
            except (TypeError, ValueError):
                return None

        def _cue_float(key):
            if cue.get(key) is None:
                return None
            try:
                return float(cue.get(key))
            except (TypeError, ValueError):
                return None

        return {
            "raw": raw,
            "action": action,
            "screens": screens,
            "keypoints": [],
            "bbox": None,
            "on_sec": _field_float("on_sec") if _field_float("on_sec") is not None else _cue_on_sec(cue),
            "efficiency_max_sec": _field_float("efficiency_max_sec"),
            "budget_elapsed_sec": (
                _field_float("budget_elapsed_sec")
                if _field_float("budget_elapsed_sec") is not None
                else _cue_float("budget_elapsed_sec")
            ),
            "budget_total_sec": (
                _field_float("budget_total_sec")
                if _field_float("budget_total_sec") is not None
                else _cue_float("budget_total_sec")
            ),
            "action_in_set": _field_int("action_in_set"),
            "actions_in_set": _field_int("actions_in_set"),
            "test_num": _field_int("test_num"),
            "seq": seq,
        }

    def _force_end_image_cue_sessions(self, current_time_str, current_timestamp):
        """Arm keypoint clear after end delay (25f shift + 14f camera lag @ 30 FPS).

        Player sets force_end when the pass image is cleared. Clear is delayed so
        keypoints match pass as seen in the saved camera video.
        """
        end_off = _end_offset_seconds()
        end_frames = _end_offset_frames()
        for fid, ch in self.channels.items():
            if not self._field_is_active(fid):
                continue
            with self.session_lock:
                if ch.pending_start:
                    ch.pending_start = None
                    ch.pending_start_time = 0
                ch.keypoint_hold_frames = 0
                ch.keypoint_frames_shown = 0
                ch.keypoint_clear_armed = False
                ch.keypoint_hold_until = 0.0
                if not ch.session_active:
                    continue
                if ch.pending_end:
                    continue  # already armed (force_end sticky until next cue)
                ch.pending_end = True
                ch.pending_end_time = float(current_timestamp) + float(end_off)
                ch.pending_end_time_str = add_offset_to_time(current_time_str, end_off)
                print(
                    f"[{ch.label}] force_end/cue OFF → clear keypoints in "
                    f"{end_frames}f ({end_off:.3f}s)"
                )

    def process_qr_detection(self, frame, current_time_str, current_timestamp):
        """Drive sessions from image_action_cue.json (camera QR decode disabled)."""
        # Pick up Field A → Field B phase switches from players_fields.json
        last = float(getattr(self, "_last_active_fields_sync", 0) or 0)
        if (current_timestamp - last) >= 0.5:
            self._last_active_fields_sync = float(current_timestamp)
            try:
                self._sync_active_fields_for_phase()
            except Exception as exc:
                print(f"[FIELDS] sync error: {exc}")
        # Pass 1: cue file only when CAMERA_QR_ENABLED is False
        detected = {}
        image_cue = self._read_image_action_cue()
        # Image-cue sessions are started/ended on the main saved-video loop
        # (_tick_image_cue_frame_sync). Screen thread must not arm wall-clock
        # pending_end (gap 0.5s cancelled the 39f clear delay).
        if not CAMERA_QR_ENABLED:
            for fid, ch in self.channels.items():
                if not self._field_is_active(fid):
                    detected[fid] = {
                        "raw": "",
                        "action": "",
                        "screens": [],
                        "keypoints": [],
                        "bbox": None,
                    }
                    continue
                cue_hit = self._image_cue_for_field(image_cue, fid)
                detected[fid] = cue_hit if cue_hit is not None else {
                    "raw": "",
                    "action": "",
                    "screens": [],
                    "keypoints": [],
                    "bbox": None,
                }
            return frame

        if (
            not CAMERA_QR_ENABLED
            and isinstance(image_cue, dict)
            and image_cue.get("force_end")
        ):
            self._force_end_image_cue_sessions(current_time_str, current_timestamp)
        for fid, ch in self.channels.items():
            if not self._field_is_active(fid):
                detected[fid] = {
                    "raw": "",
                    "action": "",
                    "screens": [],
                    "keypoints": [],
                    "bbox": None,
                }
                continue
            cue_hit = self._image_cue_for_field(image_cue, fid)
            if cue_hit is not None:
                detected[fid] = cue_hit
                continue
            # Legacy camera QR path (only if CAMERA_QR_ENABLED)
            roi = self.qr_rois.get(fid) or ch.qr_roi
            raw_data, bbox = detect_qr_in_roi(frame, roi)
            action, screens, keypoints = parse_qr_data(raw_data) if raw_data else ("", [], [])
            detected[fid] = {
                "raw": raw_data,
                "action": action,
                "screens": screens,
                "keypoints": keypoints,
                "bbox": bbox,
            }

        # Pass 2: flicker / missing handling
        new_qr_fields = []
        for fid, ch in self.channels.items():
            if not self._field_is_active(fid):
                continue
            raw_data = detected[fid]["raw"]
            action = detected[fid]["action"]
            screens = detected[fid]["screens"]

            if raw_data:
                ch.qr_state["missing_since"] = None
                if (
                    ch.pending_end
                    and ch.qr_state["last_raw_data"] is not None
                    and raw_data == ch.qr_state["last_raw_data"]
                ):
                    ch.pending_end = False
            elif ch.current_qr_block or ch.session_active or ch.pending_start:
                if ch.qr_state["missing_since"] is None:
                    ch.qr_state["missing_since"] = current_timestamp
            else:
                ch.qr_state["missing_since"] = None

            cooldown = 0.0 if not CAMERA_QR_ENABLED else ch.qr_state["cooldown"]
            is_new_qr = (
                raw_data and raw_data != ch.qr_state["last_raw_data"] and action and screens and
                (current_timestamp - ch.qr_state["last_detection_time"] >= cooldown)
            )
            if is_new_qr:
                new_qr_fields.append(fid)

        # Shared action index: late Field B must JOIN peer's S{n}, not bump to S{n+1}
        # But never re-join a block this field already finished (SF-60N A duplicate / B skip).
        join_by_field = {}
        for fid in new_qr_fields:
            ch = self.channels[fid]
            peer = self._peer_channel(ch)
            if peer is None:
                continue
            if peer.field_id in new_qr_fields and not peer.session_active and not peer.pending_start:
                continue
            info = self._peer_join_info(ch, current_timestamp)
            if info and info.get("block_id"):
                join_by_field[fid] = info

        starters = [fid for fid in new_qr_fields if fid not in join_by_field]
        shared_num = None
        if starters:
            self.shared_action_index = max(
                int(getattr(self, "shared_action_index", 0) or 0) + 1,
                max(
                    (ch.block_counter for fid, ch in self.channels.items() if self._field_is_active(fid)),
                    default=0,
                ) + 1,
            )
            shared_num = self.shared_action_index
            for fid, sim in self.simulators.items():
                if self._field_is_active(fid):
                    sim.outcome_index = max(int(getattr(sim, "outcome_index", 0) or 0), shared_num - 1)

        for fid in new_qr_fields:
            ch = self.channels[fid]
            info = detected[fid]
            with self.session_lock:
                # New QR while active: end this field AND peer on the same action so
                # the peer cannot invite a re-join of the just-finished block.
                if ch.session_active:
                    self._end_paired_sessions_now(current_time_str, current_timestamp, ch)
                ch.pending_start = None
                ch.pending_end = False

            if ch.current_qr_block:
                ch.qr_blocks.append(ch.current_qr_block.copy())
                ch.current_qr_block = None

            join = join_by_field.get(fid)
            if join and self._field_completed_block(ch, join.get("block_id")):
                join = None

            if join:
                block_id = join["block_id"]
                ch.block_counter = self._parse_block_num(block_id)
                paired_start = join.get("paired_session_start")
                paired_offset = join.get("offset_start_time_str")
            else:
                if shared_num is None:
                    self.shared_action_index = max(
                        int(getattr(self, "shared_action_index", 0) or 0) + 1,
                        max(
                            (c.block_counter for f, c in self.channels.items() if self._field_is_active(f)),
                            default=0,
                        ) + 1,
                    )
                    shared_num = self.shared_action_index
                    for f, sim in self.simulators.items():
                        if self._field_is_active(f):
                            sim.outcome_index = max(
                                int(getattr(sim, "outcome_index", 0) or 0), shared_num - 1
                            )
                ch.block_counter = int(shared_num)
                block_id = f"S{shared_num}"
                paired_start = None
                paired_offset = None
                peer = self._peer_channel(ch)
                # Peer still stuck on a previous action → end it so both can align
                if peer and peer.session_active and peer.current_block_id != block_id:
                    with self.session_lock:
                        if peer.session_active:
                            self._end_session_locked(current_time_str, current_timestamp, peer)
                if peer and peer.pending_start and peer.pending_start.get("block_id") == block_id:
                    paired_start = float(peer.pending_start_time)
                    paired_offset = peer.pending_start.get("offset_start_time_str")

            ch.qr_state["last_raw_data"] = info["raw"]
            ch.qr_state["last_detection_time"] = current_timestamp
            ch.qr_state["detection_count"] += 1
            ch.qr_state["missing_since"] = None
            self.schedule_session_start(
                info["action"], info["screens"], info["keypoints"],
                block_id, current_time_str, current_timestamp, ch,
                paired_session_start=paired_start,
                paired_offset_str=paired_offset,
                on_sec=info.get("on_sec"),
            )

            bbox = info["bbox"]
            if bbox is not None and len(bbox) > 0 and self.visualization_enabled:
                pts = bbox[0].astype(int)
                cv2.polylines(frame, [pts], True, COLOR_QR, 2)
                cv2.putText(frame, f"QR {fid} {display_content_action_id(block_id)}", (pts[0][0], max(20, pts[0][1] - 8)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.5, COLOR_QR, 1)

        # Pass 3: end sessions / max duration (fields that did not just start)
        for fid, ch in self.channels.items():
            if not self._field_is_active(fid):
                continue
            if fid in new_qr_fields:
                continue
            raw_data = detected[fid]["raw"]
            # Image-cue: clear keypoints 25 frames after pass/teammate cue goes OFF.
            if (
                not CAMERA_QR_ENABLED
                and not raw_data
                and ch.session_active
                and not ch.pending_end
            ):
                end_off = _end_offset_seconds()
                ch.pending_end = True
                ch.pending_end_time = current_timestamp + end_off
                ch.pending_end_time_str = add_offset_to_time(
                    current_time_str, end_off
                )
                print(
                    f"[{ch.label}] cue OFF → clear keypoints in "
                    f"{_end_offset_frames()}f ({end_off:.3f}s)"
                )
                continue
            # Camera-QR mode: end after QR disappears (debounced).
            if (
                CAMERA_QR_ENABLED
                and not raw_data
                and ch.current_qr_block
                and not ch.pending_end
                and ch.qr_state["missing_since"] is not None
                and (current_timestamp - ch.qr_state["missing_since"]) >= QR_DISAPPEAR_DEBOUNCE
            ):
                self.schedule_session_end(current_time_str, current_timestamp, ch)
            elif (
                ch.session_active
                and not ch.pending_end
                and (current_timestamp - ch.session_start_timestamp) > MAX_SESSION_DURATION
            ):
                self._execute_end(current_time_str, current_timestamp, ch)
                ch.pending_end = False

        return frame

    # ---- Camera capture threads ----
    def capture_screen(self):
        with mss.mss() as sct:
            while self.screen_capture_running:
                try:
                    img = sct.grab(self.screen_monitor)
                    frame = np.array(img)
                    frame = cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
                    current_time_str = get_current_time_ms()
                    current_timestamp = time.time()
                    paused = read_pause_setting()
                    if paused:
                        if not self.operator_paused:
                            self._freeze_for_pause()
                        time.sleep(1.0 / 30.0)
                        continue
                    if self.operator_paused:
                        self._unfreeze_after_pause()
                    self.check_pending(current_timestamp, current_time_str)
                    frame = self.process_qr_detection(frame, current_time_str, current_timestamp)
                    time.sleep(1.0 / 30.0)
                except Exception as e:
                    time.sleep(0.1)

    def capture_stream(self, cam_name, url):
        while self.camera_running:
            try:
                cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                if not cap.isOpened():
                    time.sleep(2)
                    continue
                while self.camera_running:
                    ret, frame = cap.read()
                    if not ret:
                        break

                    h, w = frame.shape[:2]
                    target_h = 360
                    target_w = int(w * target_h / h)
                    frame = cv2.resize(frame, (target_w, target_h))

                    with self.frame_locks[cam_name]:
                        self.frame_buffers[cam_name] = frame
                        seqs = getattr(self, "_frame_seq", None)
                        if seqs is None:
                            seqs = {}
                            self._frame_seq = seqs
                        seqs[cam_name] = int(seqs.get(cam_name) or 0) + 1
                    try:
                        while self.frame_queues[cam_name].qsize() >= 2:
                            self.frame_queues[cam_name].get_nowait()
                        self.frame_queues[cam_name].put_nowait(frame)
                    except:
                        pass
                cap.release()
                time.sleep(2)
            except:
                time.sleep(2)

    def get_frames(self):
        frames = {}
        seen = {}
        fresh = False
        for cam in self.cameras:
            try:
                frames[cam] = self.frame_queues[cam].get_nowait()
                fresh = True
            except queue.Empty:
                with self.frame_locks[cam]:
                    if self.frame_buffers[cam] is not None:
                        frames[cam] = self.frame_buffers[cam]
                    else:
                        self._frames_are_new = False
                        return None, None
            with self.frame_locks[cam]:
                seqs = getattr(self, "_frame_seq", None) or {}
                seen[cam] = int(seqs.get(cam) or 0)
        last = getattr(self, "_frames_seen_seq", None) or {}
        if seen != last:
            fresh = True
            self._frames_seen_seq = seen
        self._frames_are_new = fresh
        return frames.get("camera-1"), frames.get("camera-8")

    def stitch_frames(self, left, right):
        if left is None or right is None:
            return None
        h_l, w_l = left.shape[:2]
        h_r, w_r = right.shape[:2]
        if h_l != h_r:
            target_h = min(h_l, h_r)
            if h_l != target_h:
                scale = target_h / h_l
                left = cv2.resize(left, (int(w_l * scale), target_h))
            if h_r != target_h:
                scale = target_h / h_r
                right = cv2.resize(right, (int(w_r * scale), target_h))
        return np.hstack([left, right])

    def _viz_window_closed(self) -> bool:
        """True when the user closed the feed with the window X (or it is gone)."""
        if not self.window_created:
            return False
        # Fresh namedWindow / imshow often reports not-visible for a few frames.
        if time.time() < float(getattr(self, "_viz_open_grace_until", 0.0) or 0.0):
            return False
        try:
            visible = cv2.getWindowProperty(self.window_name, cv2.WND_PROP_VISIBLE)
            # OpenCV: <1 means hidden/closed; some builds return -1 after destroy.
            if visible >= 1:
                self._viz_seen_visible = True
                return False
            # Only trust "closed" after we have seen the window visible once.
            if not getattr(self, "_viz_seen_visible", False):
                return False
            return True
        except Exception:
            return bool(getattr(self, "_viz_seen_visible", False))

    def _persist_visualization_off(self):
        """Keep the feed closed after the user hits X (do not reopen next frame)."""
        try:
            os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
            tmp = VIZ_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"A": False, "B": False}, separators=(",", ":")))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, VIZ_FILE)
        except Exception:
            pass

    def _on_viz_window_closed_by_user(self):
        self.visualization_fields = {"A": False, "B": False}
        self.visualization_enabled = False
        self.window_created = False
        self._viz_seen_visible = False
        self._viz_open_grace_until = 0.0
        self._persist_visualization_off()
        self._close_viz_window()
        print("Camera feed closed (X) — visualization off")

    def _mask_visualization_half(self, frame):
        """Black out halves the operator did not enable (Area A / Area B)."""
        if frame is None:
            return frame
        # Sim Mode 1 is dragged on this window. A half that is simulating must
        # stay visible even when only the other field's camera view was opened.
        want_a = bool((self.visualization_fields or {}).get("A")) or self._field_is_simulated("A")
        want_b = bool((self.visualization_fields or {}).get("B")) or self._field_is_simulated("B")
        if want_a and want_b:
            return frame
        if not want_a and not want_b:
            return frame
        h, w = frame.shape[:2]
        mid = w // 2
        out = frame.copy()
        if not want_a:
            out[:, :mid] = 0
        if not want_b:
            out[:, mid:] = 0
        return out

    def show_frame(self, frame):
        if not self.visualization_enabled:
            return

        if self.window_created and self._viz_window_closed():
            self._on_viz_window_closed_by_user()
            return

        if not self.window_created:
            try:
                cv2.namedWindow(self.window_name, cv2.WINDOW_NORMAL)
                cv2.resizeWindow(self.window_name, DISPLAY_WIDTH, DISPLAY_HEIGHT)
                cv2.moveWindow(self.window_name, 100, 100)
                cv2.setMouseCallback(self.window_name, self._on_viz_mouse)
                self.window_created = True
                self._viz_seen_visible = False
                self._viz_open_grace_until = time.time() + 2.0
            except Exception as exc:
                print(f"Could not open camera feed window: {exc}")
                return

        frame = self._mask_visualization_half(frame)
        h, w = frame.shape[:2]
        scale = min(DISPLAY_WIDTH / w, DISPLAY_HEIGHT / h)
        new_w, new_h = int(w * scale), int(h * scale)
        display_frame = cv2.resize(frame, (new_w, new_h))

        canvas = getattr(self, "_viz_canvas", None)
        if canvas is None or canvas.shape[0] != DISPLAY_HEIGHT or canvas.shape[1] != DISPLAY_WIDTH:
            canvas = np.zeros((DISPLAY_HEIGHT, DISPLAY_WIDTH, 3), dtype=np.uint8)
            self._viz_canvas = canvas
        else:
            canvas.fill(0)
        x_offset = (DISPLAY_WIDTH - new_w) // 2
        y_offset = (DISPLAY_HEIGHT - new_h) // 2
        canvas[y_offset:y_offset+new_h, x_offset:x_offset+new_w] = display_frame
        self._viz_layout = {
            "frame_w": float(w),
            "frame_h": float(h),
            "scale": float(scale),
            "x_offset": int(x_offset),
            "y_offset": int(y_offset),
            "new_w": int(new_w),
            "new_h": int(new_h),
        }

        try:
            cv2.imshow(self.window_name, canvas)
            cv2.waitKey(1)
        except Exception:
            self._on_viz_window_closed_by_user()
            return
        if self._viz_window_closed():
            self._on_viz_window_closed_by_user()

    def _canvas_to_sim_xy(self, mx, my):
        """Map OpenCV window pixels to SIM 1280×360 stitch coordinates."""
        layout = getattr(self, "_viz_layout", None) or {}
        try:
            scale = float(layout.get("scale") or 0)
            fw = float(layout.get("frame_w") or 0)
            fh = float(layout.get("frame_h") or 0)
            x0 = float(layout.get("x_offset") or 0)
            y0 = float(layout.get("y_offset") or 0)
        except (TypeError, ValueError):
            return None
        if scale <= 0 or fw <= 1 or fh <= 1:
            return None
        fx = (float(mx) - x0) / scale
        fy = (float(my) - y0) / scale
        if fx < 0 or fy < 0 or fx >= fw or fy >= fh:
            return None
        return (
            fx * float(SIM_FRAME_WIDTH) / fw,
            fy * float(SIM_FRAME_HEIGHT) / fh,
        )

    def _mode1_sim_at_xy(self, sim_x, sim_y, grab_only=False):
        """Pick the Mode 1 field under the pointer, or the nearest grabbed ball."""
        if int(getattr(self, "simulator_score_mode", SIM_SCORE_MODE_PASS) or 0) != SIM_SCORE_MODE_FAIL:
            return None
        mid = float(SIM_FRAME_WIDTH) * 0.5
        fid = "A" if float(sim_x) < mid else "B"
        if not self._field_is_simulated(fid):
            return None
        sim = (self.simulators or {}).get(fid)
        if sim is None or not getattr(sim, "always_fail", False):
            return None
        # Mode 1 ball sits at home before the action arms. It still has to be grabbable.
        if getattr(sim, "parked", False):
            return None
        if not (
            getattr(sim, "active", False)
            or getattr(sim, "late_phase", False)
            or getattr(sim, "always_fail", False)
        ):
            return None
        if not grab_only:
            return sim
        bx, by = sim.last_ball or sim.BALL_HOME
        if math.hypot(float(sim_x) - float(bx), float(sim_y) - float(by)) <= 48.0:
            return sim
        return None

    def _on_viz_mouse(self, event, x, y, flags, param):
        """Mode 1: hold left click near the ball to drag it; release leaves it still."""
        point = self._canvas_to_sim_xy(x, y)
        if point is None:
            if event == cv2.EVENT_LBUTTONUP:
                grabbed = getattr(self, "_mouse_grab_sim", None)
                if grabbed is not None:
                    grabbed._mouse_grabbed = False
                self._mouse_grab_sim = None
            return
        sim_x, sim_y = point
        if event == cv2.EVENT_LBUTTONDOWN:
            sim = self._mode1_sim_at_xy(sim_x, sim_y, grab_only=True)
            if sim is None:
                return
            self._mouse_grab_sim = sim
            sim._mouse_grabbed = True
            sim.set_manual_ball_xy(sim_x, sim_y)
            return
        if event == cv2.EVENT_MOUSEMOVE and (flags & cv2.EVENT_FLAG_LBUTTON):
            sim = getattr(self, "_mouse_grab_sim", None)
            if sim is None:
                sim = self._mode1_sim_at_xy(sim_x, sim_y, grab_only=True)
                if sim is None:
                    return
                self._mouse_grab_sim = sim
                sim._mouse_grabbed = True
            # Keep the drag on the field that owns the ball.
            mid = float(SIM_FRAME_WIDTH) * 0.5
            if sim.field_id == "A":
                sim_x = min(sim_x, mid - 1.0)
            else:
                sim_x = max(sim_x, mid)
            sim.set_manual_ball_xy(sim_x, sim_y)
            return
        if event == cv2.EVENT_LBUTTONUP:
            sim = getattr(self, "_mouse_grab_sim", None)
            if sim is not None:
                sim._mouse_grabbed = False
                mid = float(SIM_FRAME_WIDTH) * 0.5
                if sim.field_id == "A":
                    sim_x = min(sim_x, mid - 1.0)
                else:
                    sim_x = max(sim_x, mid)
                sim.set_manual_ball_xy(sim_x, sim_y)
            self._mouse_grab_sim = None

    def _close_viz_window(self):
        """Force-close the OpenCV feed so it cannot stick on screen after stop."""
        try:
            try:
                cv2.destroyWindow(self.window_name)
            except Exception:
                pass
            try:
                cv2.destroyAllWindows()
            except Exception:
                pass
            # HighGUI needs several pump cycles on Windows before the HWND dies.
            for _ in range(8):
                try:
                    cv2.waitKey(1)
                except Exception:
                    break
        except Exception:
            pass
        self.window_created = False
        self._viz_seen_visible = False
        self._viz_open_grace_until = 0.0

    def destroy_window(self):
        self._close_viz_window()

    def _stop_requested(self) -> bool:
        """True when app.py asked this process to exit (before force-kill)."""
        try:
            if os.path.isfile(STOP_CAMERA_FILE):
                try:
                    os.remove(STOP_CAMERA_FILE)
                except Exception:
                    pass
                return True
        except Exception:
            pass
        return False

    def _save_stop_requested(self) -> bool:
        """True when player/UI asked to close the MP4 while keeping camera briefly."""
        try:
            return os.path.isfile(STOP_SAVE_FILE)
        except Exception:
            return False

    def _apply_visualization_setting(self):
        new_fields = read_visualization_fields()
        prev = getattr(self, "visualization_fields", None) or {"A": False, "B": False}
        if (
            bool(new_fields.get("A")) == bool(prev.get("A"))
            and bool(new_fields.get("B")) == bool(prev.get("B"))
        ):
            return
        self.visualization_fields = {
            "A": bool(new_fields.get("A")),
            "B": bool(new_fields.get("B")),
        }
        self.visualization_enabled = bool(
            self.visualization_fields["A"] or self.visualization_fields["B"]
        )
        print(
            "Visualization: "
            f"A={'ON' if self.visualization_fields['A'] else 'OFF'} "
            f"B={'ON' if self.visualization_fields['B'] else 'OFF'}"
        )
        if not self.visualization_enabled:
            self._close_viz_window()
        else:
            # Toggle ON while already running — force a fresh pop-up next frame.
            self.window_created = False
            self._viz_seen_visible = False
            self._viz_open_grace_until = 0.0

    def _freeze_for_pause(self):
        with self._pause_lock:
            if self.operator_paused:
                return
            self.operator_paused = True
            self._pause_started_at = time.time()
            for ch in self.channels.values():
                if ch.analysis_timer:
                    ch.analysis_timer.cancel()
                    started = ch.analysis_started_at or self._pause_started_at
                    ch._paused_analysis_remaining = max(
                        0.05, LATE_ANALYSIS_DELAY - (self._pause_started_at - started)
                    )
                    ch.analysis_timer = None
            print("PAUSED — detection, analysis, and saving frozen")

    def _unfreeze_after_pause(self):
        with self._pause_lock:
            if not self.operator_paused:
                return
            dt = time.time() - (self._pause_started_at or time.time())
            for ch in self.channels.values():
                if ch.pending_start:
                    ch.pending_start_time += dt
                    offset = ch.pending_start.get("offset_start_time_str")
                    if offset:
                        ch.pending_start["offset_start_time_str"] = add_offset_to_time(offset, dt)
                if ch.pending_end:
                    ch.pending_end_time += dt
                    end_str = getattr(ch, "pending_end_time_str", "")
                    if end_str:
                        ch.pending_end_time_str = add_offset_to_time(end_str, dt)
                if ch.session_active:
                    ch.session_start_timestamp += dt
                current_block = getattr(ch, "current_qr_block", None)
                if current_block and current_block.get("start_time"):
                    current_block["start_time"] = add_offset_to_time(current_block["start_time"], dt)
                if ch.between_sessions_active and ch.between_session_start_ts:
                    ch.between_session_start_ts += dt
                between_start = getattr(ch, "between_session_start_time", None)
                if between_start:
                    ch.between_session_start_time = add_offset_to_time(between_start, dt)
                last_det = (getattr(ch, "qr_state", None) or {}).get("last_detection_time")
                if last_det:
                    ch.qr_state["last_detection_time"] = last_det + dt
                if ch._paused_analysis_remaining is not None:
                    field_id = ch.field_id
                    remaining = ch._paused_analysis_remaining
                    ch.analysis_started_at = time.time()
                    ch.analysis_timer = threading.Timer(
                        remaining, lambda fid=field_id: self._perform_late_analysis(fid)
                    )
                    ch.analysis_timer.daemon = True
                    ch.analysis_timer.start()
                    ch._paused_analysis_remaining = None
            for simulator_fid, simulator in self.simulators.items():
                if not self._field_is_active(simulator_fid):
                    continue
                if getattr(simulator, "start_ts", 0):
                    simulator.start_ts += dt
                if getattr(simulator, "late_start_ts", 0):
                    simulator.late_start_ts += dt
            self.operator_paused = False
            self._pause_started_at = 0
            print("RESUMED — continuing from the pause point")

    def _apply_simulation_setting(self):
        new_fields = read_simulation_fields()
        old_fields = dict(getattr(self, "simulation_fields", {}) or {})
        new_mode = read_simulator_score_mode()
        old_mode = int(getattr(self, "simulator_score_mode", SIM_SCORE_MODE_PASS) or SIM_SCORE_MODE_PASS)
        fields_changed = new_fields != old_fields
        mode_changed = new_mode != old_mode
        if not fields_changed and not mode_changed:
            return
        self.simulation_fields = new_fields
        self.simulation_enabled = bool(new_fields.get("A") or new_fields.get("B"))
        self.simulator_score_mode = new_mode
        self._sync_simulator_partner_mode()
        if fields_changed:
            print(
                "Arena simulation: "
                f"A={'ON' if new_fields.get('A') else 'OFF'} "
                f"B={'ON' if new_fields.get('B') else 'OFF'}"
            )
        if mode_changed:
            print(
                "Simulator score mode: "
                f"{new_mode} "
                f"({'fail unlock' if new_mode == SIM_SCORE_MODE_FAIL else 'always unlock'})"
            )
        for fid in ("A", "B"):
            now_on = bool(new_fields.get(fid))
            was_on = bool(old_fields.get(fid))
            if now_on == was_on:
                continue
            sim = self.simulators.get(fid)
            if sim is None:
                continue
            if now_on:
                ch = self.channels.get(fid)
                block = ch.current_qr_block if ch is not None else None
                if (
                    ch is not None
                    and self._field_is_active(fid)
                    and ch.session_active
                    and isinstance(block, dict)
                ):
                    sim.start_action(
                        ch.current_action,
                        ch.current_screens,
                        finish_balls=bool(block.get("finish_balls")),
                        action_in_set=block.get("action_in_set") or 0,
                        actions_in_set=block.get("actions_in_set") or 0,
                        test_num=block.get("test_num") or 0,
                    )
                else:
                    # Sim was parked while this field was off. Turning it on
                    # must show a ball before the next action arms.
                    sim.parked = False
                    if int(new_mode) == SIM_SCORE_MODE_FAIL:
                        sim.always_fail = True
                        sim.always_correct = False
                        sim.intended = "manual"
                        sim.active = True
                        sim.action = sim.action or "PASS"
                        sim.last_ball = sim.BALL_HOME
                        sim.start_xy = sim.BALL_HOME
            else:
                sim.stop()
                ch = self.channels.get(fid)
                if ch is not None:
                    # Dropping the simulator must not score the ball it left behind.
                    ch._cylinder_goal_seq = getattr(ch, "_display_seq", None)
        if mode_changed and new_mode == SIM_SCORE_MODE_FAIL:
            for fid in ("A", "B"):
                if not new_fields.get(fid) or not self._field_is_active(fid):
                    continue
                sim = self.simulators.get(fid)
                if sim is None:
                    continue
                ch = self.channels.get(fid)
                block = getattr(ch, "current_qr_block", None) if ch is not None else None
                if ch is not None and getattr(ch, "session_active", False) and isinstance(block, dict):
                    sim.start_action(
                        getattr(ch, "current_action", None) or block.get("action") or "PASS",
                        list(getattr(ch, "current_screens", None) or block.get("screens") or []),
                        finish_balls=bool(block.get("finish_balls")),
                        action_in_set=block.get("action_in_set") or 0,
                        actions_in_set=block.get("actions_in_set") or 0,
                        test_num=block.get("test_num") or 0,
                    )
                else:
                    sim.parked = False
                    sim.always_fail = True
                    sim.intended = "manual"
                    sim.active = True
                    sim.action = sim.action or "PASS"
                    sim.last_ball = sim.BALL_HOME
                    sim.start_xy = sim.BALL_HOME

    # ---- Main loop ----
    def run(self):
        screen_thread = threading.Thread(target=self.capture_screen, daemon=True)
        screen_thread.start()

        for name, config in self.cameras.items():
            t = threading.Thread(target=self.capture_stream, args=(name, config["address"]), daemon=True)
            t.start()

        # Manual coach must come up fast; normal sessions keep the warm-up.
        time.sleep(0.35 if _players_fields_manual_coach() else 3)

        self.start_new_recording()
        self.visualization_fields = read_visualization_fields()
        self.visualization_enabled = bool(
            self.visualization_fields.get("A") or self.visualization_fields.get("B")
        )

        last_viz_check = 0
        recording_started_for_video = False
        last_stitched = None
        active = sorted(self.active_fields) if self.active_fields else ["A", "B"]

        print("\n" + "=" * 60)
        print("READY - Press Ctrl+C to stop")
        print("=" * 60)
        print(f"Active fields: {', '.join(active)}")
        print("Detection / QR / labels / results: ACTIVE fields only")
        print("Inactive field: no YOLO, no hip track, no QR sessions, no overlays")
        print("=" * 60 + "\n")

        try:
            while self.camera_running:
                loop_start = time.perf_counter()
                # Close MP4 as soon as Stop/save is asked — before any force-kill.
                if self._save_stop_requested():
                    self._finalize_video_now("stop_save")
                if self._stop_requested():
                    print("Stop camera requested — saving video, then closing feed")
                    self._finalize_video_now("stop_camera")
                    self.camera_running = False
                    self.screen_capture_running = False
                    break
                current_timestamp = time.time()
                current_time_str = get_current_time_ms()

                pause_fields = read_pause_fields()
                self._paused_fields = {
                    fid for fid, on in pause_fields.items() if on
                }
                if pause_fields.get("A") and pause_fields.get("B"):
                    if not self.operator_paused:
                        self._freeze_for_pause()
                    if self.visualization_enabled and last_stitched is not None:
                        self.show_frame(last_stitched)
                    time.sleep(0.05)
                    continue
                if self.operator_paused:
                    self._unfreeze_after_pause()

                self.check_pending(current_timestamp, current_time_str)

                if current_timestamp - last_viz_check >= 0.5:
                    self._apply_visualization_setting()
                    self._apply_simulation_setting()
                    last_viz_check = current_timestamp
                    # Re-check X-close even when paused / between frames.
                    if self.window_created and self._viz_window_closed():
                        self._on_viz_window_closed_by_user()
                if current_timestamp - getattr(self, "_last_analysis_status_at", 0.0) >= 0.2:
                    self._write_analysis_status()
                    self._last_analysis_status_at = current_timestamp

                left, right = self.get_frames()

                if left is None or right is None:
                    if self.simulation_enabled:
                        if left is None:
                            left = (
                                self.simulator_a.blank_half()
                                if self._field_is_simulated("A")
                                else self.simulator_a.blank_half()
                            )
                            if not self._field_is_simulated("A"):
                                left = np.zeros_like(left)
                        if right is None:
                            right = (
                                self.simulator_b.blank_half()
                                if self._field_is_simulated("B")
                                else self.simulator_b.blank_half()
                            )
                            if not self._field_is_simulated("B"):
                                right = np.zeros_like(right)
                        if not self._field_is_active("A"):
                            left = np.zeros_like(left)
                        if not self._field_is_active("B"):
                            right = np.zeros_like(right)
                    else:
                        time.sleep(0.01)
                        continue

                stitched = self.stitch_frames(left, right)
                if stitched is None:
                    continue
                frames_are_new = bool(getattr(self, "_frames_are_new", True))

                # Black out inactive half before any detection/labels (saved video + UI)
                stitched = self._mask_inactive_half(stitched)

                if stitched is not None and os.path.exists(CAPTURE_TRIGGER_FILE):
                    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                    capture_path = os.path.join(CAPTURE_OUTPUT_DIR, f"calibration_capture_{timestamp}.jpg")
                    cv2.imwrite(capture_path, stitched)
                    print(f"Captured frame saved to {capture_path}")
                    os.remove(CAPTURE_TRIGGER_FILE)
                    with open(os.path.join(CAPTURE_OUTPUT_DIR, "last_capture.txt"), 'w') as f:
                        f.write(capture_path)

                if not recording_started_for_video and stitched is not None:
                    video_path = os.path.join(
                        self.recording_dir, f"realtime_recording{SAVE_VIDEO_EXT}"
                    )
                    self.video_saver.start(
                        video_path,
                        SAVE_VIDEO_WIDTH,
                        SAVE_VIDEO_HEIGHT,
                        SAVE_VIDEO_FPS,
                    )
                    recording_started_for_video = True

                # One saved frame per 20 FPS slot of wall-clock time.
                # A slow camera loop used to skip slots and stamp the file at 20 FPS,
                # so a 3.0s pass showed up as ~2.6s. Missed slots repeat the current
                # frame so video time stays equal to real time.
                frame_dt = 1.0 / float(IMAGE_CUE_FPS)
                slot = getattr(self, "_next_cue_frame_at", 0.0) or 0.0
                if slot <= 0 or (current_timestamp - slot) > 0.5:
                    slot = current_timestamp
                # Same camera picture again: keep the last detection. Running
                # YOLO on it every spin is what made FPS bounce through the 30s.
                if frames_are_new or last_stitched is None:
                    stitched = self.process_dual_fields_frame(stitched, current_timestamp)
                else:
                    stitched = last_stitched
                catch = 0
                while current_timestamp >= slot and catch < 4:
                    self._tick_image_cue_frame_sync(current_time_str, current_timestamp)
                    if self.recording_active and self.video_saver.is_recording:
                        if self._save_stop_requested():
                            # Player signals this after final results end, or on Stop.
                            self._finalize_video_now("stop_save/frame")
                        else:
                            self.video_saver.write_frame(stitched)
                    slot += frame_dt
                    catch += 1
                self._next_cue_frame_at = slot

                last_stitched = stitched

                if self.visualization_enabled:
                    self.show_frame(stitched)

                remain = (1.0 / TARGET_FPS) - (time.perf_counter() - loop_start)
                if remain > 0.0:
                    time.sleep(remain)

        except KeyboardInterrupt:
            print("\nKeyboardInterrupt — saving session video…")
        finally:
            self.camera_running = False
            self.screen_capture_running = False
            # Always finalize MP4 + session files, even on abrupt Stop/exit.
            try:
                self._finalize_video_now("main-loop exit")
            except Exception as exc:
                print(f"Final video save failed: {exc}")
            self.destroy_window()
            # Extra HighGUI pump after teardown so a stuck HWND cannot linger.
            try:
                cv2.destroyAllWindows()
                for _ in range(5):
                    cv2.waitKey(1)
            except Exception:
                pass
            print(f"\nSaved: {self.recording_dir}")

def _boot_clear_image_action_cue():
    """Ignore leftover finish-balls from the previous play before the loop starts.

    The camera process often boots a few seconds before beginning information.
    An active World Class cue would arm the cylinder and sim-shot immediately.
    """
    try:
        os.makedirs(SIMUST_PLAYER_DIRECTORY, exist_ok=True)
        payload = {
            "active": False,
            "force_end": True,
            "seq": 0,
            "fields": {},
            "timestamp": time.time(),
        }
        with open(IMAGE_ACTION_CUE_FILE, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        print("[CUE] Cleared leftover image action cue at realtime boot")
    except Exception as exc:
        print(f"[CUE] Boot clear failed: {exc}")


def main():
    _boot_clear_image_action_cue()
    camera = SimustRealtimeCamera()
    try:
        camera.run()
    except Exception as e:
        print(f"Error: {e}")
    finally:
        print("Done.")

if __name__ == "__main__":
    main()