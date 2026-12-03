"""Field A goal must come back if YOLO drops the ball while Field B is live.

Real dual-field play (sim off) runs the detection engine on both halves.
A contact hides the goal until the ball turns or leaves. A detection gap used
to leave that goal hidden until the process was stopped.
"""

from __future__ import annotations

import os
import sys
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

for name in ("ultralytics", "mss"):
    sys.modules.setdefault(name, types.ModuleType(name))
sys.modules["ultralytics"].YOLO = object
sys.modules["mss"].mss = lambda *a, **k: None
if "torch" not in sys.modules:
    torch = types.ModuleType("torch")
    torch.cuda = types.SimpleNamespace(is_available=lambda: False, empty_cache=lambda: None)
    sys.modules["torch"] = torch

import simust_realtime as rt  # noqa: E402


def _channel(fid, lines):
    return types.SimpleNamespace(
        field_id=fid,
        label=fid,
        session_active=True,
        current_action="PASS",
        current_qr_block={"finish_balls": True, "action": "PASS"},
        active_goal_lines=dict(lines),
        _hidden_goal_lines={},
        _pass_hip_pending={},
        _goal_ball_trail=[],
        _display_seq=1,
        _cylinder_scored_screens=set(),
        current_screens=list(lines),
    )


class DualFieldGoalRestoreTests(unittest.TestCase):
    def setUp(self):
        self.cam = rt.SimustRealtimeCamera.__new__(rt.SimustRealtimeCamera)
        self.cam._field_is_simulated = lambda fid: False
        line_a = rt.GOAL_LINES["13"]  # Field A screen 2
        line_b = rt.GOAL_LINES["6"]   # Field B screen 2
        self.ch_a = _channel("A", {"13": {"p0": line_a["p0"], "p1": line_a["p1"]}})
        self.ch_b = _channel("B", {"6": {"p0": line_b["p0"], "p1": line_b["p1"]}})
        self.cam._hide_goal_area_for_watch(self.ch_a, "13")
        self.ch_a._pass_hip_pending = {
            "13": {
                "anchor": (100.0, 100.0),
                "prev_xy": (100.0, 100.0),
                "radius": 12.0,
                "inbound_deg": 10.0,
                "dir_changed": False,
            }
        }

    def test_short_dropout_keeps_goal_hidden(self):
        block = self.ch_a.current_qr_block
        rt.SimustRealtimeCamera._advance_pass_hip_watch(
            self.cam, self.ch_a, block, [], "PASS", 1, set(), 10.0
        )
        self.assertNotIn("13", self.ch_a.active_goal_lines)
        self.assertIn("13", self.ch_a._hidden_goal_lines)
        self.assertIn("6", self.ch_b.active_goal_lines)

    def test_yolo_gap_restores_field_a_without_touching_field_b(self):
        block = self.ch_a.current_qr_block
        rt.SimustRealtimeCamera._advance_pass_hip_watch(
            self.cam, self.ch_a, block, [], "PASS", 1, set(), 10.0
        )
        restored = rt.SimustRealtimeCamera._advance_pass_hip_watch(
            self.cam,
            self.ch_a,
            block,
            [],
            "PASS",
            1,
            set(),
            10.0 + float(rt.PASS_HIP_MISS_RESTORE_SEC) + 0.05,
        )
        self.assertTrue(restored)
        self.assertIn("13", self.ch_a.active_goal_lines)
        self.assertNotIn("13", self.ch_a._hidden_goal_lines)
        self.assertEqual(self.ch_a._pass_hip_pending, {})
        self.assertIn("6", self.ch_b.active_goal_lines)
        self.assertTrue(self.ch_b.session_active)


if __name__ == "__main__":
    unittest.main()
