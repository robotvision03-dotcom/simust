"""DO elders profiles: register, search, and trend summaries."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import elders_profiles  # noqa: E402


class EldersProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["SIMUST_ELDERS_DATA_DIR"] = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("SIMUST_ELDERS_DATA_DIR", None)

    def test_register_search_and_trend(self):
        rec = elders_profiles.register_elder(
            {"id": "elena01", "name": "Elena", "surname": "Rossi", "age": 72, "notes": "left hip"}
        )
        self.assertEqual(rec["id"], "elena01")
        found = elders_profiles.search_elders("rossi")
        self.assertEqual(len(found), 1)
        elders_profiles.record_sample(
            "elena01",
            {"5": {"pose": "STAND", "person": True}, "2": {"pose": "STAND", "person": True}},
        )
        elders_profiles.record_sample(
            "elena01",
            {"5": {"pose": "SIT", "person": True}, "2": {"pose": "SIT", "person": True}},
        )
        profile = elders_profiles.elder_profile("elena01")
        self.assertEqual(profile["totals"]["sessions"], 1)
        self.assertEqual(profile["totals"]["stand"], 1)
        self.assertEqual(profile["totals"]["sit"], 1)
        self.assertEqual(len(profile["trend"]), 1)

    def test_rejects_young_age(self):
        with self.assertRaises(ValueError):
            elders_profiles.register_elder({"id": "kid", "name": "A", "surname": "B", "age": 12})


class LoginHubRouteTests(unittest.TestCase):
    def test_login_get_serves_hub(self):
        with open(os.path.join(ROOT, "app.py"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn('async def hub_login_page', text)
        self.assertIn('@app.get("/academy"', text)
        self.assertIn('@app.get("/do"', text)
        self.assertIn('"/api/do/elders"', text)


if __name__ == "__main__":
    unittest.main()
