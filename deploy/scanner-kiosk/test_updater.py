"""Pi self-update against a fake Mac and watchdog on localhost; nothing outside a temp folder changes."""
import hashlib
import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tarfile
import tempfile
import threading
import unittest

import updater


def release_files(version):
    return {"ui/station-package.json": json.dumps({"release": version}).encode(), "ui/index.html": b"<html>",
            "bin/station-agent.py": b"print('agent')\n", "bin/updater.py": b"print('updater')\n",
            "bin/browser.sh": b"#!/bin/sh\n", "bin/watchdog.py": b"print('watchdog')\n",
            "bin/input-bridge.py": b"print('input')\n"}


def write_release(releases, version):
    for name, data in release_files(version).items():
        (releases / version / name).parent.mkdir(parents=True, exist_ok=True)
        (releases / version / name).write_bytes(data)


def make_package(version, extra=None):
    buffer = io.BytesIO()
    files = {**release_files(version), **(extra or {})}
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o755 if name.startswith("bin/") else 0o644
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class Fake:
    def __init__(self):
        self.version, self.package, self.sha, self.package_version = "v2", make_package("v2"), None, None
        self.idle, self.healthy_age = 0, None
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/api/version":
                    body = json.dumps({"version": fake.version}).encode()
                elif self.path == "/api/station/package/info":
                    body = json.dumps({"version": fake.package_version or fake.version, "size": len(fake.package),
                                       "sha256": fake.sha or hashlib.sha256(fake.package).hexdigest()}).encode()
                elif self.path == "/api/station/package":
                    body = fake.package
                elif self.path == "/status":
                    body = json.dumps({"idle_seconds": fake.idle, "healthy_age": fake.healthy_age}).encode()
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        self.fake = Fake()
        self.addCleanup(self.fake.server.shutdown)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.releases = Path(folder.name)
        write_release(self.releases, "v1")
        (self.releases / "current").symlink_to("v1")
        self.now, self.restarts, self.scheduled, self.boot_id = 1000.0, 0, [], "boot-1"
        self.updater = updater.Updater(self.fake.url, releases=self.releases, watchdog=self.fake.url,
                                       restart=self.restart, schedule=self.scheduled.append, clock=lambda: self.now,
                                       boot=lambda: (self.boot_id, 0.0))

    def restart(self):
        self.restarts += 1

    def test_waits_for_idle_then_switches_and_confirms(self):
        self.updater.tick()
        self.assertTrue((self.releases / "v2/bin/station-agent.py").is_file())
        self.assertEqual(self.updater.running(), "v1")
        self.assertEqual(self.updater.state()["state"], "waiting")
        self.fake.idle = 300
        self.updater.tick()
        self.assertEqual(self.updater.running(), "v2")
        self.assertEqual(self.restarts, 1)
        self.assertEqual(self.scheduled, [self.releases / "v1/bin/station-agent.py"])
        self.fake.healthy_age = 2
        self.updater.tick()
        self.assertEqual(self.updater.state()["state"], "updated")
        self.assertTrue((self.releases / "v1").is_dir())          # kept for a manual rollback
        self.assertEqual((self.releases / ".guard/updater.py").read_bytes(), b"print('updater')\n")
        self.fake.healthy_age = None
        self.boot_id = "boot-2"                                    # a later reboot changes nothing
        self.assertFalse(self.updater.recover())
        self.assertEqual(self.updater.running(), "v2")

    def test_release_with_an_empty_file_is_refused(self):
        self.fake.package = make_package("v2", {"bin/updater.py": b""})
        self.fake.idle = 300
        self.updater.tick()
        self.assertFalse((self.releases / "v2").exists())
        self.assertFalse(any(path.name.startswith(".partial") for path in self.releases.iterdir()))
        self.assertEqual(self.updater.state()["state"], "failed")
        self.assertIn("bin/updater.py is empty", self.updater.state()["error"])
        self.assertEqual(self.updater.running(), "v1")

    def test_damaged_download_on_disk_is_fetched_again_before_switching(self):
        write_release(self.releases, "v2")
        (self.releases / "v2/bin/station-agent.py").write_bytes(b"\0" * 64)   # zero-filled by a power cut
        self.fake.idle = 300
        self.updater.tick()
        self.assertEqual(self.updater.running(), "v2")
        self.assertEqual((self.releases / "v2/bin/station-agent.py").read_bytes(), b"print('agent')\n")

    def test_never_points_current_at_a_damaged_release(self):
        write_release(self.releases, "v2")
        (self.releases / "v2/bin/browser.sh").write_bytes(b"")
        self.updater.switch("v2")
        self.assertEqual(self.updater.running(), "v1")
        self.assertEqual(self.restarts, 0)
        self.assertFalse((self.releases / "v2").exists())
        self.assertEqual(self.updater.state()["state"], "failed")

    def test_power_cut_during_update_rolls_back_at_boot(self):
        """Pi C: switched to v2 and wrote pending, then lost power before the files reached the SD card."""
        self.fake.idle = 300
        self.updater.tick()
        self.assertEqual(self.updater.running(), "v2")
        self.assertEqual(self.updater.state()["state"], "pending")
        for path in (self.releases / "v2").rglob("*"):
            if path.is_file():
                path.write_bytes(b"")
        self.boot_id = "boot-2"
        self.assertTrue(self.updater.recover())                    # what the .guard copy does before each unit starts
        self.assertEqual(self.updater.running(), "v1")
        self.assertFalse((self.releases / "v2").exists())          # downloaded again at the next try
        self.assertEqual(self.updater.state()["state"], "rolled back")

    def test_guard_command_recovers_a_pending_update_written_by_an_older_updater(self):
        write_release(self.releases, "v2")
        (self.releases / "current").unlink()
        (self.releases / "current").symlink_to("v2")
        (self.releases / "update.json").write_text(json.dumps({"state": "pending", "version": "v2", "previous": "v1",
                                                                "at": 0}))
        (self.releases / "v2/bin/station-agent.py").write_bytes(b"")
        self.assertEqual(updater.main(["--recover", "--releases", str(self.releases)]), 0)
        self.assertEqual(self.updater.running(), "v1")
        self.assertEqual(self.updater.state()["state"], "rolled back")

    def test_unconfirmed_update_across_a_reboot_rolls_back(self):
        self.fake.idle = 300
        self.updater.tick()
        self.assertEqual(self.updater.running(), "v2")
        self.boot_id = "boot-2"                                    # the verify timer died with the reboot
        self.updater.tick()
        self.assertEqual(self.updater.running(), "v1")
        self.assertTrue((self.releases / "v2").is_dir())           # intact, so kept; retried after a while
        self.assertEqual(self.updater.state()["state"], "rolled back")
        self.assertEqual(self.restarts, 2)

    def test_damaged_current_without_an_update_falls_back_to_the_newest_good_release(self):
        write_release(self.releases, "v0")
        (self.releases / "v1/bin/watchdog.py").write_bytes(b"")
        self.assertTrue(self.updater.recover())
        self.assertEqual(self.updater.running(), "v0")

    def test_switches_back_when_the_page_does_not_come_up(self):
        self.fake.idle = 300
        self.updater.tick()
        self.assertEqual(self.updater.running(), "v2")
        self.now += updater.VERIFY_SECONDS + 1
        self.updater.tick()
        self.assertEqual(self.updater.running(), "v1")
        self.assertEqual(self.updater.state()["state"], "rolled back")
        self.assertEqual(self.restarts, 2)
        self.now += 60
        self.updater.last_check = 0
        self.updater.tick()                                        # does not retry the same version right away
        self.assertEqual(self.updater.running(), "v1")

    def test_bad_checksum_is_refused(self):
        self.fake.sha = "0" * 64
        self.fake.idle = 300
        self.updater.tick()
        self.assertFalse((self.releases / "v2").exists())
        self.assertEqual(self.updater.state()["state"], "failed")
        self.assertEqual(self.updater.running(), "v1")

    def test_package_cannot_write_outside_its_folder(self):
        self.fake.package = make_package("v2", {"../escape.txt": b"x"})
        self.updater.tick()
        self.assertFalse((self.releases.parent / "escape.txt").exists())
        self.assertEqual(self.updater.state()["state"], "failed")

    def test_checks_the_mac_only_every_few_minutes(self):
        self.fake.version = "v1"
        self.updater.tick()
        self.assertEqual(self.updater.report()["state"], "current")   # a new-layout Pi, never updated yet
        self.fake.version = "v2"
        self.now += 30
        self.updater.tick()
        self.assertFalse((self.releases / "v2").exists())
        self.now += updater.CHECK_EVERY
        self.updater.tick()
        self.assertTrue((self.releases / "v2").exists())

    def test_mac_mid_update_is_not_a_failure(self):
        self.fake.package_version = "v1.9"   # the Mac reports v2 but still serves the old package
        self.updater.tick()
        self.assertIsNone(self.updater.state().get("state"))

    def test_old_layout_is_left_alone(self):
        (self.releases / "current").unlink()
        self.updater.tick()
        self.assertFalse((self.releases / "v2").exists())


if __name__ == "__main__":
    unittest.main()
