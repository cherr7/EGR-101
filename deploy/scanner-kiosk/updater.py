"""Pi self-update, run by station-agent.py.

When the Mac runs a different release, download that release's station package from the Mac, check its
SHA-256, and unpack it next to the running copy. Switch only after the station has been idle for
2 minutes, then restart the kiosk. If the page doesn't come back within 90 s, switch back.

  /opt/fabric-scanner/releases/<version>/{ui,bin}
  /opt/fabric-scanner/releases/current -> <version>    (ui and bin link through it)
  /opt/fabric-scanner/releases/.guard/updater.py       (a known-good copy of this file, see recover())

A power cut while an update is being written must not strand the station. So every file of a release,
the `current` link and update.json are flushed to the SD card before the next step relies on them; a
release is checked (required files present, not empty, Python that compiles) before `current` may point
at it; and before each kiosk service starts, the .guard copy runs `updater.py --recover`, which moves
`current` back to a working release if it is broken or if an update was still unconfirmed at the
reboot. The guard copy lives outside the release folders, so it still runs when a release's own files
came back empty.
"""
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request

RELEASES = Path("/opt/fabric-scanner/releases")
IDLE_SECONDS = 120
VERIFY_SECONDS = 90
CHECK_EVERY = 300
RETRY_FAILED_AFTER = 6 * 3600
MAX_BYTES = 64 * 1024 * 1024
VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# A release without any of these, or with one of them empty, cannot run the kiosk or update itself.
REQUIRED = ("bin/station-agent.py", "bin/updater.py", "bin/browser.sh", "bin/watchdog.py", "bin/input-bridge.py",
            "ui/station-package.json")


class Busy(Exception):
    """The Mac's package is for another version than it reports: it is mid-update."""


def get_json(url, timeout=5):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read(65536))


def restart_kiosk():
    subprocess.run(["systemctl", "--user", "--no-block", "restart", "fabric-scanner.target"], check=False, timeout=20)


def schedule_verify(agent):
    """A timer that runs the old release's agent to switch back if the new one never confirms."""
    subprocess.run(["systemd-run", "--user", "--collect", f"--on-active={VERIFY_SECONDS + 60}",
                    f"--unit=fabric-update-verify-{int(time.time())}", "/usr/bin/python3", str(agent), "--verify-update"],
                   check=False, timeout=20, capture_output=True)


def this_boot():
    """(boot id, wall-clock time of this boot); either may be None off Linux."""
    try:
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except OSError:
        boot_id = None
    try:
        booted_at = time.time() - float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        booted_at = None
    return boot_id, booted_at


def fsync_path(path):
    """Flush one file or directory to disk."""
    flags = os.O_RDONLY | (getattr(os, "O_DIRECTORY", 0) if Path(path).is_dir() else 0)
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def fsync_tree(root):
    """Flush every file and folder under root, deepest first, so a power cut cannot leave them empty."""
    for folder, _, files in os.walk(root, topdown=False):
        for name in files:
            fsync_path(os.path.join(folder, name))
        fsync_path(folder)


def release_problem(folder, name=None):
    """Why this release folder cannot run, or None if it can."""
    folder = Path(folder)
    name = folder.name if name is None else name
    if not VERSION.fullmatch(name) or folder.is_symlink() or not folder.is_dir():
        return "not a release folder"
    for relative in REQUIRED:
        try:
            if (folder / relative).stat().st_size == 0:
                return relative + " is empty"
        except OSError:
            return relative + " is missing"
    try:
        release = json.loads((folder / "ui/station-package.json").read_text()).get("release")
    except (OSError, ValueError, AttributeError):
        return "ui/station-package.json is unreadable"
    if release != name:
        return f"ui/station-package.json is for {release!r}"
    for script in sorted((folder / "bin").glob("*.py")):
        try:
            compile(script.read_bytes(), str(script), "exec")
        except (OSError, SyntaxError, ValueError) as error:   # ValueError: zero-filled bytes
            return f"bin/{script.name} is damaged ({type(error).__name__})"
    return None


