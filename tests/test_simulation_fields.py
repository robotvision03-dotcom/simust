"""Per-field arena simulation flags (real player on one field, simulator on the other)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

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
import app as app_mod  # noqa: E402


class ParseSimulationFieldsTests(unittest.TestCase):
    def test_legacy_true_means_both(self):
        self.assertEqual(rt.parse_simulation_fields("true"), {"A": True, "B": True})

    def test_legacy_false_means_neither(self):
        self.assertEqual(rt.parse_simulation_fields("false"), {"A": False, "B": False})

    def test_json_field_b_only(self):
        self.assertEqual(
            rt.parse_simulation_fields('{"A": false, "B": true}'),
            {"A": False, "B": True},
        )

    def test_csv_a_only(self):
        self.assertEqual(rt.parse_simulation_fields("A"), {"A": True, "B": False})


class WriteSimulationFieldsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="simust-sim-")
        self.patch = patch.object(app_mod, "SIMUST_PLAYER_DIRECTORY", self.tmp)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def test_write_and_read_one_field(self):
        saved = app_mod.write_simulation_fields({"A": False, "B": True})
        self.assertEqual(saved, {"A": False, "B": True})
        path = os.path.join(self.tmp, "arena_simulation.txt")
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
        self.assertEqual(payload, {"A": False, "B": True})
        self.assertEqual(app_mod._read_written_simulation_fields(), {"A": False, "B": True})

    def test_play_controls_keep_mode2_and_current_switches(self):
        app_mod.write_simulation_fields({"A": False, "B": False})
        app_mod.write_simulator_score_mode(1)
        applied = app_mod.apply_operator_play_controls({
            "simulation_fields": {"A": True, "B": True},
            "simulator_score_mode": 2,
        })
        self.assertEqual(applied["simulation_fields"], {"A": True, "B": True})
        self.assertEqual(applied["simulator_score_mode"], 2)
        self.assertEqual(app_mod.read_simulator_score_mode(), 2)

    def test_play_controls_do_not_default_missing_switches_off(self):
        app_mod.write_simulation_fields({"A": True, "B": False})
        app_mod.write_simulator_score_mode(2)
        applied = app_mod.apply_operator_play_controls({"player_id": "james"})
        self.assertEqual(applied["simulation_fields"], {"A": True, "B": False})
        self.assertEqual(applied["simulator_score_mode"], 2)


class SimulatorScoreModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="simust-score-mode-")
        self.patch = patch.object(app_mod, "SIMUST_PLAYER_DIRECTORY", self.tmp)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def test_default_is_mode2(self):
        self.assertEqual(app_mod.read_simulator_score_mode(), 2)

    def test_write_mode1_and_mode2(self):
        self.assertEqual(app_mod.write_simulator_score_mode(1), 1)
        self.assertEqual(app_mod.read_simulator_score_mode(), 1)
        path = os.path.join(self.tmp, "simulator_score_mode.txt")
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(handle.read().strip(), "1")
        self.assertEqual(app_mod.write_simulator_score_mode(2), 2)
        self.assertEqual(app_mod.read_simulator_score_mode(), 2)

    def test_invalid_mode_falls_back_to_2(self):
        self.assertEqual(app_mod.write_simulator_score_mode(99), 2)
        self.assertEqual(app_mod.write_simulator_score_mode("nope"), 2)

    def test_parse_helpers(self):
        self.assertEqual(rt.parse_simulator_score_mode("1"), rt.SIM_SCORE_MODE_FAIL)
        self.assertEqual(rt.parse_simulator_score_mode("2"), rt.SIM_SCORE_MODE_PASS)
        self.assertEqual(rt.parse_simulator_score_mode("x"), rt.SIM_SCORE_MODE_PASS)

    def test_mode2_raises_ae_above_75_and_leaves_real_field_measured(self):
        """Mode 2 AE stays above 75% so the set can level up. The real half stays measured."""
        app_mod.write_simulation_fields({"A": True, "B": False})
        app_mod.write_simulator_score_mode(2)
        metrics = {"aac": 100.0, "avg_ae": 20.0, "ae_display": "20%"}
        out = app_mod.apply_simulator_score_mode_to_metrics(
            metrics, "A", "L05-WorldClass/S2.T5"
        )
        self.assertEqual(out["aac"], 100.0)
        self.assertGreater(out["avg_ae"], 75.0)
        self.assertTrue(out.get("force_pass"))
        real = app_mod.apply_simulator_score_mode_to_metrics(
            {"aac": 100.0, "avg_ae": 62.0}, "B", "L05-WorldClass/S2.T5"
        )
        self.assertEqual(real["avg_ae"], 62.0)
        self.assertFalse(real.get("force_pass"))

    def test_mode2_foundation_raises_ae_above_75(self):
        app_mod.write_simulation_fields({"A": True, "B": False})
        app_mod.write_simulator_score_mode(2)
        out = app_mod.apply_simulator_score_mode_to_metrics(
            {"aac": 60.0, "avg_ae": 20.0}, "A", "L00-Foundation"
        )
        self.assertEqual(out["aac"], 60.0)
        self.assertGreater(out["avg_ae"], 75.0)
        self.assertTrue(out.get("force_pass"))

    def test_mode2_keeps_measured_ae_when_already_above_75(self):
        app_mod.write_simulation_fields({"A": True, "B": False})
        app_mod.write_simulator_score_mode(2)
        out = app_mod.apply_simulator_score_mode_to_metrics(
            {"aac": 100.0, "avg_ae": 79.3, "ae_display": "79%"}, "A", "L01-Entry/S1.T5"
        )
        self.assertAlmostEqual(out["avg_ae"], 79.3)
        self.assertTrue(out.get("force_pass"))

    def test_mode1_keeps_measured_ae(self):
        app_mod.write_simulation_fields({"A": True, "B": True})
        app_mod.write_simulator_score_mode(1)
        out = app_mod.apply_simulator_score_mode_to_metrics(
            {"aac": 100.0, "avg_ae": 90.0}, "A", "L05-WorldClass/S1.T2"
        )
        self.assertEqual(out["aac"], 100.0)
        self.assertAlmostEqual(out["avg_ae"], 90.0)

    def test_mode1_sim_movement_stays_between_10_and_15(self):
        app_mod.write_simulation_fields({"A": True, "B": False})
        app_mod.write_simulator_score_mode(1)
        rows = [{
            "id": "S1",
            "action": "PASS",
            "result": "Correct",
            "finish_balls": True,
            "actions_in_set": 10,
            "balls_budget_sec": 30.0,
            "balls_clock_sec": 12.0,
            "video_index": 1,
            "total_distance": 0,
        }]
        field = os.path.join(self.tmp, "field_A")
        os.makedirs(field, exist_ok=True)
        board = app_mod.prepare_field_section_metrics(
            rows, field, video_index=1, is_final=False, recompute_distance=False
        )
        shown = int(board.get("distance_m_display") or 0)
        self.assertGreaterEqual(shown, 10)
        self.assertLessEqual(shown, 15)
        self.assertGreaterEqual(float(board.get("total_distance") or 0), 10.0)
        self.assertLessEqual(float(board.get("total_distance") or 0), 15.0)
        again = app_mod.prepare_field_section_metrics(
            rows, field, video_index=1, is_final=False, recompute_distance=False
        )
        self.assertEqual(again.get("distance_m_display"), board.get("distance_m_display"))

        app_mod.write_simulator_score_mode(2)
        mode2 = app_mod.prepare_field_section_metrics(
            rows, field, video_index=1, is_final=False, recompute_distance=False
        )
        self.assertEqual(int(mode2.get("distance_m_display") or 0), 0)

        app_mod.write_simulator_score_mode(1)
        app_mod.write_simulation_fields({"A": False, "B": False})
        real = app_mod.prepare_field_section_metrics(
            rows, field, video_index=1, is_final=False, recompute_distance=False
        )
        self.assertEqual(int(real.get("distance_m_display") or 0), 0)

    def test_mode2_partner_sim_keeps_measured_ae(self):
        app_mod.write_simulation_fields({"A": False, "B": True})
        app_mod.write_simulator_score_mode(2)
        out = app_mod.apply_simulator_score_mode_to_metrics(
            {"aac": 100.0, "avg_ae": 62.0},
            "A",
            "L05-WorldClass/S2.T5",
            score_field="A",
        )
        self.assertGreater(out["avg_ae"], 75.0)
        self.assertTrue(out.get("force_pass"))
        self.assertTrue(app_mod._simulator_mode2_force_pass("A", score_field="A"))

    def test_saved_video_overlay_uses_content_c_labels(self):
        self.assertEqual(rt.display_content_action_id("S1"), "C1")
        self.assertEqual(rt.display_content_action_id("S5"), "C5")
        self.assertEqual(app_mod.display_content_action_id("S12"), "C12")


class MixedDetectionTests(unittest.TestCase):
    def test_real_a_simulated_b_uses_camera_then_sim(self):
        cam = rt.SimustRealtimeCamera.__new__(rt.SimustRealtimeCamera)
        cam.active_fields = {"A", "B"}
        cam.simulation_fields = {"A": False, "B": True}
        cam.channels = {
            "A": types.SimpleNamespace(session_start_timestamp=0),
            "B": types.SimpleNamespace(session_start_timestamp=0),
        }
        cam.tracker = types.SimpleNamespace(
            detect_objects=lambda frame, active_fields=None: (
                [{"center": [10, 10], "field": "A"}],
                [{"center": [20, 20], "field": "A"}],
            ),
            get_player_tracking_point_for_field=lambda *a, **k: (21, 22),
        )
        cam.simulators = {
            "B": types.SimpleNamespace(
                step=lambda w, h: (
                    [{"center": [900, 40]}],
                    [{"center": [910, 50]}],
                    (910, 50),
                ),
                draw_on_frame=lambda frame, b, p: frame,
            )
        }
        frame = types.SimpleNamespace(shape=(360, 1280, 3))
        out, balls, players, hips = cam._detections_for_frame(frame, 1.0)
        self.assertIs(out, frame)
        self.assertEqual(hips["A"], (21, 22))
        self.assertEqual(hips["B"], (910, 50))
        fields = {item["field"] for item in balls}
        self.assertEqual(fields, {"A", "B"})
        self.assertFalse(cam._field_is_simulated("A"))
        self.assertTrue(cam._field_is_simulated("B"))

    def test_sim_off_field_is_stopped_and_not_stepped(self):
        cam = rt.SimustRealtimeCamera.__new__(rt.SimustRealtimeCamera)
        cam.active_fields = {"A", "B"}
        cam.simulation_fields = {"A": True, "B": False}
        cam.channels = {
            "A": types.SimpleNamespace(session_start_timestamp=0),
            "B": types.SimpleNamespace(session_start_timestamp=0),
        }
        stepped = []

        class OffSim:
            def __init__(self):
                self.active = True
                self.late_phase = True
                self.hold_finish = True
                self.parked = False
                self.action = "PASS"

            def stop(self):
                rt.ArenaSimulator.stop(self)

            def step(self, w, h):
                stepped.append("B")
                return [], [], (None, None)

            def draw_on_frame(self, frame, balls, players):
                stepped.append("draw")
                return frame

        cam.simulators = {
            "A": types.SimpleNamespace(
                step=lambda w, h: ([{"center": [10, 10]}], [{"center": [12, 12]}], (12, 12)),
                draw_on_frame=lambda frame, balls, players: frame,
                parked=False,
            ),
            "B": OffSim(),
        }
        cam.tracker = types.SimpleNamespace(
            detect_objects=lambda frame, active_fields=None: ([], []),
            get_player_tracking_point_for_field=lambda *a, **k: (None, None),
        )
        frame = types.SimpleNamespace(shape=(360, 1280, 3))
        _out, balls, _players, _hips = cam._detections_for_frame(frame, 1.0)
        self.assertEqual(stepped, [])
        self.assertTrue(cam.simulators["B"].parked)
        self.assertFalse(cam.simulators["B"].active)
        self.assertEqual({item["field"] for item in balls}, {"A"})

    def test_inactive_simulated_field_b_is_not_parked(self):
        """Field A running first must not park Field B's simulator."""
        cam = rt.SimustRealtimeCamera.__new__(rt.SimustRealtimeCamera)
        cam.active_fields = {"A"}
        cam.simulation_fields = {"A": True, "B": True}
        cam.channels = {
            "A": types.SimpleNamespace(session_start_timestamp=0),
            "B": types.SimpleNamespace(session_start_timestamp=0, session_active=False),
        }
        cam._paused_fields = set()
        stopped = []

        class LiveSim:
            def __init__(self, fid):
                self.fid = fid
                self.parked = False

            def stop(self):
                stopped.append(self.fid)
                self.parked = True

            def step(self, w, h):
                return ([{"center": [10, 10]}], [{"center": [12, 12]}], (12, 12))

            def draw_on_frame(self, frame, balls, players):
                return frame

        cam.simulators = {"A": LiveSim("A"), "B": LiveSim("B")}
        cam.tracker = types.SimpleNamespace(
            detect_objects=lambda frame, active_fields=None: ([], []),
            get_player_tracking_point_for_field=lambda *a, **k: (None, None),
        )
        frame = types.SimpleNamespace(shape=(360, 1280, 3))
        cam._detections_for_frame(frame, 1.0)
        self.assertNotIn("B", stopped)
        self.assertFalse(cam.simulators["B"].parked)

    def test_parked_field_b_restarts_when_its_session_is_live(self):
        cam = rt.SimustRealtimeCamera.__new__(rt.SimustRealtimeCamera)
        cam.active_fields = {"A", "B"}
        cam.simulation_fields = {"A": False, "B": True}
        cam._paused_fields = set()
        started = []

        class ParkedSim:
            parked = True

            def start_action(self, action, screens, **kwargs):
                started.append((action, list(screens)))
                self.parked = False

            def step(self, w, h):
                return ([{"center": [900, 40]}], [{"center": [910, 50]}], (910, 50))

            def draw_on_frame(self, frame, balls, players):
                return frame

        cam.channels = {
            "A": types.SimpleNamespace(session_start_timestamp=0, session_active=True),
            "B": types.SimpleNamespace(
                session_start_timestamp=0,
                session_active=True,
                current_action="PASS",
                current_screens=["B2"],
                current_qr_block={"finish_balls": True, "action_in_set": 1, "test_num": 1},
            ),
        }
        cam.simulators = {"B": ParkedSim()}
        cam.tracker = types.SimpleNamespace(
            detect_objects=lambda frame, active_fields=None: ([], []),
            get_player_tracking_point_for_field=lambda *a, **k: (None, None),
        )
        frame = types.SimpleNamespace(shape=(360, 1280, 3))
        _out, balls, _players, hips = cam._detections_for_frame(frame, 1.0)
        self.assertEqual(started, [("PASS", ["B2"])])
        self.assertFalse(cam.simulators["B"].parked)
        self.assertEqual(hips["B"], (910, 50))
        self.assertEqual({item["field"] for item in balls}, {"B"})

    def test_mode1_field_b_shows_a_ball_after_it_was_parked(self):
        """Field A running first parks B. Sim Mode 1 on B must still draw a ball."""
        cam = rt.SimustRealtimeCamera.__new__(rt.SimustRealtimeCamera)
        cam.active_fields = {"A", "B"}
        cam.simulation_fields = {"A": False, "B": True}
        cam.simulator_score_mode = rt.SIM_SCORE_MODE_FAIL
        cam._paused_fields = set()
        cam.channels = {
            "A": types.SimpleNamespace(session_start_timestamp=0, session_active=True),
            "B": types.SimpleNamespace(session_start_timestamp=0, session_active=False),
        }

        class ParkedMode1:
            parked = True
            active = False
            always_fail = False
            intended = "correct"
            action = None
            BALL_HOME = (975.0, 148.0)
            last_ball = BALL_HOME
            start_xy = BALL_HOME

            def step(self, w, h):
                if self.parked:
                    return [], [], (None, None)
                return ([{"center": [975, 148]}], [], (975, 148))

            def draw_on_frame(self, frame, balls, players):
                return frame

        cam.simulators = {"B": ParkedMode1()}
        cam.tracker = types.SimpleNamespace(
            detect_objects=lambda frame, active_fields=None: ([], []),
            get_player_tracking_point_for_field=lambda *a, **k: (None, None),
        )
        frame = types.SimpleNamespace(shape=(360, 1280, 3), copy=lambda: frame)
        _out, balls, _players, hips = cam._detections_for_frame(frame, 1.0)
        self.assertFalse(cam.simulators["B"].parked)
        self.assertEqual(cam.simulators["B"].intended, "manual")
        self.assertEqual(hips["B"], (975, 148))
        self.assertEqual({item["field"] for item in balls}, {"B"})
        cam.visualization_fields = {"A": True, "B": False}
        import numpy as np
        picture = np.zeros((4, 8, 3), dtype=np.uint8)
        picture[:, 4:] = 255
        shown = cam._mask_visualization_half(picture)
        self.assertEqual(int(shown[:, 4:].max()), 255)

    def test_same_screen_cue_rewrite_does_not_restart_the_cylinder(self):
        cam = rt.SimustRealtimeCamera.__new__(rt.SimustRealtimeCamera)
        cam.active_fields = {"A", "B"}
        cam.simulation_fields = {"A": True, "B": True}
        ch = types.SimpleNamespace(
            session_active=True,
            current_screens=["B1"],
            current_qr_block={"test_num": 1, "action_in_set": 1, "finish_balls": True},
            kp_clear_frames_left=40,
            kp_appear_frames_left=None,
            _frame_sync_cue_raw="IMAGE|1|PASS|B1|t1|a1",
            _pending_cue_info=None,
            _gap_display_sent=False,
            field_id="B",
            label="B",
        )
        cam.channels = {"B": ch}
        cam._read_image_action_cue = lambda: {
            "active": True,
            "finish_balls": True,
            "seq": 9,
            "timestamp": __import__("time").time(),
            "on_sec": 3.0,
            "fields": {
                "B": {
                    "action": "PASS",
                    "screens": ["B1"],
                    "seq": 4,
                    "test_num": 1,
                    "action_in_set": 1,
                    "on_sec": 3.0,
                }
            },
        }
        cam._tick_image_cue_frame_sync("00:00:00.000", 1.0)
        self.assertTrue(ch.session_active)
        self.assertEqual(ch.kp_clear_frames_left, 39)
        self.assertIsNone(ch.kp_appear_frames_left)
        self.assertEqual(ch._frame_sync_cue_raw, "IMAGE|4|PASS|B1|t1|a1")

    def test_real_field_cylinder_stays_on_the_current_screen(self):
        cam = rt.SimustRealtimeCamera.__new__(rt.SimustRealtimeCamera)
        cam.active_fields = {"A", "B"}
        cam.simulation_fields = {"A": True, "B": False}
        ch = types.SimpleNamespace(
            session_active=True,
            current_screens=["B1"],
            current_qr_block={"test_num": 1, "action_in_set": 1, "finish_balls": True},
            kp_clear_frames_left=40,
            kp_appear_frames_left=None,
            _frame_sync_cue_raw="IMAGE|4|PASS|B1|t1|a1",
            _pending_cue_info=None,
            _gap_display_sent=False,
            field_id="B",
            label="B",
        )
        cam.channels = {"B": ch}
        cam._read_image_action_cue = lambda: {
            "active": True,
            "finish_balls": True,
            "seq": 4,
            "timestamp": __import__("time").time(),
            "on_sec": 3.0,
            "fields": {
                "B": {
                    "action": "PASS",
                    "screens": ["B1"],
                    "seq": 4,
                    "test_num": 1,
                    "action_in_set": 1,
                    "on_sec": 3.0,
                }
            },
        }
        cam._tick_image_cue_frame_sync("00:00:00.000", 1.0)
        self.assertTrue(ch.session_active)
        self.assertEqual(ch.kp_clear_frames_left, 40)


