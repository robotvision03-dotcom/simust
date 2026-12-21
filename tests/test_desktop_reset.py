"""Desktop launcher must recognize lab widgets and leave other programs alone."""

from __future__ import annotations

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import simust_desktop  # noqa: E402


HOME = r"C:\Users\siama\Documents\simust"


class LabServiceMatchTests(unittest.TestCase):
    def test_matches_lab_server_player_camera_and_recorder(self):
        self.assertTrue(
            simust_desktop.command_is_lab_service(
                rf"{HOME}\app.py",
                HOME,
                "python.exe",
            )
        )
        self.assertTrue(
            simust_desktop.command_is_lab_service(
                rf"python.exe {HOME}\smart_simust_player.py L02-Activated",
                HOME,
                "python.exe",
            )
        )
        self.assertTrue(
            simust_desktop.command_is_lab_service(
                rf"python.exe {HOME}\simust_realtime.py",
                HOME,
                "python.exe",
            )
        )
        self.assertTrue(
            simust_desktop.command_is_lab_service(
                r"ffmpeg -i - C:\Users\siama\Documents\simust_realtime_recordings\clip.mp4",
                HOME,
                "ffmpeg.exe",
            )
        )

    def test_ignores_unrelated_python_and_ffmpeg(self):
        self.assertTrue(
            simust_desktop.command_is_lab_service(
                r"python.exe C:\Users\siama\Documents\simust\_tmp_lab_heartbeat.py",
                HOME,
                "python.exe",
            )
        )
        self.assertFalse(
            simust_desktop.command_is_lab_service(
                r"ffmpeg -i other.mp4 out.mp4",
                HOME,
                "ffmpeg.exe",
            )
        )
        self.assertFalse(
            simust_desktop.command_is_lab_service(
                r"python.exe C:\other\app.py",
                HOME,
                "python.exe",
            )
        )


if __name__ == "__main__":
    unittest.main()