class Updater:
    def __init__(self, api_base, releases=RELEASES, watchdog="http://127.0.0.1:8765", restart=restart_kiosk,
                 schedule=schedule_verify, clock=time.time, boot=this_boot):
        self.api = api_base.rstrip("/")
        self.releases, self.watchdog = Path(releases), watchdog.rstrip("/")
        self.restart, self.schedule, self.clock, self.boot = restart, schedule, clock, boot
        self.last_check = 0.0

    # ---- state ----
    @property
    def state_file(self):
        return self.releases / "update.json"

    def state(self):
        try:
            value = json.loads(self.state_file.read_text())
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def record(self, **facts):
        facts["at"] = self.clock()
        temporary = self.state_file.with_suffix(".tmp")
        with temporary.open("w") as stream:
            stream.write(json.dumps(facts))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.state_file)
        fsync_path(self.releases)

    def report(self):
        """What the Mac shows on System health."""
        value = self.state()
        if not value:   # never updated yet; None means an old install that can't update itself
            return {"state": "current", "version": self.running(), "error": None} if self.managed() else None
        return {key: value.get(key) for key in ("state", "version", "error")}

    def managed(self):
        return (self.releases / "current").is_symlink()

    def running(self):
        try:
            return json.loads((self.releases / "current/ui/station-package.json").read_text()).get("release")
        except (OSError, ValueError, AttributeError):
            return None

    def problem(self, version):
        return release_problem(self.releases / str(version), str(version))

    def point(self, version):
        problem = self.problem(version)
        if problem:   # never point the kiosk at a release that cannot run
            raise ValueError(f"Release {version} is unusable: {problem}")
        temporary = self.releases / ".current.new"
        temporary.unlink(missing_ok=True)
        temporary.symlink_to(version)
        os.replace(temporary, self.releases / "current")
        fsync_path(self.releases)

    def discard(self, version):
        """Remove a damaged release so the next check downloads it again."""
        folder = self.releases / str(version)
        if folder.is_dir() and not folder.is_symlink() and VERSION.fullmatch(str(version)):
            logging.warning("Removing damaged release %s: %s", version, self.problem(version))
            shutil.rmtree(folder, ignore_errors=True)

    def newest_good(self, exclude=()):
        candidates = [folder for folder in self.releases.iterdir()
                      if folder.name not in exclude and not folder.name.startswith(".") and folder.name != "current"
                      and release_problem(folder) is None]
        return max(candidates, key=lambda folder: folder.stat().st_mtime).name if candidates else None

    # ---- recovery (also run by the .guard copy before each kiosk service starts) ----
    def recover(self):
        """Put `current` back on a working release after a reboot or a damaged write. True if it moved."""
        if not self.managed():
            return False
        self.releases.mkdir(parents=True, exist_ok=True)
        with (self.releases / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = self.state()
            if state.get("state") == "pending" and self.before_this_boot(state):
                logging.warning("Update to %s was not confirmed before the station restarted", state.get("version"))
                return self.rollback(state, "the station restarted before the update was confirmed")
            current = os.readlink(self.releases / "current")
            problem = self.problem(current)
            if problem is None:
                return False
            target = state.get("previous") if state.get("previous") != current else None
            if not target or self.problem(target):
                target = self.newest_good(exclude={current})
            if not target:
                logging.error("Release %s is damaged (%s) and no working release is left", current, problem)
                return False
            logging.warning("Release %s is damaged (%s); switching to %s", current, problem, target)
            self.point(target)
            self.discard(current)
            self.record(state="rolled back", version=current, error=f"release was damaged: {problem}")
            return True

    def before_this_boot(self, state):
        boot_id, booted_at = self.boot()
        if state.get("boot") and boot_id:
            return state["boot"] != boot_id
        # written by an updater that did not record the boot: compare times
        return booted_at is not None and isinstance(state.get("at"), (int, float)) and state["at"] < booted_at

    def refresh_guard(self, version):
        """Keep the .guard copy that recovers the station at the updater of the last confirmed release."""
        source = self.releases / str(version) / "bin/updater.py"
        guard = self.releases / ".guard"
        try:
            data = source.read_bytes()
            compile(data, str(source), "exec")
            guard.mkdir(exist_ok=True)
            temporary = guard / "updater.py.new"
            with temporary.open("wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.chmod(0o755)
            os.replace(temporary, guard / "updater.py")
            fsync_path(guard)
        except (OSError, SyntaxError, ValueError) as error:
            logging.warning("Could not refresh the recovery copy: %s", error)

    # ---- loop ----
    def tick(self):
        if not self.managed():
            return
        if self.recover():
            self.restart()
            return
        state = self.state()
        if state.get("state") == "pending":
            return self.verify(state)
        ready = state.get("ready")
        if self.clock() - self.last_check < CHECK_EVERY and not (ready and (self.releases / str(ready)).is_dir()):
            return
        self.last_check = self.clock()
        try:
            wanted = get_json(self.api + "/api/version").get("version")
        except (OSError, ValueError, AttributeError):
            return
        if not isinstance(wanted, str) or not VERSION.fullmatch(wanted) or wanted == self.running() or wanted == "unknown":
            return
        if (state.get("version") == wanted and state.get("state") in {"rolled back", "failed"}
                and self.clock() - state.get("at", 0) < RETRY_FAILED_AFTER):
            return
        try:
            if self.problem(wanted):
                self.discard(wanted)
                self.fetch(wanted)
        except Busy:
            return   # the Mac is mid-update; try again at the next check
        except (OSError, ValueError, tarfile.TarError) as error:
            logging.warning("Update to %s failed: %s", wanted, error)
            self.record(state="failed", version=wanted, error=str(error)[:300])
            return
        if self.idle_seconds() < IDLE_SECONDS:
            if state.get("ready") != wanted:
                self.record(state="waiting", version=wanted, ready=wanted)
            return
        self.switch(wanted)

    def idle_seconds(self):
        try:
            value = get_json(self.watchdog + "/status", timeout=2).get("idle_seconds")
            return value if isinstance(value, int) else 0
        except (OSError, ValueError, AttributeError):
            return 0

    def healthy_age(self):
        try:
            value = get_json(self.watchdog + "/status", timeout=2).get("healthy_age")
            return value if isinstance(value, (int, float)) else None
        except (OSError, ValueError, AttributeError):
            return None

    # ---- download ----
    def fetch(self, version):
        info = get_json(self.api + "/api/station/package/info")
        if info.get("version") != version:
            raise Busy()
        if not isinstance(info.get("size"), int) or info["size"] > MAX_BYTES:
            raise ValueError("Package is too large.")
        download = self.releases / ".download.tar.gz"
        digest = hashlib.sha256()
        with urllib.request.urlopen(self.api + "/api/station/package", timeout=60) as response, download.open("wb") as stream:
            total = 0
            for chunk in iter(lambda: response.read(1 << 16), b""):
                total += len(chunk)
                if total > MAX_BYTES:
                    raise ValueError("Package is too large.")
                digest.update(chunk)
                stream.write(chunk)
        partial = self.releases / (".partial-" + version)
        try:
            if digest.hexdigest() != info.get("sha256"):
                raise ValueError("Package checksum does not match.")
            shutil.rmtree(partial, ignore_errors=True)
            unpack(download, partial)
            problem = release_problem(partial, version)
            if problem:
                raise ValueError("Package is unusable: " + problem)
            fsync_tree(partial)   # on the SD card before the release appears under its own name
            os.replace(partial, self.releases / version)
            fsync_path(self.releases)
        finally:
            shutil.rmtree(partial, ignore_errors=True)
            download.unlink(missing_ok=True)

    # ---- switch ----
    def switch(self, version):
        previous = os.readlink(self.releases / "current")
        problem = self.problem(version)
        if problem:
            self.discard(version)
            self.record(state="failed", version=version, error=("release was damaged: " + problem)[:300])
            return
        logging.info("Switching from %s to %s", previous, version)
        self.record(state="pending", version=version, previous=previous, boot=self.boot()[0])
        self.schedule(self.releases / previous / "bin/station-agent.py")
        self.point(version)
        self.restart()

    def verify(self, state, final=False):
        """Confirm the new release once its page reports healthy; otherwise switch back."""
        age = self.healthy_age()
        if age is not None and age < 10 and self.running() == state.get("version"):
            self.record(state="updated", version=state.get("version"))
            self.refresh_guard(state.get("version"))
            self.prune(keep={state.get("version"), state.get("previous")})
            return
        if final or self.clock() - state.get("at", 0) > VERIFY_SECONDS:
            if self.rollback(state, "the page did not come back"):
                self.restart()

    def rollback(self, state, reason):
        """Point `current` back at the release before the update. True if `current` changed."""
        version, previous = state.get("version"), state.get("previous")
        current = os.readlink(self.releases / "current")
        if not previous or self.problem(previous):
            previous = self.newest_good(exclude={version})
        if not previous:
            self.record(state="failed", version=version, error="no working release to return to")
            return False
        logging.warning("Update to %s did not come up (%s); switching back to %s", version, reason, previous)
        self.point(previous)
        if version and self.problem(version):
            self.discard(version)   # downloaded again at the next try
        self.record(state="rolled back", version=version, error=reason)
        return current != previous

    def prune(self, keep):
        for folder in self.releases.iterdir():
            if folder.is_dir() and not folder.is_symlink() and not folder.name.startswith(".") and folder.name not in keep:
                shutil.rmtree(folder, ignore_errors=True)


def unpack(archive, destination):
    """Only plain files and folders under ui/ and bin/; nothing absolute, no '..', no links."""
    destination.mkdir(parents=True)
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar.getmembers():
            parts = Path(member.name).parts
            if (member.name.startswith("/") or ".." in parts or not parts or parts[0] not in {"ui", "bin"}
                    or not (member.isfile() or member.isdir())):
                raise ValueError("Unexpected file in package: " + member.name)
            target = destination.joinpath(*parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(member) as source, target.open("wb") as stream:
                shutil.copyfileobj(source, stream)
            target.chmod(0o755 if member.mode & 0o100 else 0o644)


def main(argv):
    """`updater.py --recover`: run from the .guard copy before each kiosk service starts. Never fails the
    service: a station on a bad release is better than one that does not start at all."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if "--recover" not in argv:
        print("Usage: updater.py --recover", file=sys.stderr)
        return 2
    releases = Path(argv[argv.index("--releases") + 1]) if "--releases" in argv else RELEASES
    try:
        Updater("http://127.0.0.1:8080", releases=releases, restart=lambda: None).recover()
    except Exception as error:   # noqa: BLE001
        logging.error("Release check failed: %s", error)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
