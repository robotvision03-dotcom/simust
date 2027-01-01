"""Docs Welcome must list the live ladder totals."""

from __future__ import annotations

import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class DocsWelcomeStatsTests(unittest.TestCase):
    def test_welcome_software_statistics(self):
        with open(os.path.join(ROOT, "static", "coach_guide.js"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn('text: "Software statistics"', text)
        self.assertIn("SOFTWARE_LEVELS", text)
        self.assertIn('["Levels (bands)", String(tot.levels)]', text)
        self.assertIn('["Tests on the full ladder", formatCount(tot.tests)]', text)
        self.assertIn('["Actions across all tests", formatCount(tot.actions)]', text)
        self.assertIn('{ level: "Foundation", components: "4 playlists", sets: 4, testsEach: 5, actionsEach: "10", tests: 20, actions: 200 }', text)
        self.assertIn('{ level: "World Class", components: "5", sets: 25, testsEach: 5, actionsEach: "15", tests: 125, actions: 1875 }', text)
        self.assertIn('{ level: "Elite", components: "5", sets: 25, testsEach: 5, actionsEach: "10 or 12", tests: 125, actions: 1400 }', text)
        # 4 + 10 + 15 + 20 + 25 + 25 sets; 20 + 50 + 75 + 100 + 125 + 125 tests;
        # 200 + 500 + 750 + 1000 + 1400 + 1875 actions.
        self.assertEqual(4 + 10 + 15 + 20 + 25 + 25, 99)
        self.assertEqual(20 + 50 + 75 + 100 + 125 + 125, 495)
        self.assertEqual(200 + 500 + 750 + 1000 + 1400 + 1875, 5725)


if __name__ == "__main__":
    unittest.main()
