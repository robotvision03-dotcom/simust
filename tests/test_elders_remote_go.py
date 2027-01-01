"""DO must open Elders on the operator host, including the remote relay."""

from __future__ import annotations

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import simust_elders_proxy  # noqa: E402
import simust_remote  # noqa: E402


class EldersRemoteGoTests(unittest.TestCase):
    def test_hub_do_opens_elders_and_go_stays_empty(self):
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertNotIn("http://127.0.0.1:8000/elders/go", text)
        self.assertIn("hubPath === '/login'", text)
        self.assertIn("/academy", text)
        self.assertIn("'/do'", text)
        self.assertIn("/elders/go", text)
        self.assertIn("SIMUST_ASSET_BASE", text)
        self.assertIn("This project is empty for now.", text)
        self.assertNotIn("if (kind === 'go')", text)
        self.assertIn("Opening the Elders project.", text)
        elders_app = os.path.join(os.path.dirname(ROOT), "elders", "app.py")
        with open(elders_app, encoding="utf-8") as fh:
            elders_text = fh.read()
        self.assertIn('id="game1Btn"', elders_text)
        self.assertIn("Game 1", elders_text)
        self.assertIn('id="poseBtn"', elders_text)
        self.assertIn("Pose estimation", elders_text)
        self.assertIn('post("/pose"', elders_text)
        self.assertIn("Opening the Elders profile page.", text)
        self.assertIn("kind === 'play'", text)
        self.assertIn("'/play'", text)
        self.assertNotIn("COMING SOON", text)

    def test_rewrite_keeps_elders_calls_on_this_host(self):
        html = (
            '<a class="btn" href="/settings">Settings</a>'
            '<button id="game1Btn" type="button" disabled>Game 1</button>'
            '<a class="btn ghost" href="/">Back to live</a>'
            'const data=await (await fetch("/status")).json();'
            'await post("/start", {mode:feedMode});'
            'await post("/game1", {on:true});'
            'img.src="/stream/stitch?t="+Date.now();'
            'await (await fetch("/api/zones")).json();'
        )
        out = simust_elders_proxy.rewrite_elders_html(html)
        self.assertIn('href="/elders/settings"', out)
        self.assertIn('id="game1Btn"', out)
        self.assertIn("Game 1", out)
        self.assertIn('href="/elders/"', out)
        self.assertIn('fetch("/elders/status")', out)
        self.assertIn('post("/elders/start"', out)
        self.assertIn('post("/elders/game1"', out)
        self.assertIn('fetch("/elders/api/zones")', out)
        self.assertIn('img.src="/elders/frame.jpg?t="+Date.now();', out)
        self.assertNotIn('fetch("/status")', out)
        self.assertNotIn("/elders/elders/", out)

    def test_start_elders_is_a_remote_action(self):
        self.assertIn("start-elders", simust_remote.ALLOWED_ACTIONS)

    def test_public_host_can_open_elders_paths(self):
        with open(os.path.join(ROOT, "simust_security.py"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertNotIn('"/elders"', text)


if __name__ == "__main__":
    unittest.main()