class PartnerPerfectAccuracyTests(unittest.TestCase):
    def test_simulated_field_always_finishes(self):
        cam = rt.SimustRealtimeCamera.__new__(rt.SimustRealtimeCamera)
        cam.active_fields = {"A", "B"}
        cam.simulation_fields = {"A": False, "B": True}
        cam.simulator_score_mode = rt.SIM_SCORE_MODE_PASS
        sim_a = rt.ArenaSimulator(field_id="A")
        sim_b = rt.ArenaSimulator(field_id="B")
        cam.simulators = {"A": sim_a, "B": sim_b}
        cam._sync_simulator_partner_mode()
        self.assertFalse(sim_a.always_correct)
        self.assertFalse(sim_a.always_fail)
        self.assertTrue(sim_b.always_correct)
        self.assertFalse(sim_b.always_fail)
        self.assertEqual(sim_b._finish_plan(4, 12, 12), "finish")
        self.assertEqual(sim_b._next_outcome("PASS"), "correct")

    def test_both_fields_simulated_are_always_correct(self):
        cam = rt.SimustRealtimeCamera.__new__(rt.SimustRealtimeCamera)
        cam.active_fields = {"A", "B"}
        cam.simulation_fields = {"A": True, "B": True}
        cam.simulator_score_mode = rt.SIM_SCORE_MODE_PASS
        sim_a = rt.ArenaSimulator(field_id="A")
        sim_b = rt.ArenaSimulator(field_id="B")
        cam.simulators = {"A": sim_a, "B": sim_b}
        cam._sync_simulator_partner_mode()
        self.assertTrue(sim_a.always_correct)
        self.assertTrue(sim_b.always_correct)
        self.assertFalse(sim_a.always_fail)
        self.assertFalse(sim_b.always_fail)
        self.assertEqual(sim_a._finish_plan(4, 3, 10), "finish")
        self.assertEqual(sim_b._finish_plan(2, 9, 10), "finish")
        self.assertEqual(sim_a._next_outcome("GOAL"), "correct")

    def test_mode1_simulated_fields_always_miss(self):
        cam = rt.SimustRealtimeCamera.__new__(rt.SimustRealtimeCamera)
        cam.active_fields = {"A", "B"}
        cam.simulation_fields = {"A": True, "B": True}
        cam.simulator_score_mode = rt.SIM_SCORE_MODE_FAIL
        sim_a = rt.ArenaSimulator(field_id="A")
        sim_b = rt.ArenaSimulator(field_id="B")
        cam.simulators = {"A": sim_a, "B": sim_b}
        cam._sync_simulator_partner_mode()
        self.assertTrue(sim_a.always_fail)
        self.assertTrue(sim_b.always_fail)
        self.assertFalse(sim_a.always_correct)
        self.assertFalse(sim_b.always_correct)
        self.assertEqual(sim_a._finish_plan(1, 1, 10), "miss")
        self.assertEqual(sim_b._next_outcome("PASS"), "miss")
        self.assertEqual(sim_a._next_outcome("GOAL"), "miss")

    def test_mode1_ball_is_manual_and_has_no_player(self):
        """Mode 1 leaves the ball still until the operator drags it."""
        sim = rt.ArenaSimulator(field_id="A")
        sim.always_fail = True
        sim.always_correct = False
        sim.start_action(
            "PASS", ["A2"], finish_balls=True,
            action_in_set=2, actions_in_set=10, test_num=2,
        )
        self.assertEqual(sim.intended, "manual")
        home = sim.BALL_HOME
        self.assertEqual(sim.last_ball, home)
        balls, players, hip = sim.step(1280, 360)
        self.assertEqual(players, [])
        self.assertIsNone(hip[0])
        self.assertEqual(len(balls), 1)
        self.assertEqual(balls[0]["center"], [int(home[0]), int(home[1])])
        sim.set_manual_ball_xy(520.0, 180.0)
        balls, players, _hip = sim.step(1280, 360)
        self.assertEqual(players, [])
        self.assertEqual(balls[0]["center"], [520, 180])
        mode2 = rt.ArenaSimulator(field_id="A")
        mode2.always_fail = False
        mode2.always_correct = True
        mode2.start_action("PASS", ["A2"], finish_balls=True, action_in_set=2, actions_in_set=10, test_num=2)
        self.assertEqual(mode2.intended, "finish")
        self.assertLess(mode2.finish_travel_s, 1.0)

    def test_mode1_pass_touches_goal_then_leaves_hip(self):
        """No ≥15° turn until outside goal → Wrong. Turn in goal → Correct."""
        line = rt.GOAL_LINES[rt.geometry_screen_id("A2")]
        depth = rt.arrival_depth_for("A2", "PASS")
        cx, cy = rt.goal_circle_center(line["p0"], line["p1"])
        # Straight through goal (same heading), then outside → Wrong.
        rows = [
            {"b": [[cx, cy + 80.0, 12.0]]},
            {"b": [[cx, cy + 40.0, 12.0]]},
            {"b": [[cx, cy, 12.0]]},
            {"b": [[cx, cy - 30.0, 12.0]]},
            {"b": [[300.0, 20.0, 12.0]]},
        ]
        self.assertEqual(
            rt.pass_hip_from_block({"data": rows}, "A2", line["p0"], line["p1"], depth),
            "Wrong",
        )
        # Small jitter (<15°) while continuing inbound, then leave → Wrong.
        rows_jitter = [
            {"b": [[cx, cy + 60.0, 12.0]]},
            {"b": [[cx, cy + 20.0, 12.0]]},
            {"b": [[cx + 1.0, cy, 12.0]]},
            {"b": [[cx + 2.0, cy - 20.0, 12.0]]},
            {"b": [[cx + 2.0, cy - 40.0, 12.0]]},
            {"b": [[300.0, 20.0, 12.0]]},
        ]
        self.assertEqual(
            rt.pass_hip_from_block(
                {"data": rows_jitter}, "A2", line["p0"], line["p1"], depth
            ),
            "Wrong",
        )
        # Fresh attempt: enter, lock inbound, then reverse while in goal → Correct.
        rows2 = [
            {"b": [[cx, cy, 12.0]]},
            {"b": [[cx, cy - 24.0, 12.0]]},
            {"b": [[cx, cy + 12.0, 12.0]]},
        ]
        self.assertEqual(
            rt.pass_hip_from_block({"data": rows2}, "A2", line["p0"], line["p1"], depth),
            "Correct",
        )

    def test_mode1_only_simulated_field_fails(self):
        cam = rt.SimustRealtimeCamera.__new__(rt.SimustRealtimeCamera)
        cam.active_fields = {"A", "B"}
        cam.simulation_fields = {"A": False, "B": True}
        cam.simulator_score_mode = rt.SIM_SCORE_MODE_FAIL
        sim_a = rt.ArenaSimulator(field_id="A")
        sim_b = rt.ArenaSimulator(field_id="B")
        cam.simulators = {"A": sim_a, "B": sim_b}
        cam._sync_simulator_partner_mode()
        self.assertFalse(sim_a.always_fail)
        self.assertFalse(sim_a.always_correct)
        self.assertTrue(sim_b.always_fail)
        self.assertFalse(sim_b.always_correct)

    def test_both_fields_far_screens_score_correct(self):
        """B1 and B6 used to miss: the only in-goal sample was filtered as static."""
        for fid, name in (("A", "A4"), ("B", "B1"), ("B", "B6")):
            sim = rt.ArenaSimulator(field_id=fid)
            sim.always_correct = True
            sim.start_action(
                "PASS", [name], finish_balls=True,
                action_in_set=9, actions_in_set=10, test_num=4,
            )
            data = []
            for n in range(75):
                t = n / 25.0
                bx, by, px, py = sim._ball_player_for_outcome(t, 0.0)
                bx, by = sim._clip(bx, by)
                data.append({
                    "t": round(t, 3),
                    "b": [[int(bx), int(by)]],
                    "p": [[int(px), int(py)]],
                    "hp": [int(px), int(py)],
                })
            block = {
                "id": "S9",
                "action": "PASS",
                "screens": [name],
                "data": data,
                "finish_balls": True,
                "on_sec": 3.0,
                "field": fid,
            }
            result = rt.analyze_action_with_context(block, rt.GOAL_LINES, "PASS", [block], 0)
            self.assertEqual(result["Result"], "Correct", name)


class FpsCounterTests(unittest.TestCase):
    def test_each_frame_is_counted_once(self):
        tracker = rt.DetectionTracker(require_models=False)
        for _ in range(30):
            tracker.increment_frame_count()
            tracker.update_fps()
        self.assertEqual(tracker.frame_process_count, 30)
        tracker.last_fps_time -= 1.0
        tracker.update_fps()
        self.assertAlmostEqual(tracker.current_fps, 30.0, delta=1.0)


if __name__ == "__main__":
    unittest.main()
