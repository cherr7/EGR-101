import importlib.util
import json
import subprocess
import tempfile
from pathlib import Path
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

spec = importlib.util.spec_from_file_location("scanner_watchdog", Path(__file__).with_name("watchdog.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class WatchdogTests(unittest.TestCase):
    def test_startup_then_missing_page(self):
        state = module.Health(100)
        self.assertIsNone(state.restart_reason(144))
        self.assertIn("startup", state.restart_reason(145))

    def test_healthy_page_stays_running(self):
        state = module.Health(0)
        state.observe(dict(focused=True, visible=True, capture_ready=True), 60)
        self.assertIsNone(state.restart_reason(74))

    def test_unfocused_hidden_and_missing_capture_expire(self):
        for field in ("focused", "visible", "capture_ready"):
            with self.subTest(field=field):
                state = module.Health(0)
                state.observe(dict(focused=True, visible=True, capture_ready=True), 60)
                payload = dict(focused=True, visible=True, capture_ready=True)
                payload[field] = False
                state.observe(payload, 70)
                self.assertIsNotNone(state.restart_reason(76))

    def test_usable_owned_input_bridge_tolerates_focus_loss_only(self):
        state = module.Health(0)
        state.observe(dict(focused=False, visible=True, capture_ready=True, input_bridge=True), 70)
        self.assertIsNone(state.restart_reason(76))
        state = module.Health(0)
        state.observe(dict(focused=True, visible=False, capture_ready=True, input_bridge=True), 70)
        self.assertIsNotNone(state.restart_reason(76))
        state = module.Health(0)
        state.observe(dict(focused=False, visible=True, capture_ready=True, input_bridge=False), 70)
        self.assertIsNotNone(state.restart_reason(76))
        with self.assertRaises(ValueError):
            state.observe(dict(focused=True, visible=True, capture_ready=True, input_bridge="yes"), 80)

    def test_socket_connection_without_reader_does_not_hide_focus_failure(self):
        state = module.Health(0)
        # runtime.js sends input_bridge from fabricInputBridgeReady, not socket state.
        state.observe(dict(focused=False, visible=True, capture_ready=True, input_bridge=False), 70)
        self.assertIsNotNone(state.restart_reason(76))
        runtime = Path(__file__).with_name("runtime.js").read_text()
        self.assertIn("input_bridge:window.fabricInputBridgeReady===true", runtime)

    def test_frozen_screen_expires_even_with_working_input(self):
        state = module.Health(0)
        state.observe(dict(focused=True, visible=True, capture_ready=True, input_bridge=True, painting=True), 60)
        state.observe(dict(focused=True, visible=True, capture_ready=True, input_bridge=True, painting=False), 70)
        self.assertIsNotNone(state.restart_reason(76))
        with self.assertRaises(ValueError):
            state.observe(dict(focused=True, visible=True, capture_ready=True, painting="no"), 80)
        runtime = Path(__file__).with_name("runtime.js").read_text()
        self.assertIn("painting:performance.now()-lastFrame<5000", runtime)

    def test_restart_gets_new_startup_grace(self):
        state = module.Health(0)
        state.restarted(100)
        self.assertIsNone(state.restart_reason(144))
        self.assertIsNotNone(state.restart_reason(145))

    def test_api_offline_does_not_trigger_restart(self):
        state = module.Health(0)
        state.observe(dict(focused=True, visible=True, capture_ready=True, api_healthy=False), 100)
        self.assertIsNone(state.restart_reason(110))

    def test_malformed_state_rejected(self):
        for payload in ({}, {"focused": "true"}, None):
            with self.assertRaises(ValueError):
                module.Health(0).observe(payload, 50)

    def test_loopback_http_receiver(self):
        health = module.Health(0)
        folder = tempfile.mkdtemp()
        room = module.RoomMemory(Path(folder) / "room.json")
        server = ThreadingHTTPServer(("127.0.0.1", 0), module.handler_for(health, clock=lambda: 60, room=room))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = "http://127.0.0.1:" + str(server.server_port) + "/heartbeat"
            request = urllib.request.Request(endpoint, data=json.dumps(dict(focused=True, visible=True, capture_ready=True)).encode(), headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(request) as response:
                self.assertEqual((response.status, json.load(response)["station"]), (200, None))
            # A room picked on the screen is saved to disk and survives a new watchdog (a reboot).
            chosen = dict(focused=True, visible=True, capture_ready=True, station="ppe-door")
            with urllib.request.urlopen(urllib.request.Request(endpoint, data=json.dumps(chosen).encode())) as response:
                self.assertEqual(json.load(response)["station"], "ppe-door")
            self.assertEqual(module.RoomMemory(Path(folder) / "room.json").load(), "ppe-door")
            with self.assertRaises(urllib.error.HTTPError) as bad:
                urllib.request.urlopen(urllib.request.Request(endpoint, data=json.dumps({**chosen, "station": "lobby"}).encode()))
            self.assertEqual(bad.exception.code, 400)
            bad.exception.close()
            self.assertIsNone(health.restart_reason(70))
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(urllib.request.Request(endpoint, data=b"{}"))
            self.assertEqual(error.exception.code, 400)
            error.exception.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_exit_route_answers_then_stops_kiosk_units_once(self):
        calls, done = [], threading.Event()
        server = ThreadingHTTPServer(("127.0.0.1", 0), module.handler_for(module.Health(0), on_exit=lambda: (calls.append(1), done.set())))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            base = "http://127.0.0.1:" + str(server.server_port)
            with urllib.request.urlopen(urllib.request.Request(base + "/exit", data=b"", method="POST")) as response:
                self.assertEqual(response.status, 202)
            self.assertTrue(done.wait(2))
            self.assertEqual(calls, [1])
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(urllib.request.Request(base + "/other", data=b"", method="POST"))
            self.assertEqual(error.exception.code, 404)
            error.exception.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_exit_stops_browser_input_and_watchdog_but_not_the_agent(self):
        self.assertEqual(set(module.EXIT_UNITS), {"fabric-scanner-browser.service", "fabric-scanner-input.service",
                                                  "fabric-scanner-watchdog.service"})
        nginx = Path(__file__).with_name("nginx.conf.template").read_text()
        self.assertIn("location = /station/exit", nginx)
        self.assertIn("limit_except POST { deny all; }", nginx)
        self.assertIn("listen 127.0.0.1:8080", nginx)


if __name__ == "__main__":
    unittest.main()


class DisplayTest(unittest.TestCase):
    SCREEN = "DSI-2 \"(null)\"\n  Enabled: yes\n  Transform: {}\nHDMI-A-1 \"x\"\n  Enabled: yes\n  Transform: normal\n"

    def test_saved_orientation_survives_a_restart_and_is_reapplied(self):
        state = {"transform": "270"}
        calls = []

        def run(command, **_):
            calls.append(command)
            if command == ["wlr-randr"]:
                return subprocess.CompletedProcess(command, 0, self.SCREEN.format(state["transform"]), "")
            state["transform"] = command[-1]
            return subprocess.CompletedProcess(command, 0, "", "")
        path = Path(tempfile.mkdtemp()) / "rotation.json"
        display = module.Display(path, run=run)
        display.apply()
        self.assertEqual(display.shown(), 270)                 # nothing saved: report what the screen shows
        display.save(90)
        self.assertEqual(state["transform"], "90")
        self.assertIn(["wlr-randr", "--output", "DSI-2", "--transform", "90"], calls)
        self.assertNotIn("HDMI-A-1", [c[2] for c in calls if len(c) > 2])   # only the built-in panel turns
        state["transform"] = "270"                             # login startup list rotates it back
        again = module.Display(path, run=run)                  # a new watchdog after reboot
        again.apply()
        self.assertEqual((state["transform"], again.shown()), ("90", 90))
        display.save(0)
        self.assertEqual(state["transform"], "normal")
        with self.assertRaises(ValueError):
            display.save(45)
