"""Public tablet operator command queue."""

import os
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import simust_remote  # noqa: E402


class RemoteQueueTests(unittest.TestCase):
    def setUp(self):
        handle = tempfile.NamedTemporaryFile(delete=False, suffix=".json")
        handle.close()
        os.remove(handle.name)
        self.tmp_name = handle.name
        simust_remote.COMMANDS_FILE = self.tmp_name

    def tearDown(self):
        try:
            os.remove(self.tmp_name)
        except OSError:
            pass

    def test_enqueue_and_take(self):
        item = simust_remote.enqueue(
            "start-realtime-playback",
            {"player_id": "james", "level": "L00-Foundation", "subdirectory": "SF-30N", "simulation_enabled": True},
            "coach1",
        )
        self.assertEqual(item["action"], "start-realtime-playback")
        taken = simust_remote.take_pending()
        self.assertEqual(len(taken), 1)
        self.assertEqual(taken[0]["payload"]["subdirectory"], "SF-30N")
        self.assertEqual(simust_remote.take_pending(), [])

    def test_peek_then_ack(self):
        item = simust_remote.enqueue("stop-realtime", {}, "james")
        peeked = simust_remote.peek_pending()
        self.assertEqual(len(peeked), 1)
        self.assertEqual(peeked[0]["id"], item["id"])
        self.assertEqual(len(simust_remote.peek_pending()), 1)
        self.assertEqual(simust_remote.ack_ids([item["id"]]), 1)
        self.assertEqual(simust_remote.peek_pending(), [])

    def test_rejects_unknown_action(self):
        with self.assertRaises(ValueError):
            simust_remote.enqueue("cameras", {}, "coach1")

    def test_homography_actions_are_allowed(self):
        item = simust_remote.enqueue("homography-save", {"camera": "camera-1"}, "admin")
        self.assertEqual(item["action"], "homography-save")

    def test_cabinet_controls_action_is_allowed(self):
        item = simust_remote.enqueue(
            "cabinet-controls",
            {"system_on": True, "screensaver_on": True},
            "admin",
        )
        self.assertEqual(item["action"], "cabinet-controls")
        self.assertTrue(item["payload"]["screensaver_on"])

    def test_join_realtime_field_action_is_allowed(self):
        item = simust_remote.enqueue(
            "join-realtime-field",
            {"field": "B", "level": "L01-Entry", "player_id": "james"},
            "admin",
        )
        self.assertEqual(item["action"], "join-realtime-field")
        self.assertEqual(item["payload"]["field"], "B")

    def test_status_roundtrip(self):
        simust_remote.set_status({"playback-status": {"state": "playing"}})
        status = simust_remote.get_status()
        self.assertTrue(status.get("lab_online"))
        self.assertEqual(status["playback-status"]["state"], "playing")

    def test_stale_commands_are_dropped(self):
        prev_ttl = simust_remote.REMOTE_COMMAND_TTL_SEC
        simust_remote.REMOTE_COMMAND_TTL_SEC = 1
        try:
            item = simust_remote.enqueue("stop-realtime", {"abort": True}, "admin")
            item["created_at"] = "2020-01-01T00:00:00"
            simust_remote.enqueue("start-realtime-playback", {"player_id": "james"}, "admin")
            # Rewrite the first command to an expired timestamp.
            state = simust_remote._load()
            state["pending"][0]["created_at"] = "2020-01-01T00:00:00"
            simust_remote._save(state)
            pending = simust_remote.peek_pending()
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["action"], "start-realtime-playback")
        finally:
            simust_remote.REMOTE_COMMAND_TTL_SEC = prev_ttl

    def test_stop_priority_before_start(self):
        simust_remote.enqueue("start-realtime-playback", {"player_id": "james"}, "admin")
        simust_remote.enqueue("stop-realtime", {"operator_stop": True}, "admin")
        taken = simust_remote.take_pending()
        self.assertEqual(len(taken), 2)
        self.assertEqual(taken[0]["action"], "stop-realtime")
        self.assertEqual(taken[1]["action"], "start-realtime-playback")

    def test_wait_take_wakes_on_enqueue(self):
        result = []

        def waiter():
            result.extend(simust_remote.wait_take_pending(timeout_sec=2.0, limit=5))

        thread = threading.Thread(target=waiter)
        thread.start()
        time.sleep(0.15)
        simust_remote.enqueue("pause-realtime", {"paused": True}, "coach")
        thread.join(timeout=3.0)
        self.assertTrue(result)
        self.assertEqual(result[0]["action"], "pause-realtime")

    def test_first_realtime_app_blocks_the_second(self):
        simust_remote.set_status({
            "playback-status": {"state": "playing", "processes_alive": True, "session_active": True}
        })
        first = simust_remote.claim_realtime_lock("simust", client="android", device_id="phone-a")
        self.assertEqual(first["device_id"], "phone-a")
        with self.assertRaises(PermissionError):
            simust_remote.claim_realtime_lock("simust", client="android", device_id="phone-b")
        blocked = simust_remote.realtime_lock_blocks(
            "simust", "set-simulation", device_id="phone-b", payload={"fields": {"A": False, "B": False}}
        )
        self.assertTrue(blocked)
        self.assertIn("Stop", blocked)
        self.assertIsNone(
            simust_remote.realtime_lock_blocks("simust", "pause-realtime", device_id="phone-a")
        )
        again = simust_remote.claim_realtime_lock("simust", client="android", device_id="phone-a")
        self.assertEqual(again["device_id"], "phone-a")

    def test_closed_lab_goes_offline_and_clears_ghost_play(self):
        simust_remote.set_status({
            "playback-status": {
                "state": "playing",
                "processes_alive": True,
                "session_active": True,
            }
        })
        simust_remote.claim_realtime_lock("simust", device_id="phone-a")
        simust_remote.enqueue("start-realtime-playback", {"player_id": "james"}, "simust")
        state = simust_remote._load()
        state["status"]["updated_at"] = "2020-01-01T00:00:00"
        simust_remote._save(state)
        status = simust_remote.get_status()
        self.assertFalse(status.get("lab_online"))
        self.assertEqual(status["playback-status"]["state"], "idle")
        self.assertFalse(status["playback-status"]["processes_alive"])
        self.assertFalse(status.get("operator_lock"))
        self.assertEqual(simust_remote.peek_pending(), [])

    def test_play_lock_does_not_mark_a_dead_lab_online(self):
        simust_remote.mark_offline()
        before = simust_remote.get_status()
        self.assertFalse(before.get("lab_online"))
        simust_remote.claim_realtime_lock("simust", device_id="phone-a")
        after = simust_remote.get_status()
        self.assertFalse(after.get("lab_online"))

    def test_realtime_lock_releases_after_stop(self):
        simust_remote.set_status({
            "playback-status": {"state": "playing", "processes_alive": True}
        })
        simust_remote.claim_realtime_lock("coach", device_id="phone-a")
        simust_remote.release_realtime_lock("coach", device_id="phone-a")
        simust_remote.set_status({
            "playback-status": {"state": "idle", "processes_alive": False, "session_active": False}
        })
        claimed = simust_remote.claim_realtime_lock("coach", device_id="phone-b")
        self.assertEqual(claimed["device_id"], "phone-b")

    def test_stale_realtime_lock_clears_when_idle(self):
        """Second phone must not see a ghost lock after the first Stop / close."""
        simust_remote.set_status({
            "playback-status": {"state": "playing", "processes_alive": True, "session_active": True}
        })
        simust_remote.claim_realtime_lock("simust", device_id="phone-a")
        simust_remote.set_status({
            "playback-status": {"state": "idle", "processes_alive": False, "session_active": False},
            "operator_lock": {
                "kind": "realtime",
                "actor": "simust",
                "device_id": "phone-a",
            },
        })
        # Force-write a leftover lock while idle (simulates closed app before push).
        with simust_remote._LOCK:
            state = simust_remote._load()
            status = dict(state.get("status") or {})
            status["operator_lock"] = {
                "kind": "realtime",
                "actor": "simust",
                "device_id": "phone-a",
            }
            status["playback-status"] = {
                "state": "idle",
                "processes_alive": False,
                "session_active": False,
            }
            status["lab_online"] = True
            status["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            state["status"] = status
            simust_remote._save(state)
        status = simust_remote.get_status()
        self.assertFalse(status.get("operator_lock"))
        claimed = simust_remote.claim_realtime_lock("simust", device_id="phone-b")
        self.assertEqual(claimed["device_id"], "phone-b")


if __name__ == "__main__":
    unittest.main()
