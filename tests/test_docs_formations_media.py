"""Docs formations must stay embeddable and keep their media folders named."""

from __future__ import annotations

import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class DocsFormationsEmbedTests(unittest.TestCase):
    def test_caddy_allows_docs_iframe(self):
        with open(os.path.join(ROOT, "deploy", "Caddyfile"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("not path /docs /docs/*", text)
        self.assertIn("header @framed X-Frame-Options DENY", text)
        self.assertNotRegex(text, r"(?m)^\s*X-Frame-Options DENY\s*$")

    def test_coach_guide_loads_formations_without_framed_navigation(self):
        with open(os.path.join(ROOT, "static", "coach_guide.js"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("function DocsEmbed", text)
        self.assertIn("srcDoc", text)
        self.assertIn('fetch(parts.url, { credentials: "same-origin", cache: "no-store" })', text)

    def test_players_scenarios_media_exists_locally(self):
        with open(
            os.path.join(ROOT, "docs", "players_scenarios.html"),
            encoding="utf-8",
            errors="replace",
        ) as fh:
            html = fh.read()
        srcs = sorted(set(re.findall(r"""(?:src|poster)=["']([^"']+)["']""", html)))
        self.assertGreater(len(srcs), 20)
        missing = []
        for src in srcs:
            if not src.startswith("/static/Players-"):
                continue
            path = os.path.join(ROOT, src.lstrip("/").replace("/", os.sep))
            if not os.path.isfile(path):
                missing.append(src)
        self.assertEqual(missing, [])
        self.assertIn('class="lazy-video"', html)
        self.assertIn("data-src=", html)
        self.assertNotIn('<video src="', html)


if __name__ == "__main__":
    unittest.main()
