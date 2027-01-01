import unittest

import simust_progress


ALL = [
    "L00-Foundation",
    "L01-Entry/S0.T1",
    "L01-Entry/S0.T2",
    "L02-Activated/S0.T1",
]


class LevelLockModeTests(unittest.TestCase):
    def _progress(self):
        return {
            "current_level": "L01-Entry/S0.T1",
            "current_playlist": "",
            "unlocked_levels": ["L00-Foundation", "L01-Entry/S0.T1"],
            "unlocked_playlists": ["SF-30N"],
            "completed_levels": [],
            "eligible_levels": [],
            "manually_locked_levels": [],
            "manually_locked_playlists": [],
            "level_lock_mode": "current",
        }

    def test_unlock_all_opens_every_test_and_current_restores_the_mixed_state(self):
        progress = self._progress()
        simust_progress.apply_level_lock_mode(progress, "unlock_all", ALL)
        self.assertEqual(progress["level_lock_mode"], "unlock_all")
        self.assertIn("L02-Activated/S0.T1", progress["unlocked_levels"])
        self.assertIn("SF-180N", progress["unlocked_playlists"])
        simust_progress.note_level_lock_override(
            progress, level_id="L02-Activated/S0.T1", locked=True
        )
        simust_progress.mark_manual_lock(progress, level_id="L02-Activated/S0.T1")
        simust_progress.apply_level_lock_mode(progress, "unlock_all", ALL)
        self.assertNotIn("L02-Activated/S0.T1", progress["unlocked_levels"])
        self.assertIn("L01-Entry/S0.T2", progress["unlocked_levels"])
        simust_progress.apply_level_lock_mode(progress, "current", ALL)
        self.assertEqual(progress["level_lock_mode"], "current")
        self.assertEqual(
            progress["unlocked_levels"],
            ["L00-Foundation", "L01-Entry/S0.T1"],
        )
        self.assertEqual(progress["unlocked_playlists"], ["SF-30N"])

    def test_lock_all_closes_open_tests_and_current_brings_them_back(self):
        progress = self._progress()
        simust_progress.apply_level_lock_mode(progress, "lock_all", ALL)
        self.assertNotIn("L01-Entry/S0.T1", progress["unlocked_levels"])
        self.assertNotIn("SF-30N", progress["unlocked_playlists"])
        ok, _reason = simust_progress.can_play(progress, "L01-Entry/S0.T1")
        self.assertFalse(ok)
        simust_progress.apply_level_lock_mode(progress, "current", ALL)
        self.assertIn("L01-Entry/S0.T1", progress["unlocked_levels"])
        ok, _reason = simust_progress.can_play(progress, "L01-Entry/S0.T1")
        self.assertTrue(ok)


if __name__ == "__main__":
    unittest.main()
