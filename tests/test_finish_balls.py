"""Series tests share one clock: session time × action count."""

import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import smart_simust_player as player  # noqa: E402
from app import finish_balls_action_ae, finish_balls_clock, finish_balls_efficiency  # noqa: E402


class FinishBallsTests(unittest.TestCase):
    def test_clock_is_session_time_times_actions(self):
        rows = player._stamp_finish_balls([
            {"on_ms": 3000, "actions_in_set": 10},
            {"on_ms": 4500, "actions_in_set": 12},
        ])
        self.assertEqual(rows[0]["budget_ms"], 30000)
        self.assertEqual(rows[1]["budget_ms"], 54000)
        self.assertTrue(rows[0]["advance_on_goal"])
        self.assertTrue(rows[0]["skip_gap"])
        self.assertTrue(rows[0]["finish_balls"])
        self.assertEqual(rows[0]["gap_ms"], 0)
        self.assertEqual(rows[0]["efficiency_max_sec"], 30.0)

    def test_realtime_play_shows_content_without_a_gap(self):
        step = {
            "kind": "labeled_action",
            "label": "finish",
            "test_num": 1,
            "action_in_set": 1,
            "actions_in_set": 10,
            "on_ms": 3000,
            "finish_balls": True,
            "skip_gap": True,
            "advance_on_goal": True,
            "budget_ms": 30000,
            "screen_images": {"A1": "pass"},
            "field_screens": {"A": ["A1"]},
        }
        started = []

        class Window(player.SmartPlayerWindow):
            def _apply_label_phase(self):
                started.append(self._label_phase)

        window = Window.__new__(Window)
        window.video_files = [step]
        window.current_video_index = 0
        window.operator_paused = False
        window.image_based = True
        window._label_mode = True
        window.image_canvas = None
        window.play_delay_timer = None
        window.check_timer = type("T", (), {"start": lambda self: None})()
        window.completion_label = type("L", (), {"hide": lambda self: None})()
        window.progress_label = type("L", (), {"hide": lambda self: None})()
        window.playlist_finished = False
        window.waiting_for_results = False
        window.total_videos = 1
        window._update_status_file = lambda *a, **k: None
        window.video_start_time = 0
        window._start_playback()
        self.assertEqual(window._label_phase, "action")
        self.assertEqual(started, ["action"])
        window._label_phase = "gap"
        window._active_fields = lambda: ["A"]
        window.display_phase = "action"
        window._action_phase = "label"
        window.operator_paused = False
        # If a gap phase is requested, finish-balls still paints the action.
        try:
            player.SmartPlayerWindow._apply_label_phase(window)
        except Exception:
            # Canvas and images are absent in this unit check; the phase must
            # already have left the gap before painting.
            pass
        self.assertEqual(window._label_phase, "action")

    def test_correct_finish_keeps_the_screen_until_the_next_action(self):
        clears = []
        loaded = []

        class Canvas:
            def clear(self):
                clears.append(1)

            def show(self):
                return None

            def raise_(self):
                return None

        window = player.SmartPlayerWindow.__new__(player.SmartPlayerWindow)
        window.display_phase = "action"
        window._action_phase = "label"
        window.operator_paused = False
        window.video_files = [
            {
                "kind": "labeled_action",
                "test_num": 1,
                "action_in_set": 1,
                "finish_balls": True,
                "skip_gap": True,
                "field_screens": {"A": ["A1"]},
            },
            {
                "kind": "labeled_action",
                "test_num": 1,
                "action_in_set": 2,
                "finish_balls": True,
                "skip_gap": True,
                "field_screens": {"A": ["A2"]},
            },
        ]
        window.current_video_index = 0
        window._goal_arrived = True
        window._pass_shown_at = None
        window._pass_on_ms = 0
        window._flash_seq = 0
        window._action_cue_wall = 0.0
        window.image_canvas = Canvas()
        window._label_mode = True
        window._stop_goal_advance_poll = lambda: None
        window._stop_action_timer = lambda: None
        window._cancel_next_screen_hint = lambda *a, **k: None
        window._clear_held_results = lambda: None
        window.check_timer = type("T", (), {"stop": lambda self: None})()
        window._hide_waiting_overlay = lambda: None
        window._load_video = lambda index: loaded.append(index)
        window.video_end_called = False
        window.waiting_for_results = False
        window._finish_label_action()
        self.assertEqual(clears, [])
        self.assertEqual(loaded, [1])

    def test_opening_card_shows_the_total_clock(self):
        text = player._level_card_text(
            "L00-Foundation",
            "SF-30N",
            {
                "on_ms": 3000,
                "actions_in_set": 10,
                "budget_ms": 30000,
                "finish_balls": True,
                "test_num": 1,
            },
            [],
        )
        self.assertIn("30.00 S", text)
        self.assertIn("10 Actions", text)
        self.assertNotIn("3.00 S", text)

    def test_two_fields_keep_their_own_opening_cards(self):
        cards = player._opening_cards_for_fields(
            ["A", "B"],
            {"A": "L00-Foundation", "B": "L01-Entry/S1.T3"},
            {"A": "SF-180N", "B": "S1.T3"},
            {
                "A": [{"test_num": 1, "on_ms": 1800, "actions_in_set": 8}],
                "B": [{"test_num": 1, "on_ms": 2400, "actions_in_set": 6, "budget_ms": 14400, "finish_balls": True}],
            },
            {},
            [],
            1,
        )
        self.assertIn("SF-180N", cards["A"]["text"])
        self.assertNotIn("Entry", cards["A"]["text"])
        self.assertIn("1.80 S", cards["A"]["text"])
        self.assertIn("8 Actions", cards["A"]["text"])
        self.assertEqual(
            cards["B"]["text"].split("\n"),
            ["Numbers", "C2.T3", "6 Actions"],
        )
        self.assertNotIn("Entry", cards["B"]["text"])
        self.assertNotIn("14.40", cards["B"]["text"])
        # Each field keeps its band brand fill (Foundation green / Entry light).
        self.assertEqual(cards["A"]["bg"], (125, 255, 168))
        self.assertEqual(cards["B"]["bg"], (241, 243, 245))
        self.assertNotEqual(cards["A"]["fg"], cards["B"]["fg"])

    def test_simulator_accuracy_runs_100_80_50_20_100(self):
        # 10 actions: 10, 8, 5, 2, 10 goals.
        self.assertNotEqual(player.finish_balls_sim_plan(1, 10, 10), "wrong")
        self.assertNotEqual(player.finish_balls_sim_plan(2, 8, 10), "wrong")
        self.assertEqual(player.finish_balls_sim_plan(2, 9, 10), "wrong")
        self.assertNotEqual(player.finish_balls_sim_plan(3, 5, 10), "wrong")
        self.assertEqual(player.finish_balls_sim_plan(3, 6, 10), "wrong")
        self.assertNotEqual(player.finish_balls_sim_plan(4, 2, 10), "wrong")
        self.assertEqual(player.finish_balls_sim_plan(4, 3, 10), "wrong")
        self.assertNotEqual(player.finish_balls_sim_plan(5, 10, 10), "wrong")

    def test_world_class_first_set_is_four_and_a_half_times_twelve(self):
        on_ms, _gap = player._elite_series_timing_ms(1)
        self.assertEqual(on_ms, 4500)
        self.assertEqual(on_ms * 12, 54000)

    def test_all_balls_in_is_full_accuracy_and_speed_against_the_clock(self):
        score = finish_balls_clock([
            {"result": "Correct", "finish_balls": True, "balls_budget_sec": 30, "balls_clock_sec": 12},
            {"result": "Correct", "finish_balls": True, "balls_budget_sec": 30, "balls_clock_sec": 20},
        ])
        self.assertEqual(score["aac"], 100.0)
        self.assertEqual(score["aet"], 20.0)
        self.assertAlmostEqual(score["aet_percent"], (1.0 - 20.0 / 30.0) * 100.0)

    def test_partial_goals_lower_accuracy_and_use_the_whole_clock(self):
        # Any real Wrong/Miss → used = full budget, AET% = 0
        score = finish_balls_clock([
            {"result": "Correct", "finish_balls": True, "balls_budget_sec": 30, "balls_clock_sec": 10, "movement": 20},
            {"result": "Wrong", "finish_balls": True, "balls_budget_sec": 30, "balls_clock_sec": 30, "movement": 40},
        ])
        self.assertEqual(score["aac"], 50.0)
        self.assertEqual(score["aet"], 30.0)
        self.assertEqual(score["aet_percent"], 0.0)

    def test_s3_all_correct_uses_last_ball_over_budget(self):
        # All Correct: used = max(balls_clock_sec); 54/60 → AET% = 10
        score = finish_balls_clock([
            {"result": "Correct", "finish_balls": True, "balls_budget_sec": 60, "balls_clock_sec": 12},
            {"result": "Correct", "finish_balls": True, "balls_budget_sec": 60, "balls_clock_sec": 54},
        ])
        self.assertEqual(score["aet"], 54.0)
        self.assertAlmostEqual(score["aet_percent"], 10.0)

    def test_no_ball_in_goal_uses_full_budget(self):
        score = finish_balls_clock([
            {"result": "Wrong", "finish_balls": True, "balls_budget_sec": 60, "balls_clock_sec": 60, "movement": 10},
            {"result": "Wrong", "finish_balls": True, "balls_budget_sec": 60, "balls_clock_sec": 60, "movement": 10},
        ])
        self.assertEqual(score["aac"], 0.0)
        self.assertEqual(score["aet"], 60.0)
        self.assertEqual(score["aet_percent"], 0.0)

    def test_late_counts_toward_finish_balls_accuracy(self):
        score = finish_balls_clock([
            {"result": "Correct", "finish_balls": True, "balls_budget_sec": 30, "balls_clock_sec": 10},
            {"result": "Late", "finish_balls": True, "balls_budget_sec": 30},
        ])
        self.assertEqual(score["aac"], 50.0)

    def test_calibrated_ae_anchors(self):
        from app import calibrated_action_ae
        mixed = [
            {"action": "GOAL", "result": "Correct"},
            {"action": "PASS", "result": "Correct"},
        ]
        best = calibrated_action_ae(
            {"action": "GOAL", "result": "Correct"},
            time_used_percent=30.0,
            travel_m=5.0,
            action_count=10,
            results_list=mixed,
        )
        worst = calibrated_action_ae(
            {"action": "PRESS", "result": "Wrong"},
            time_used_percent=100.0,
            travel_m=20.0,
            action_count=10,
            results_list=[
                {"action": "PRESS", "result": "Wrong"},
                {"action": "PASS", "result": "Correct"},
            ],
        )
        single = calibrated_action_ae(
            {"action": "GOAL", "result": "Correct"},
            time_used_percent=30.0,
            travel_m=5.0,
            action_count=10,
        )
        self.assertAlmostEqual(best, 100.0)
        self.assertAlmostEqual(worst, 40.0 * (30.0 / 90.0))
        self.assertAlmostEqual(single, 0.40 * (10.0 / 90.0 * 100.0) + 60.0)

    def test_efficiency_uses_aet_in_the_action_formula(self):
        # PASS, Correct, 50% of the clock used, no travel.
        # Time used 50 → time score (50/70)*100. Movement 0 m is inside the best band.
        correct = {"action": "PASS", "result": "Correct", "actions_in_set": 10}
        time_score = (50.0 / 70.0) * 100.0
        expected = 0.40 * (10.0 / 90.0 * 100.0) + 0.30 * 100.0 + 0.20 * time_score + 0.10 * 100.0
        self.assertAlmostEqual(finish_balls_action_ae(correct, 50), expected)
        # Wrong uses accuracy 0. Full clock, best travel.
        wrong = {"action": "PASS", "result": "Wrong", "actions_in_set": 10}
        wrong_expected = 0.40 * (10.0 / 90.0 * 100.0) + 0.10 * 100.0
        self.assertAlmostEqual(finish_balls_action_ae(wrong, 0), wrong_expected)
        rows = [
            {"action": "PASS", "result": "Correct", "finish_balls": True,
             "balls_budget_sec": 30, "balls_clock_sec": 10, "actions_in_set": 2},
            {"action": "PASS", "result": "Wrong", "finish_balls": True,
             "balls_budget_sec": 30, "balls_clock_sec": 30, "actions_in_set": 2},
        ]
        clock = finish_balls_clock(rows)
        self.assertEqual(clock["aet_percent"], 0.0)
        self.assertAlmostEqual(
            finish_balls_efficiency(rows, clock["aet_percent"]),
            (finish_balls_action_ae(rows[0], 0.0, travel_m=0.0, action_count=2)
             + finish_balls_action_ae(rows[1], 0.0, travel_m=0.0, action_count=2)) / 2.0,
        )

    def test_real_mode_timeout_leftovers_burn_budget_and_formula_ae(self):
        """Real S3: unplayed T1a* Wrongs count — used=budget, AE from formula (not ~88)."""
        rows = [
            {"id": "S1", "action": "PASS", "result": "Correct", "movement": 194,
             "finish_balls": True, "balls_budget_sec": 60, "balls_clock_sec": 1.65,
             "ae": 87.7},
            {"id": "T1a2", "action": "PASS", "result": "Wrong", "movement": 0,
             "finish_balls": True, "balls_budget_sec": 60, "balls_clock_sec": 60, "ae": 3.0},
            {"id": "T1a3", "action": "PASS", "result": "Wrong", "movement": 0,
             "finish_balls": True, "balls_budget_sec": 60, "balls_clock_sec": 60, "ae": 3.0},
        ]
        clock = finish_balls_clock(rows, mode=1)
        self.assertEqual(clock["aet"], 60.0)
        self.assertEqual(clock["aet_percent"], 0.0)
        self.assertAlmostEqual(clock["aac"], 100.0 / 3.0)
        ae = finish_balls_efficiency(rows, clock["aet_percent"], mode=1)
        self.assertAlmostEqual(ae, finish_balls_efficiency(rows, clock["aet_percent"], mode=2))
        self.assertLess(ae, 70.0)

    def test_mode2_timeout_fillers_excluded_from_aet(self):
        rows = [
            {"id": "S1", "action": "PASS", "result": "Correct", "movement": 100,
             "finish_balls": True, "mode2_sim": True,
             "balls_budget_sec": 60, "balls_clock_sec": 12},
            {"id": "S2", "action": "PASS", "result": "Correct", "movement": 100,
             "finish_balls": True, "mode2_sim": True,
             "balls_budget_sec": 60, "balls_clock_sec": 24},
            {"id": "T1a3", "action": "PASS", "result": "Wrong", "movement": 0,
             "finish_balls": True, "mode2_sim": True,
             "balls_budget_sec": 60, "balls_clock_sec": 60, "ae": 3.0},
        ]
        clock = finish_balls_clock(rows, mode=2)
        real_clock = finish_balls_clock(rows, mode=1)
        self.assertEqual(clock["aet"], real_clock["aet"])
        self.assertEqual(clock["aet"], 60.0)
        self.assertEqual(clock["aac"], real_clock["aac"])

    def test_ten_of_twelve_never_reports_full_accuracy(self):
        """World Class / Elite: 10 Correct of 12 must not show 100% AAC."""
        from app import summarize_results_section_metrics, _overlay_shared_score_metrics

        field_a = [
            {
                "id": f"S{i}",
                "field": "A",
                "action": "PASS",
                "result": "Correct",
                "screens": [f"A{(i % 6) + 1}"],
                "finish_balls": True,
                "combined_field": True,
                "actions_in_set": 12,
                "balls_budget_sec": 48.6,
                "balls_clock_sec": float(i),
                "movement": 100,
                "video_index": 1,
            }
            for i in range(1, 7)
        ]
        field_b = [
            {
                "id": f"S{i + 10}",
                "field": "B",
                "action": "PASS",
                "result": "Correct",
                "screens": [f"B{(i % 6) + 1}"],
                "finish_balls": True,
                "combined_field": True,
                "actions_in_set": 12,
                "balls_budget_sec": 48.6,
                "balls_clock_sec": float(i + 6),
                "movement": 100,
                "video_index": 1,
            }
            for i in range(1, 5)
        ]
        field_b.append({
            "id": "T1a12",
            "field": "B",
            "action": "PASS",
            "result": "Wrong",
            "screens": ["B4"],
            "finish_balls": True,
            "combined_field": True,
            "actions_in_set": 12,
            "balls_budget_sec": 48.6,
            "balls_clock_sec": 48.6,
            "movement": 0,
            "video_index": 1,
        })
        # One half alone keeps its own count; rings use the merged board.
        alone = summarize_results_section_metrics(field_a)
        self.assertAlmostEqual(alone["aac"], 100.0)
        merged = summarize_results_section_metrics(field_a + field_b)
        self.assertAlmostEqual(merged["aac"], (10 / 12) * 100.0)
        self.assertEqual(merged["correct"], 10)
        self.assertEqual(merged["total_actions"], 12)
        overlaid = _overlay_shared_score_metrics(alone, merged)
        self.assertAlmostEqual(overlaid["aac"], (10 / 12) * 100.0)
        self.assertLess(overlaid["aac"], 100.0)

    def test_missing_last_foundation_ball_looks_like_the_same_thirty_second_board(self):
        """Wall rings must not score a 10-action test before the 10th row is saved."""
        from app import field_video_rows_complete, summarize_results_section_metrics

        rows = []
        for i, clock in enumerate((4.45, 8.55, 9.85, 11.34, 12.49, 13.80, 14.98, 15.82, 17.37), start=1):
            rows.append({
                "id": f"S{i}",
                "action": "PASS",
                "result": "Correct",
                "finish_balls": True,
                "actions_in_set": 10,
                "balls_budget_sec": 30.0,
                "balls_clock_sec": clock,
                "video_index": 1,
                "total_distance": 0,
            })
        self.assertFalse(field_video_rows_complete(rows, 1))
        early = summarize_results_section_metrics(rows)
        self.assertEqual(early["correct"], 9)
        self.assertEqual(early["wrong"], 1)
        self.assertAlmostEqual(early["aac"], 90.0)
        self.assertAlmostEqual(early["aet"], 30.0)
        # All PASS: priority is 10. Nine Correct and one missing Wrong, full clock, 0 m.
        correct_ae = 0.40 * (10.0 / 90.0 * 100.0) + 0.30 * 100.0 + 0.10 * 100.0
        wrong_ae = 0.40 * (10.0 / 90.0 * 100.0) + 0.10 * 100.0
        self.assertAlmostEqual(early["avg_ae"], (9.0 * correct_ae + wrong_ae) / 10.0)

        rows.append({
            "id": "S10",
            "action": "PASS",
            "result": "Correct",
            "finish_balls": True,
            "actions_in_set": 10,
            "balls_budget_sec": 30.0,
            "balls_clock_sec": 18.76,
            "video_index": 1,
            "total_distance": 0,
        })
        self.assertTrue(field_video_rows_complete(rows, 1))
        done = summarize_results_section_metrics(rows)
        self.assertEqual(done["correct"], 10)
        self.assertEqual(done["wrong"], 0)
        self.assertAlmostEqual(done["aac"], 100.0)
        self.assertAlmostEqual(done["aet"], 18.76)
        self.assertNotAlmostEqual(done["avg_ae"], early["avg_ae"])
        self.assertLess(done["aet"], 30.0)

    def test_timeout_fillers_do_not_hide_an_all_correct_finish(self):
        from app import summarize_results_section_metrics

        rows = []
        for i in range(1, 11):
            rows.append({
                "id": f"S{i}",
                "action": "PASS",
                "result": "Correct",
                "finish_balls": True,
                "actions_in_set": 10,
                "balls_budget_sec": 30.0,
                "balls_clock_sec": 20.0,
                "video_index": 1,
            })
        for i in range(1, 11):
            rows.append({
                "id": f"T1a{i}",
                "action": "PASS",
                "result": "Wrong",
                "finish_balls": True,
                "actions_in_set": 10,
                "balls_budget_sec": 30.0,
                "balls_clock_sec": 30.0,
                "video_index": 1,
            })
        rows.append({
            "id": "S48",
            "action": "PASS",
            "result": "Wrong",
            "finish_balls": True,
            "actions_in_set": 10,
            "balls_budget_sec": 30.0,
            "balls_clock_sec": 30.0,
            "video_index": 1,
        })
        board = summarize_results_section_metrics(rows)
        self.assertEqual(board["correct"], 10)
        self.assertEqual(board["wrong"], 0)
        self.assertAlmostEqual(board["aac"], 100.0)
        self.assertAlmostEqual(board["aet"], 20.0)

    def test_no_correct_finish_scores_every_ring_zero(self):
        from app import summarize_results_section_metrics

        rows = [{
            "id": f"T1a{i}",
            "action": "PASS",
            "result": "Wrong",
            "finish_balls": True,
            "actions_in_set": 10,
            "balls_budget_sec": 30.0,
            "balls_clock_sec": 30.0,
            "video_index": 1,
            "total_distance": 15,
        } for i in range(1, 11)]
        board = summarize_results_section_metrics(rows)
        self.assertEqual(board["correct"], 0)
        self.assertEqual(board["aac"], 0.0)
        self.assertEqual(board["avg_ae"], 0.0)
        self.assertEqual(board["aet"], 0.0)
        self.assertEqual(board["total_distance"], 0.0)

    def test_mixed_actions_keep_goal_and_pass_priorities(self):
        from app import apply_calibrated_section_ae

        mixed = [
            {"action": "GOAL", "result": "Correct", "actions_in_set": 2},
            {"action": "PASS", "result": "Correct", "actions_in_set": 2},
        ]
        board = apply_calibrated_section_ae(
            {"aet": 9.0, "aet_session_display": "30.00s", "total_actions": 2, "total_distance": 0.0},
            mixed,
        )
        goal = 0.40 * 100.0 + 30.0 + 20.0 + 10.0
        pass_ae = 0.40 * (70.0 / 90.0 * 100.0) + 30.0 + 20.0 + 10.0
        self.assertAlmostEqual(board["avg_ae"], (goal + pass_ae) / 2.0)

        same = [
            {"action": "PASS", "result": "Correct", "actions_in_set": 2},
            {"action": "PASS", "result": "Correct", "actions_in_set": 2},
        ]
        flat = apply_calibrated_section_ae(
            {"aet": 9.0, "aet_session_display": "30.00s", "total_actions": 2, "total_distance": 0.0},
            same,
        )
        flat_ae = 0.40 * (10.0 / 90.0 * 100.0) + 30.0 + 20.0 + 10.0
        self.assertAlmostEqual(flat["avg_ae"], flat_ae)

    def test_sum_reference_display_does_not_advance_the_answer_clock(self):
        window = player.SmartPlayerWindow.__new__(player.SmartPlayerWindow)
        window._budget_started_at = 100.0
        window._budget_pause_at = None
        window._budget_test = 1
        window._label_phase = "action"
        entry = {"budget_ms": 120000, "test_num": 1}
        window._pause_budget_for_reference()
        paused_at = window._budget_pause_at
        self.assertIsNotNone(paused_at)
        window._label_phase = "encode"
        # Encode must not start or consume the answer clock.
        remain = player.SmartPlayerWindow._budget_remaining_ms(window, entry)
        self.assertEqual(remain, int(round(120000 - (paused_at - 100.0) * 1000.0)))
        window._budget_pause_at = paused_at
        window._resume_budget_after_reference()
        self.assertIsNone(window._budget_pause_at)
        self.assertGreater(window._budget_started_at, 100.0)

    def test_combined_cue_copies_answer_clock_onto_both_fields(self):
        path = player.IMAGE_ACTION_CUE_FILE
        previous = None
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as handle:
                previous = handle.read()
        try:
            player._write_image_action_cue(
                True,
                {"A": ["A1"], "B": ["B1"]},
                seq=3,
                action="PASS",
                finish_balls=True,
                budget_elapsed_sec=8.4,
                budget_total_sec=120.0,
                combined_field=True,
                keep_other_fields=False,
            )
            with open(path, encoding="utf-8") as handle:
                cue = json.load(handle)
            self.assertAlmostEqual(cue["fields"]["A"]["budget_elapsed_sec"], 8.4)
            self.assertAlmostEqual(cue["fields"]["B"]["budget_elapsed_sec"], 8.4)
            self.assertAlmostEqual(cue["fields"]["A"]["budget_total_sec"], 120.0)
            self.assertAlmostEqual(cue["fields"]["B"]["budget_total_sec"], 120.0)
        finally:
            if previous is None:
                if os.path.isfile(path):
                    os.remove(path)
            else:
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(previous)


if __name__ == "__main__":
    unittest.main()
