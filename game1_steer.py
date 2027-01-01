"""Game 1 steering from left/right arm pose.

No tracked body keeps the car straight in the center.
Raise the left arm to step left. Lower it to return to center.
Raise the right arm to step right. Lower it to return to center.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Sequence, Tuple

Point = Tuple[float, float]

KP_L_SHOULDER, KP_R_SHOULDER = 5, 6
KP_L_WRIST, KP_R_WRIST = 9, 10
KP_L_HIP, KP_R_HIP = 11, 12

MP_L_SHOULDER, MP_R_SHOULDER = 11, 12
MP_L_WRIST, MP_R_WRIST = 15, 16
MP_L_HIP, MP_R_HIP = 23, 24

CONF_MIN = 0.40
ARM_UP = 0.16


def _pt(raw: Any) -> Optional[Point]:
    if raw is None:
        return None
    if isinstance(raw, dict):
        if float(raw.get("visibility", raw.get("conf", 1.0)) or 0) < CONF_MIN:
            return None
        return (float(raw.get("x", 0.0)), float(raw.get("y", 0.0)))
    if isinstance(raw, (list, tuple)) and len(raw) >= 2:
        if len(raw) >= 3 and float(raw[2]) < CONF_MIN:
            return None
        return (float(raw[0]), float(raw[1]))
    return None


def _from_seq(points: Sequence[Any], idx: int) -> Optional[Point]:
    if points is None or idx >= len(points):
        return None
    return _pt(points[idx])


def _torso(left_shoulder: Point, right_shoulder: Point, left_hip: Optional[Point], right_hip: Optional[Point]) -> float:
    sh_y = (left_shoulder[1] + right_shoulder[1]) * 0.5
    if left_hip and right_hip:
        hip_y = (left_hip[1] + right_hip[1]) * 0.5
        return max(0.08, abs(hip_y - sh_y))
    return 0.22


def steer_from_arms(
    left_shoulder: Optional[Point],
    left_wrist: Optional[Point],
    right_shoulder: Optional[Point],
    right_wrist: Optional[Point],
    left_hip: Optional[Point] = None,
    right_hip: Optional[Point] = None,
) -> Dict[str, Any]:
    """Steer from raised arms. Image y grows downward."""
    if not (left_shoulder and left_wrist and right_shoulder and right_wrist):
        return {
            "steer": "straight",
            "left_up": 0.0,
            "right_up": 0.0,
            "ready": False,
        }
    torso = _torso(left_shoulder, right_shoulder, left_hip, right_hip)
    left_up = (left_shoulder[1] - left_wrist[1]) / torso
    right_up = (right_shoulder[1] - right_wrist[1]) / torso
    left_raised = left_up >= ARM_UP
    right_raised = right_up >= ARM_UP
    steer = "straight"
    if left_raised and not right_raised:
        steer = "left"
    elif right_raised and not left_raised:
        steer = "right"
    return {
        "steer": steer,
        "left_up": round(float(left_up), 3),
        "right_up": round(float(right_up), 3),
        "ready": True,
    }


def steer_from_keypoints(points: Sequence[Any], layout: str = "coco") -> Dict[str, Any]:
    if str(layout).lower() in {"mp", "mediapipe"}:
        ids = (MP_L_SHOULDER, MP_L_WRIST, MP_R_SHOULDER, MP_R_WRIST, MP_L_HIP, MP_R_HIP)
    else:
        ids = (KP_L_SHOULDER, KP_L_WRIST, KP_R_SHOULDER, KP_R_WRIST, KP_L_HIP, KP_R_HIP)
    return steer_from_arms(
        _from_seq(points, ids[0]),
        _from_seq(points, ids[1]),
        _from_seq(points, ids[2]),
        _from_seq(points, ids[3]),
        _from_seq(points, ids[4]),
        _from_seq(points, ids[5]),
    )
