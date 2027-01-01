"""Game 1 arm steering: raised left steps left, raised right steps right."""

from __future__ import annotations

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import game1_steer  # noqa: E402


def _pose(left_wrist_y: float, right_wrist_y: float):
    points = [(0.0, 0.0, 0.0)] * 17
    points[5] = (0.40, 0.35, 0.9)
    points[6] = (0.60, 0.35, 0.9)
    points[9] = (0.38, left_wrist_y, 0.9)
    points[10] = (0.62, right_wrist_y, 0.9)
    points[11] = (0.43, 0.62, 0.9)
    points[12] = (0.57, 0.62, 0.9)
    return points


class Game1SteerTests(unittest.TestCase):
    def test_left_arm_up_steers_left(self):
        out = game1_steer.steer_from_keypoints(_pose(0.18, 0.40))
        self.assertTrue(out["ready"])
        self.assertEqual(out["steer"], "left")

    def test_right_arm_up_steers_right(self):
        out = game1_steer.steer_from_keypoints(_pose(0.40, 0.18))
        self.assertTrue(out["ready"])
        self.assertEqual(out["steer"], "right")

    def test_level_or_lowered_arms_go_straight(self):
        out = game1_steer.steer_from_keypoints(_pose(0.40, 0.40))
        self.assertEqual(out["steer"], "straight")
        down = game1_steer.steer_from_keypoints(_pose(0.58, 0.58))
        self.assertEqual(down["steer"], "straight")

    def test_missing_wrists_stay_straight(self):
        out = game1_steer.steer_from_keypoints([])
        self.assertFalse(out["ready"])
        self.assertEqual(out["steer"], "straight")


if __name__ == "__main__":
    unittest.main()
