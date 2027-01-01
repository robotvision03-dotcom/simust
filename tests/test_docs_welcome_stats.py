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

    def test_docs_results_computation_section(self):
        with open(os.path.join(ROOT, "static", "coach_guide.js"), encoding="utf-8") as fh:
            guide = fh.read()
        self.assertIn('{ id: "results", label: "Computing results" }', guide)
        self.assertIn("results: pageResults", guide)
        self.assertIn("function pageResults()", guide)
        self.assertIn("Per-video board", guide)
        self.assertIn("Final board", guide)
        self.assertIn("Every action the same type, for example all PASS or all GOAL", guide)
        self.assertIn("The execution clock starts when the answer screens appear and records the clock when the ball reaches the goal.", guide)
        self.assertIn("the final board averages those boards", guide)
        self.assertIn("Level computing scenarios", guide)
        self.assertIn("Used time is the answer clock at each goal.", guide)

    def test_docs_use_content_labels_not_series_s(self):
        with open(os.path.join(ROOT, "static", "coach_guide.js"), encoding="utf-8") as fh:
            guide = fh.read()
        self.assertNotRegex(guide, r"\bS[0-4]\b")
        self.assertIn("Players 2 C1 · Players C2 · Numbers C3 · Divergent C4 · Sum C5", guide)
        with open(os.path.join(ROOT, "docs", "players_scenarios.html"), encoding="utf-8", errors="replace") as fh:
            html = fh.read()
        self.assertNotIn("/ S0", html)
        self.assertNotIn("/ S1", html)
        self.assertNotIn("/ S4", html)
        self.assertIn("Elite Players 1 (C1)", html)
        self.assertIn("World Class Players 2 (C1)", html)


if __name__ == "__main__":
    unittest.main()
