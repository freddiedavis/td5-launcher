#!/usr/bin/env python3
# td5-launcher, a touch-screen diagnostic tool for the Land Rover Td5 on a Raspberry Pi.
# Copyright (C) 2026 freddiedavis and contributors. SPDX-License-Identifier: GPL-3.0-or-later
# Free software under the GNU General Public License, version 3 or later, with NO WARRANTY: see
# LICENSE. The embedded Fira Sans font is under the SIL Open Font License 1.1 (LICENSES/).
"""Td5 tool launcher.

A touch page that asks which diagnostic tool to load, discovery2-diag or openhood,
and keeps at most one of them on the KKL cable at a time. The top bar also shows
the cable, power, network and clock, and has screen brightness and power off.
The home screen has network details (hotspot, SSH) and an "Update tools" button.

Runs as the desktop user (started from ~/.config/labwc/autostart), serves
http://127.0.0.1:8000/ only, and uses nothing outside the Python standard library.
Each tool's output goes to ~/td5-logs/<tool>.log, with recorded drives and the fault history.
"""

import getpass
import collections
import glob
import html
import http.client
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("TD5_PORT") or 8000)   # TD5_PORT: only for an update's trial run
HOME = Path.home()
USER = getpass.getuser()
APP_DIR = HOME / "td5-launcher"
LOG_DIR = HOME / "td5-logs"             # tool logs, recorded drives, fault history
OLD_LOG_DIR = APP_DIR / "logs"            # where older launchers kept tool logs
TOOL_LOG_LIMIT = 5 * 1024 * 1024         # a bigger tool log becomes <tool>.log.old when it next starts
HOTSPOT_FILE = APP_DIR / "hotspot.txt"   # written by td5-setup.sh
HOTSPOT_CON = "td5-hotspot"               # NetworkManager connection name
D2_DIR = HOME / "discovery2-diag"
D2_UPSTREAM = "https://github.com/Leijoma/discovery2-diag.git"
OPENHOOD_PROFILE = "land-rover-td5"
BACKLIGHT_GLOB = os.environ.get("TD5_BACKLIGHT_GLOB", "/sys/class/backlight/*")
BRIGHTNESS_LEVELS = (100, 60, 30, 10)

TOOLS = {
    "d2": {"name": "discovery2-diag", "port": 8080, "url": "http://127.0.0.1:8080/"},
    "openhood": {"name": "openhood", "port": 4848, "url": "http://127.0.0.1:4848/watch/"},
}


class LaunchError(Exception):
    """Something can't be done; the message is shown on the screen as it is."""

    def __init__(self, message, log=""):
        super().__init__(message)
        self.log = log


def run(cmd, timeout=5, cwd=None):
    """(exit code, combined output) without raising."""
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def find_cable():
    """Path of the KKL cable's serial port, or None. TD5_CABLE overrides detection."""
    forced = os.environ.get("TD5_CABLE")
    if forced:
        return forced
    ids = sorted(glob.glob("/dev/serial/by-id/*"))
    ftdi = [p for p in ids if "FTDI" in p or "FT232" in p]
    if ftdi or ids:
        return os.path.realpath((ftdi or ids)[0])
    usb = sorted(glob.glob("/dev/ttyUSB*"))
    return usb[0] if usb else None


def openhood_exe():
    for cand in (HOME / ".local" / "bin" / "openhood", shutil.which("openhood"),
                 "/usr/local/bin/openhood"):
        if cand and os.access(cand, os.X_OK):
            return str(cand)
    return None


def command_for(tool):
    """(argv, working directory, extra environment) for a tool, or LaunchError."""
    if tool == "d2":
        if not (D2_DIR / "tools" / "dashboard.py").exists():
            raise LaunchError(f"discovery2-diag isn't installed at {D2_DIR}.")
        # Through DASHBOARD_GUARD, so the Dashboard can only read (see there).
        argv = [sys.executable, "-c", DASHBOARD_GUARD,
                "--serial", "auto", "--host", "127.0.0.1", "--raw-log"]
        return argv, D2_DIR, {"PYTHONPATH": "src"}

    exe = openhood_exe()
    if not exe:
        raise LaunchError("openhood isn't installed. Run td5-setup.sh on the Pi.")
    cable = find_cable()
    if not cable:
        raise LaunchError("No USB cable found. Plug the KKL cable into the Pi, then try again.")
    # --car only names openhood's own test history, where a run is compared with earlier runs of
    # the same name. The model, never a VIN or a reg (openhood refuses a VIN anyway).
    car = OPENHOOD_CAR.get(HISTORY.vehicle()["model"], "Land Rover Td5")
    argv = [exe, "watch", "--profile", OPENHOOD_PROFILE, "--port", cable,
            "--adapter", "kkl", "--no-open", "--car", car]
    return argv, HOME, {}


def port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


def tail(path, lines=15):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 8192))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return ""
    start = text.rfind("\n=== ")  # only this run's output, not earlier runs
    if start != -1:
        text = text[start + 1:]
    return "\n".join(text.splitlines()[-lines:])


# --- Health: power, temperature, network, clock, brightness -------------------------

def power_state():
    """{"now", "earlier"} under-voltage flags, or None if this Pi can't tell."""
    code, out = run(["vcgencmd", "get_throttled"], timeout=2)
    if code == 0 and "=" in out:
        try:
            v = int(out.split("=", 1)[1], 16)
            return {"now": bool(v & 0x1), "earlier": bool(v & 0x10000)}
        except ValueError:
            pass
    for p in glob.glob("/sys/class/hwmon/hwmon*/in0_lcrit_alarm"):
        try:
            return {"now": Path(p).read_text().strip() == "1", "earlier": None}
        except OSError:
            pass
    return None


def temperature():
    try:
        return round(int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000)
    except (OSError, ValueError):
        return None


def hotspot_details():
    try:
        pairs = dict(l.split("=", 1) for l in HOTSPOT_FILE.read_text().splitlines() if "=" in l)
    except OSError:
        return None
    return {"ssid": pairs.get("SSID", ""), "password": pairs.get("PASSWORD", "")}


def network_state():
    code, out = run(["nmcli", "-t", "-f", "NAME,TYPE", "connection", "show", "--active"], timeout=3)
    hotspot, names = False, []
    if code == 0:
        for line in out.splitlines():
            name, _, kind = line.rpartition(":")
            name = name.replace("\\:", ":")
            if name == HOTSPOT_CON:
                hotspot = True
            elif kind in ("802-11-wireless", "802-3-ethernet"):
                names.append(("Wi-Fi " if kind == "802-11-wireless" else "Wired ") + name)
    _, ips = run(["hostname", "-I"], timeout=2)
    return {"hotspot": hotspot, "connections": names,
            "ips": [ip for ip in ips.split() if ":" not in ip],
            "nmcli": code == 0, "hotspot_setup": hotspot_details() is not None}


def clock_synced():
    code, out = run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"], timeout=2)
    return out == "yes" if code == 0 else None


def backlight():
    for d in sorted(glob.glob(BACKLIGHT_GLOB)):
        try:
            mx = int(Path(d, "max_brightness").read_text())
            cur = int(Path(d, "brightness").read_text())
        except (OSError, ValueError):
            continue
        if mx > 0:
            return Path(d), cur, mx
    return None


def brightness_pct():
    b = backlight()
    return round(b[1] * 100 / b[2]) if b else None


def cycle_brightness():
    b = backlight()
    if not b:
        raise LaunchError("This screen has no adjustable backlight.")
    d, cur, mx = b
    pct = cur * 100 / mx
    nxt = next((lvl for lvl in BRIGHTNESS_LEVELS if lvl < pct - 2), BRIGHTNESS_LEVELS[0])
    try:
        (d / "brightness").write_text(str(max(1, round(mx * nxt / 100))))
    except OSError:
        raise LaunchError("No permission to change the brightness yet. "
                          "Run td5-setup.sh, then reboot.")
    return nxt


# Changes each time the launcher starts, so a page left open (the kiosk's) reloads after an
# update restarts it, rather than running the old page against the new launcher.
RUN_ID = f"{time.time():.3f}"


def health():
    rec = GAUGES.rec  # read without the lock: only for the header lamp
    return {"cable": find_cable(), "power": power_state(), "temp": temperature(),
            "net": network_state(), "clock_synced": clock_synced(),
            "brightness": brightness_pct(), "user": USER, "run": RUN_ID,
            "recording": int(time.monotonic() - rec["started"]) if rec else None,
            "vehicle": HISTORY.vehicle()}


# --- The running tool ---------------------------------------------------------------

# --- Quiet line ---------------------------------------------------------------------------
# A Td5 keeps its diagnostic session open until the K-line has been quiet for a few seconds, and
# every refused connect starts that wait again. discovery2-diag sends StopCommunication, waits 5 s,
# then connects, and that works every time on the reference Defender. openhood connects straight away and
# retries every 5 s, so right after another tool it was refused over and over (12 Dec logs: "The
# engine ECU still has the last session open"). So the launcher keeps the line quiet first.
QUIET_BEFORE_CONNECT = 8   # s of silence before openhood connects
QUIET_AFTER_REFUSAL = 15   # openhood's own advice after a refused start
_quiet_lock = threading.Lock()
_line_last_used = float("-inf")


def line_used():
    """Call when something has just stopped using the cable."""
    global _line_last_used
    with _quiet_lock:
        _line_last_used = time.monotonic()


def quiet_needed(seconds):
    """Seconds still to wait before the line has been quiet for `seconds`."""
    with _quiet_lock:
        return max(0.0, seconds - (time.monotonic() - _line_last_used))


def wait_for_quiet(seconds):
    time.sleep(quiet_needed(seconds))


class Manager:
    """Owns the one running tool. Every change happens under the lock."""

    def __init__(self):
        self.lock = threading.Lock()
        self.tool = None
        self.proc = None
        self.log_path = None
        self.starts_at = 0.0     # openhood waits for a quiet line before it connects
        self.start_note = None

    def _stop_locked(self):
        p = self.proc
        if p and p.poll() is None:
            # Ctrl+C first so each tool closes the serial port cleanly, then harder.
            for sig, wait in ((signal.SIGINT, 6), (signal.SIGTERM, 3), (signal.SIGKILL, 2)):
                try:
                    os.killpg(p.pid, sig)
                except ProcessLookupError:
                    break
                try:
                    p.wait(wait)
                    break
                except subprocess.TimeoutExpired:
                    continue
        if p:
            line_used()
        self.proc = None
        self.tool = None
        self.starts_at, self.start_note = 0.0, None

    def start(self, tool, quiet=QUIET_BEFORE_CONNECT, restart=False, note=None):
        with self.lock:
            if not restart and tool == self.tool and self.proc and self.proc.poll() is None:
                return  # already running: just show it
            argv, cwd, extra_env = command_for(tool)  # check before stopping the other one
            if cable_job():
                raise LaunchError(f"The cable is busy with {cable_job()}. Wait for it to finish.")
            self._stop_locked()
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            self.log_path = LOG_DIR / f"{tool}.log"
            try:   # keep one old log, so a tool's output can't fill the SD card over the months
                if self.log_path.stat().st_size > TOOL_LOG_LIMIT:
                    self.log_path.replace(self.log_path.with_name(self.log_path.name + ".old"))
            except OSError:
                pass
            with open(self.log_path, "a", buffering=1) as log:
                shown = " ".join("<read-only guard>" if "\n" in a else a for a in argv)
                log.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')}  {shown}\n")
                # discovery2-diag does its own quiet wait; openhood needs one from us. The wait runs
                # in the child (sh sleeps, then becomes openhood), so nothing here blocks.
                delay = int(quiet_needed(quiet) + 0.999) if tool == "openhood" else 0
                if delay:
                    log.write(f"Waiting {delay} s for a quiet line, so the engine ECU closes its last session.\n")
                    argv = ["/bin/sh", "-c", 'sleep "$0" && exec "$@"', str(delay), *argv]
                self.starts_at = time.monotonic() + delay
                self.start_note = note
                self.proc = subprocess.Popen(
                    argv, cwd=cwd, env={**os.environ, **extra_env},
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    start_new_session=True)
            self.tool = tool

    def stop(self):
        with self.lock:
            self._stop_locked()

    def waiting(self):
        """(seconds left, note) while openhood waits for a quiet line, else None."""
        with self.lock:
            left = self.starts_at - time.monotonic()
            if self.tool == "openhood" and self.proc and self.proc.poll() is None and left > 0:
                return int(left + 0.999), self.start_note
            return None

    def status(self):
        with self.lock:
            tool, proc, log_path = self.tool, self.proc, self.log_path
        if not tool:
            return {"tool": None, "state": "idle"}
        info = TOOLS[tool]
        st = {"tool": tool, "name": info["name"]}
        if proc.poll() is not None:
            st.update(state="exited", code=proc.returncode, log=tail(log_path))
        elif port_open(info["port"]):
            st.update(state="ready", url=info["url"])
        else:
            st.update(state="starting", log=tail(log_path))
        return st


MGR = Manager()


# --- Update tools ---------------------------------------------------------------------

class Updater:
    """Updates discovery2-diag (from the original repo) and openhood, in the background."""

    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.ok = None
        self.lines = []

    def state(self):
        with self.lock:
            return {"running": self.running, "ok": self.ok, "log": "\n".join(self.lines)}

    def start(self):
        with self.lock:
            if self.running:
                return
            self.running, self.ok, self.lines = True, None, []
        threading.Thread(target=self._run, daemon=True).start()

    def _say(self, line):
        with self.lock:
            self.lines.append(line)

    def _step(self, title, cmd, timeout=120, cwd=None):
        self._say(f"▸ {title}")
        code, out = run(cmd, timeout=timeout, cwd=cwd)
        for line in out.splitlines()[-6:]:
            self._say("    " + line)
        if code:
            self._say(f"    failed (exit {code})")
        return code == 0

    def _run(self):
        d2_ok = oh_ok = False
        try:
            MGR.stop()
            self._say("Stopped any running tool.")
            git = ["git", "-C", str(D2_DIR)]
            d2_ok = (self._step("discovery2-diag: use the original repo",
                                git + ["remote", "set-url", "origin", D2_UPSTREAM])
                     and self._step("discovery2-diag: download changes", git + ["fetch", "origin"])
                     and self._step("discovery2-diag: find the main branch",
                                    git + ["remote", "set-head", "origin", "--auto"])
                     and self._step("discovery2-diag: apply them",
                                    git + ["reset", "--hard", "origin/HEAD"]))
            if d2_ok:
                _, when = run(git + ["log", "-1", "--format=%cd", "--date=format:%d %b %Y"])
                self._say(f"    now at the {when} version")
            oh_ok = self._step("openhood: install the latest version",
                               ["npm", "install", "-g", "--prefix", str(HOME / ".local"),
                                "openhood@latest"], timeout=600)
        finally:
            with self.lock:
                self.running, self.ok = False, d2_ok and oh_ok


UPDATER = Updater()


# --- Update the launcher from GitHub ------------------------------------------------------------
# So a Pi can update without copying files over SSH. td5-setup.sh clones the repo into REPO_DIR
# (over HTTPS for the public repo, or with a read-only deploy key for a private fork), following a
# branch (main unless switched). An install fetches that branch and takes its launcher.py, then:
#   1. it must compile, and a trial copy started on a spare port must serve the page and
#      /api/status, or it isn't put in place;
#   2. the running launcher.py is backed up first (BACKUP_DIR, the last KEEP_BACKUPS, and
#      launcher.py.bak as before), then the new one replaces it in one rename;
#   3. the launcher restarts itself (same process, so the kiosk's autostart is undisturbed) and
#      the page reloads.
# It won't install while the cable is in use, nor go back to an older commit than the one
# installed (that's what Roll back is for). Roll back puts the newest backup back, the same way.
# Over SSH: python3 ~/td5-launcher/launcher.py --check | --update | --rollback
REPO_DIR = APP_DIR / "repo"
BACKUP_DIR = APP_DIR / "backups"
LAUNCHER_FILE = APP_DIR / "launcher.py"   # where the kiosk's autostart runs it from
KEEP_BACKUPS = 10
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=15"}


def git_blob(data):
    """Git's id for a file's contents, so a launcher.py can be found in the repo's history."""
    import hashlib
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def git(*args, timeout=20):
    """(exit code, output) of git in REPO_DIR, never prompting for anything."""
    try:
        r = subprocess.run(["git", "-C", str(REPO_DIR), *args], capture_output=True, timeout=timeout,
                           env={**os.environ, **GIT_ENV})
        return r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace").strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def trial_run(path, wait=25):
    """Start a launcher.py on a spare port and check it serves the page and /api/status.
    None if it does, else what went wrong. It touches no cable: the launcher only serves until asked."""
    port = free_port()
    proc = subprocess.Popen([sys.executable, str(path)], cwd=str(path.parent),
                            env={**os.environ, "TD5_PORT": str(port)},
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            start_new_session=True)
    try:
        end = time.monotonic() + wait
        while time.monotonic() < end:
            if proc.poll() is not None:
                err = proc.stderr.read().decode("utf-8", "replace").strip().splitlines()
                return "it stopped as it started: " + (err[-1] if err else f"exit {proc.returncode}")
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                conn.request("GET", "/")
                page = conn.getresponse()
                body = page.read()
                conn.request("GET", "/api/status")
                status = conn.getresponse()
                json.loads(status.read() or b"null")
                conn.close()
                if page.status == 200 and b"<html" in body[:400].lower() and status.status == 200:
                    return None
                return f"it answered {page.status} for the page and {status.status} for /api/status"
            except (OSError, ValueError, http.client.HTTPException):
                time.sleep(0.3)
        return f"it didn't answer within {wait} s"
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        proc.stderr.close()


class SelfUpdate:
    """Check GitHub for a newer launcher.py, install it, or roll back, in the background."""

    def __init__(self):
        self.lock = threading.Lock()
        self.busy = None          # "check", "install" or "rollback" while one runs
        self.lines = []
        self.result = None        # the last check: branch, commits, up_to_date, ...
        self.ok = None            # how the last run ended
        self.last = None          # and what it was
        self.restarting = False

    # ---- what's installed, from the repo's own history ----
    def _history(self):
        """{blob: (commit, date, subject)} for every launcher.py the repo has had, newest first."""
        code, out = git("log", "--all", "--no-abbrev", "--raw", "--date=format:%d %b %Y",
                        "--format=@%H|%cd|%s", "--", "launcher.py")
        seen, commit = {}, None
        if code:
            return seen
        for line in out.splitlines():
            if line.startswith("@"):
                commit = line[1:].split("|", 2)
            elif line.startswith(":") and commit and line.endswith("launcher.py"):
                blob = line.split()[3]
                seen.setdefault(blob, tuple(commit))
        return seen

    def installed(self):
        """The launcher.py the kiosk runs: its commit if it came from GitHub."""
        try:
            blob = git_blob(LAUNCHER_FILE.read_bytes())
        except OSError:
            return {"commit": None, "known": False, "missing": True}
        found = self._history().get(blob) if (REPO_DIR / ".git").exists() else None
        if not found:
            return {"commit": None, "known": False, "blob": blob}
        return {"commit": found[0], "short": found[0][:7], "date": found[1], "subject": found[2],
                "known": True, "blob": blob}

    def backups(self):
        """Newest first, by when each was made (two can share a second, so not by name)."""
        found = []
        try:
            for path in BACKUP_DIR.glob("launcher-*.py"):
                try:
                    found.append((path.stat().st_mtime_ns, path.name, path))
                except OSError:
                    pass
        except OSError:
            pass
        return [path for *_, path in sorted(found, reverse=True)]

    def state(self):
        with self.lock:
            st = {"busy": self.busy, "log": "\n".join(self.lines), "result": self.result,
                  "ok": self.ok, "last": self.last, "restarting": self.restarting}
        if not st["busy"]:
            st["set_up"] = (REPO_DIR / ".git").exists()
            code, branch = git("rev-parse", "--abbrev-ref", "HEAD") if st["set_up"] else (1, "")
            st["branch"] = branch if not code else None
            st["installed"] = self.installed()
            st["backups"] = len(self.backups())
            st["runs_installed"] = self._runs_installed()
        return st

    @staticmethod
    def _runs_installed():
        return Path(__file__).resolve() == LAUNCHER_FILE.resolve()

    def start(self, what):
        if what not in ("check", "install", "rollback"):
            raise LaunchError("Unknown update action.")
        if what != "check":
            cable_free_for_check()
            if cable_job():
                raise LaunchError(f"The cable is busy with {cable_job()}. Wait for it to finish, "
                                  "then update.")
        with self.lock:
            if self.busy or self.restarting:
                raise LaunchError("An update is already running.")
            self.busy, self.lines, self.ok = what, [], None
        threading.Thread(target=self._run, args=(what,), daemon=True).start()

    def _say(self, line):
        with self.lock:
            self.lines.append(line)

    def _run(self, what, restart=True):
        ok = False
        with self.lock:
            self.last = what
        try:
            ok = {"check": self._check, "install": self._install, "rollback": self._rollback}[what]()
            if ok and what != "check" and restart:
                if not self._runs_installed():
                    self._say(f"This launcher runs from {Path(__file__).resolve()}, not "
                              f"{LAUNCHER_FILE}, so restart it yourself to use the new one.")
                elif self._cable_quiet():
                    self._say("Restarting...")
                    with self.lock:
                        self.restarting = True
                else:
                    self._say("It's in place, but the cable is still in use, so it hasn't restarted. "
                              "Reboot once that's finished to use the new one.")
        except Exception as e:  # noqa: BLE001 - shown on the screen, never left half done
            self._say(f"Stopped: {type(e).__name__}: {e}")
        finally:
            with self.lock:
                self.ok, self.busy = ok, None
        if self.restarting:
            self._restart()
        return ok

    def _cable_quiet(self, limit=600):
        """Before restarting: let anything idle go and wait for any job on the cable to finish,
        because a restart cuts off whatever the launcher has running."""
        end, said = time.monotonic() + limit, False
        while True:
            try:
                cable_free_for_check()
                job = cable_job() and f"Waiting for {cable_job()} to finish before restarting."
            except LaunchError as e:
                job = f"{e} It restarts once that's done."
            if not job:
                return True
            if time.monotonic() > end:
                return False
            if not said:
                self._say(job)
                said = True
            time.sleep(1)

    # ---- check ----
    def _check(self):
        with self.lock:
            self.result = None
        if not (REPO_DIR / ".git").exists():
            self._say(f"Not set up: there's no clone in {REPO_DIR}. Run td5-setup.sh (INSTALL.md, "
                      "Updating the launcher).")
            return False
        code, branch = git("rev-parse", "--abbrev-ref", "HEAD")
        if code:
            self._say(f"Couldn't tell which branch the clone follows: {branch}")
            return False
        self._say(f"Fetching {branch} from GitHub...")
        code, out = git("fetch", "--prune", "origin", timeout=90)
        if code:
            self._say("Couldn't reach GitHub. On the hotspot the Pi has no internet: use home Wi-Fi.")
            self._say("    " + (out.splitlines() or [""])[-1])
            return False
        code, target = git("rev-parse", f"origin/{branch}")
        if code:
            self._say(f"GitHub has no branch {branch} (merged and deleted?). Switch the clone to "
                      "another: git -C ~/td5-launcher/repo switch main")
            return False
        code, new_blob = git("rev-parse", f"{target}:launcher.py")
        if code:
            self._say(f"{branch} has no launcher.py.")
            return False
        inst = self.installed()
        res = {"branch": branch, "target": target, "short": target[:7], "blob": new_blob,
               "up_to_date": inst.get("blob") == new_blob, "older": False, "commits": []}
        _, head = git("log", "-1", "--date=format:%d %b %Y", "--format=%cd|%s", target)
        res["date"], _, res["subject"] = head.partition("|")
        if not res["up_to_date"]:
            if inst["known"]:
                older = git("merge-base", "--is-ancestor", target, inst["commit"])[0] == 0
                res["older"] = older
                span = f"{inst['commit']}..{target}"
            else:
                span = target
            if not res["older"]:
                _, log = git("log", "-15", "--date=format:%d %b", "--format=%h|%cd|%s", span, "--",
                             "launcher.py")
                res["commits"] = [dict(zip(("short", "date", "subject"), l.split("|", 2)))
                                  for l in log.splitlines() if l.count("|") >= 2]
        with self.lock:
            self.result = res
        if res["up_to_date"]:
            self._say(f"Up to date: {res['short']} from {res['date']}, {res['subject']}.")
        elif res["older"]:
            self._say(f"GitHub's {branch} ({res['short']}) is older than the launcher installed "
                      f"({inst['short']}). Nothing to install: merge your changes into {branch}, or "
                      "switch the clone to the branch you want.")
        else:
            if not inst["known"]:
                self._say("The launcher installed isn't one GitHub has (copied across by hand?), so "
                          "this can't tell which is newer. The latest changes are listed.")
            self._say(f"{res['short']} from {res['date']} can be installed: {res['subject']}.")
            for c in res["commits"]:
                self._say(f"    {c['short']}  {c['date']}  {c['subject']}")
        return True

    # ---- install and roll back ----
    def _install(self):
        if not self._check():
            return False
        res = self.result
        if res["up_to_date"] or res["older"]:
            return False
        code, data = 1, b""
        try:
            r = subprocess.run(["git", "-C", str(REPO_DIR), "show", f"{res['target']}:launcher.py"],
                               capture_output=True, timeout=20, env={**os.environ, **GIT_ENV})
            code, data = r.returncode, r.stdout
        except (OSError, subprocess.TimeoutExpired):
            pass
        if code or not data:
            self._say("Couldn't read launcher.py from the clone.")
            return False
        git("reset", "--hard", "--quiet", res["target"])      # keep the clone on what's installed
        if not self._put_in_place(data, f"{res['short']} from {res['date']}"):
            return False
        with self.lock:
            self.result = {**res, "up_to_date": True, "commits": []}
        return True

    def _rollback(self):
        try:
            current = git_blob(LAUNCHER_FILE.read_bytes())
        except OSError:
            current = None
        for path in self.backups():
            data = path.read_bytes()
            if git_blob(data) != current:
                self._say(f"Going back to {path.name}.")
                with self.lock:
                    self.result = None            # GitHub's version is newer again, or may be
                return self._put_in_place(data, path.name)
        self._say("There's no backup that differs from the launcher installed.")
        return False

    def _put_in_place(self, data, label):
        new = LAUNCHER_FILE.with_name("launcher.py.new")
        new.write_bytes(data)
        try:
            self._say("Checking it compiles...")
            try:
                compile(data, str(new), "exec")
            except SyntaxError as e:
                self._say(f"It doesn't compile (line {e.lineno}: {e.msg}). Nothing was changed.")
                return False
            self._say("Starting a trial copy on a spare port...")
            problem = trial_run(new)
            if problem:
                self._say(f"The trial copy failed: {problem}. Nothing was changed.")
                return False
            self._say("    it served the page and its status.")
            self._backup()
            os.replace(new, LAUNCHER_FILE)
            self._say(f"Installed {label}.")
            return True
        finally:
            try:
                new.unlink()
            except OSError:
                pass

    def _backup(self):
        """Copy the launcher.py about to be replaced: a dated copy, and launcher.py.bak as before."""
        try:
            old = LAUNCHER_FILE.read_bytes()
        except OSError:
            return
        inst = self.installed()
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        name = f"launcher-{stamp}-{inst['short'] if inst['known'] else 'by-hand'}.py"
        (BACKUP_DIR / name).write_bytes(old)
        LAUNCHER_FILE.with_name("launcher.py.bak").write_bytes(old)
        for extra in self.backups()[KEEP_BACKUPS:]:
            try:
                extra.unlink()
            except OSError:
                pass
        self._say(f"Backed up the old one as backups/{name}.")

    def _restart(self):
        time.sleep(1.5)          # long enough for the page to see it's restarting
        MGR.stop()
        sys.stdout.flush()
        sys.stderr.flush()
        # Same process and arguments as the kiosk's autostart started; the listening socket isn't
        # inherited, so the new launcher binds the port again straight away.
        os.execv(sys.executable, [sys.executable, str(LAUNCHER_FILE)])


SELF_UPDATE = SelfUpdate()


def cli_update(what):
    """launcher.py --check / --update / --rollback, for SSH. Asks the running launcher to do it, so
    it restarts itself; if none is running, does it here."""
    if port_open(PORT):
        def call(method, path):
            conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
            conn.request(method, path, headers={"Host": f"127.0.0.1:{PORT}", "X-Launcher": "1"})
            r = conn.getresponse()
            raw = r.read()
            conn.close()
            try:
                return r.status, json.loads(raw or b"{}")
            except ValueError:
                return r.status, {}
        code, body = call("POST", f"/api/selfupdate/{what}")
        if code == 404:
            # The launcher running is from before updates (the first one copied across by hand).
            print("The launcher running is older and can't update itself, so this does it here.")
            return cli_here(what)
        if code != 200:
            print(body.get("error") or f"The launcher answered {code}.")
            return 1
        printed, restarting = 0, False
        while True:
            time.sleep(1)
            try:
                _, st = call("GET", "/api/selfupdate")
            except (OSError, ValueError, http.client.HTTPException):
                if restarting:
                    break                    # down for its restart
                continue
            if restarting and not st.get("restarting"):
                break                        # already back, as the new launcher
            lines = (st.get("log") or "").splitlines()
            for line in lines[printed:]:
                print(line)
            printed = len(lines)
            restarting = bool(st.get("restarting"))
            if not st.get("busy") and not restarting:
                return 0 if st.get("ok") or (st.get("result") or {}).get("up_to_date") else 1
        for _ in range(30):
            time.sleep(1)
            if port_open(PORT):
                inst = SELF_UPDATE.installed()
                print(f"Running {inst.get('short', 'a launcher copied by hand')}"
                      f"{' from ' + inst['date'] + ', ' + inst['subject'] if inst.get('known') else ''}.")
                return 0
        print("It hasn't come back. Check with: python3 ~/td5-launcher/launcher.py")
        return 1
    return cli_here(what)


def cli_here(what):
    """Check, install or roll back in this process, for when no launcher that can do it is running."""
    ok = SELF_UPDATE._run(what, restart=False)
    print("\n".join(SELF_UPDATE.lines))
    if ok and what != "check":
        print("Now reboot (sudo reboot) to start the new launcher.")
    return 0 if ok or (SELF_UPDATE.result or {}).get("up_to_date") else 1


# --- Brake switch test ------------------------------------------------------------------
# The Td5 engine ECU reports its brake switch inputs in local identifier 0x1E:
# answer 61 1E DB1 DB2. DB2 bit 7 is the brake switch the engine ECU always has (ECU pin B16,
# low while pressed): openhood found it on a 1999 Defender (GitHub issue #23, 03 A2 at rest,
# 03 22 pressed) and discovery2-diag on a Discovery 2 (00 82 / 01 02).
# DB1 bit 0 is the second brake contact (ECU pin B10, Ekaitza's Nanocom sniff). It is used for
# cruise control: on that Discovery 2 (automatic, cruise) it went 0 -> 1 with the pedal, but on
# the 1999 Defender it stayed at 1 the whole time, so a Defender without cruise doesn't wire it.
# The test therefore only judges the second contact when it actually moves or rests at 0.

# --- One job on the cable at a time ----------------------------------------------------
# Two programs talking on the K-line at once garble each other's frames. The checks and jobs
# claim the cable; the tools (openhood, the Dashboard) can't start while one holds it.
_cable_job_lock = threading.Lock()
_cable_job = None


def claim_cable(name):
    global _cable_job
    with _cable_job_lock:
        if _cable_job:
            raise LaunchError(f"The cable is busy with {_cable_job}. Wait for it to finish.")
        _cable_job = name


def free_cable():
    global _cable_job
    with _cable_job_lock:
        _cable_job = None


def cable_job():
    with _cable_job_lock:
        return _cable_job


def cable_free_for_check():
    """The checks take the cable from openhood. Don't do that while a drive is being recorded:
    the recording would end without the person meaning it to."""
    if GAUGES.rec:
        raise LaunchError("A drive is being recorded. Stop the recording on the Gauges screen first: "
                          "this needs the cable to itself.")
    ABS_TOOLS.yield_cable()   # ends a live ABS view; refuses during a clear or pump run
    for bench in BENCHES.values():
        bench.yield_cable()   # an idle bench lets go; one running a test refuses


# --- The port guard -------------------------------------------------------------------------
# Every helper below starts with this. It wraps pyserial's own write, the last step before the
# cable, so whatever route a frame takes through discovery2-diag (now, or after an update), the
# exact bytes are checked on their way to the port. A write must be whole KWP2000 frames with good
# checksums, addressed (if at all) to the helper's own unit, and every payload on its allowlist.
# The one exception is a lone 00 byte, the fast-init pulse discovery2-diag sends on platforms
# that can't send a break. The helpers also check each request higher up, on the K-line calls,
# so a blocked request fails early with a clear message; this is the check that can't be got round.
PORT_GUARD = r"""
import serial as _serial

class Blocked(Exception):
    pass

blocked = []   # what the guards stopped, for the helper's report

def _frames(data):
    out, i = [], 0
    while i < len(data):
        fmt = data[i]
        mode = fmt >> 6
        if mode == 1:
            raise Blocked("blocked bytes on the wire: " + data[:8].hex(" "))
        hdr = 3 if mode else 1
        target = data[i + 1] if mode and i + 1 < len(data) else None
        n = fmt & 0x3F
        if n == 0:
            if i + hdr >= len(data):
                raise Blocked("blocked bytes on the wire that aren't a whole frame: " + data[:8].hex(" "))
            n, hdr = data[i + hdr], hdr + 1
        end = i + hdr + n
        if n == 0 or end >= len(data):
            raise Blocked("blocked bytes on the wire that aren't a whole frame: " + data[:8].hex(" "))
        if sum(data[i:end]) & 0xFF != data[end]:
            raise Blocked("blocked a frame with a bad checksum: " + data[i:end + 1][:8].hex(" "))
        out.append((target, bytes(data[i + hdr:end])))
        i = end + 1
    return out

def install_port_guard(allows, unit=None):
    # allows(payload) for one unit, or {address: allows} for several (the Dashboard).
    # Only the wake-up (81) carries an address: the frames after it don't, and every unit with a
    # link still open takes them as its own. So the guard keeps the units that may be listening:
    # an addressed frame adds its unit, and an unaddressed 82 (stop communication) ends the link
    # of every unit that hears it. A frame has to pass the rule of every unit that may hear it,
    # and an unaddressed one with nobody listening has to pass every unit's rule.
    rules = allows if isinstance(allows, dict) else {unit: allows}
    listening = set()
    write = _serial.Serial.write
    def guarded(self, data, *a, **k):
        data = bytes(data)
        after = set(listening)
        if data != b"\x00":
            try:
                frames = _frames(data)
            except Blocked:
                blocked.append(data[:4].hex(" "))
                raise
            for target, payload in frames:
                if target is not None and target not in rules:
                    blocked.append(payload[:4].hex(" "))
                    raise Blocked("blocked a frame to another unit: " + data[:8].hex(" "))
                if target is not None:
                    after.add(target)
                hearers = after or set(rules)
                if not all(rules[u](payload) for u in hearers):
                    blocked.append(payload[:4].hex(" "))
                    raise Blocked("blocked a frame on the wire: " + payload[:6].hex(" "))
                if target is None and payload == b"\x82":
                    after = set()
        try:
            n = write(self, data, *a, **k)
        except BaseException:
            listening.update(after)   # it may have gone out: keep any unit it woke, end no link
            raise
        listening.clear()
        listening.update(after)
        return n
    _serial.Serial.write = guarded
"""

# --- The Dashboard, read only ----------------------------------------------------------------
# discovery2-diag's Dashboard is guarded so it can only read, now that clearing, the output tests
# and the bleeds are in the launcher, each with its own checks. The Dashboard's page has no admin gate
# on /command, and from there it can send 31 DD (clear), the 30 xx output tests, 31 C2 injector
# pulses and every Wabco routine (bleeds, valve tests, pump, SLS). The launcher no longer runs
# "python tools/dashboard.py". It runs this, which installs the port guard and then starts the
# same Dashboard in the same process, so every byte it writes goes through the guard.
# What gets out, and nothing else:
#   engine ECU 0x13: 81 82 3E 1A 21 20, 10 A0 (the Td5's session), 27 01 / 27 02 (the unlock)
#   ABS 0x29:        81 82 3E 1A 21 20
# Anything else, or a frame to any other address (airbag, BCU, the V8's OBD), stops at the
# port and the Dashboard shows the error. A Defender has no airbag or BCU to answer, so their
# slow init never gets as far as writing a byte.
DASHBOARD_GUARD = PORT_GUARD + r"""
import runpy, sys

def engine_reads(d):
    if not d:
        return False
    if d[0] in (0x81, 0x82, 0x3E, 0x1A, 0x21, 0x20):
        return True
    if d[0] == 0x10:
        return len(d) > 1 and d[1] == 0xA0
    if d[0] == 0x27:
        return len(d) > 1 and d[1] in (0x01, 0x02)
    return False

def abs_reads(d):
    return bool(d) and d[0] in (0x81, 0x82, 0x3E, 0x1A, 0x21, 0x20)

install_port_guard({0x13: engine_reads, 0x29: abs_reads})
sys.argv = ["tools/dashboard.py"] + sys.argv[1:]
runpy.run_path("tools/dashboard.py", run_name="__main__")
"""

BRAKE_STEPS = ("released", "hard", "light", "released2")
LID_1E = re.compile(r"61 1E ([0-9A-F]{2}) ([0-9A-F]{2})", re.I)
ENGINE_ADDRESS = 0x13

D2_READ_1E = PORT_GUARD + r"""
import sys
from d2diag.kline import KLine
from d2diag.kwp2000 import KWP2000
from d2diag.transport import SerialTransport
from d2diag.td5 import Td5

def allowed(d):   # connect, the Td5's session and unlock, reads, keep-alive, disconnect
    if not d:
        return False
    if d[0] in (0x81, 0x82, 0x3E, 0x1A, 0x21, 0x20):
        return True
    if d[0] == 0x10:
        return len(d) > 1 and d[1] == 0xA0
    if d[0] == 0x27:
        return len(d) > 1 and d[1] in (0x01, 0x02)
    return False

def guard(fn):
    def wrapped(data, *a, **k):
        if not allowed(bytes(data)):
            raise RuntimeError("blocked a request that isn't a read: " + bytes(data)[:4].hex(" "))
        return fn(data, *a, **k)
    return wrapped

install_port_guard(allowed, 0x13)
kline = KLine(SerialTransport(sys.argv[1], timeout=1.0))
kline.request = guard(kline.request)
kline.converse = guard(kline.converse)
kwp = KWP2000(kline, tolerant=True)
t = Td5(kwp)
t.open()
try:
    t.establish()
    data = kwp.read_local_identifier(0x1E)
    print("61 1E " + data[:2].hex(" ").upper())
finally:
    t.release()
"""


def read_brake_switches():
    """One read of LID 0x1E: openhood first (tested on a 1999 Defender), then discovery2-diag."""
    cable = find_cable()
    if not cable:
        raise LaunchError("No USB cable found. Plug the KKL cable into the Pi and the vehicle, then try again.")
    attempts, logs = [], []
    exe = openhood_exe()
    if exe:
        attempts.append(("openhood", [exe, "request", "--profile", OPENHOOD_PROFILE, "--port", cable,
                                      "--adapter", "kkl", "21 1E"], None, {}))
    if (D2_DIR / "src" / "d2diag").exists():
        attempts.append(("discovery2-diag", [sys.executable, "-c", D2_READ_1E, cable], D2_DIR,
                         {"PYTHONPATH": "src"}))
    if not attempts:
        raise LaunchError("Neither openhood nor discovery2-diag is installed. Run td5-setup.sh on the Pi.")
    for name, argv, cwd, extra in attempts:
        if name == "openhood":
            wait_for_quiet(QUIET_BEFORE_CONNECT)  # discovery2-diag waits by itself
        try:
            r = subprocess.run(argv, cwd=cwd, env={**os.environ, **extra}, capture_output=True,
                               text=True, timeout=60)
            out = (r.stdout + r.stderr).strip()
        except (OSError, subprocess.TimeoutExpired) as e:
            out = str(e)
        finally:
            line_used()
        m = LID_1E.search(out)
        if m:
            db1, db2 = int(m.group(1), 16), int(m.group(2), 16)
            return {"db1": db1, "db2": db2, "raw": f"61 1E {m.group(1).upper()} {m.group(2).upper()}",
                    "main_pressed": not (db2 & 0x80), "second_bit": db1 & 0x01, "via": name}
        logs.append(f"--- {name} ---\n" + "\n".join(out.splitlines()[-8:]))
    raise LaunchError("The engine ECU didn't answer. Check the ignition is on (engine off) and the "
                      "cable is plugged into the diagnostic socket.", log="\n\n".join(logs))


def brake_verdict(r):
    if any(step not in r for step in BRAKE_STEPS):
        return None
    rel, hard, light, rel2 = (r[step] for step in BRAKE_STEPS)
    fails, checks = [], []
    if rel["main_pressed"] or rel2["main_pressed"]:
        fails.append("The main contact says the pedal is pressed with your foot off. The switch may be "
                     "stuck or out of adjustment, and the brake lights may be staying on.")
    if not hard["main_pressed"]:
        fails.append("The main contact didn't see the pedal being pressed. Check the brake lights work; "
                     "if they don't, check the switch, its plug and its fuse.")
    notes = []
    base = rel["second_bit"]
    if all(r[step]["second_bit"] == 1 for step in BRAKE_STEPS):
        # The 1999 Defender openhood read looked exactly like this: no cruise, contact not wired.
        notes.append("The second contact (used for cruise control) isn't reported by this engine ECU. "
                     "That's normal without cruise control, so it isn't counted.")
    else:
        if rel2["second_bit"] != base:
            fails.append("The second contact didn't go back when you let go of the pedal, so the switch "
                         "may be sticking.")
        if hard["second_bit"] == base:
            checks.append("The second contact (cruise control side) didn't change when you pressed the "
                          "pedal. That half of the switch may have failed. Check it with a multimeter.")
        elif light["main_pressed"] != (light["second_bit"] != base):
            checks.append("At the light touch only one contact had switched. Do the light-touch step "
                          "again; if it happens again, the two halves switch at different points, which "
                          "suggests a worn or badly adjusted switch.")
    if fails:
        return {"status": "fail", "reasons": fails + checks + notes}
    if checks:
        return {"status": "check", "reasons": checks + notes}
    return {"status": "pass", "reasons": ["The brake switch followed the pedal: foot off, firm press, "
                                          "light touch and foot off again."] + notes}


class BrakeTest:
    def __init__(self):
        self.lock = threading.Lock()
        self.busy = False
        self.results = {}

    def state(self):
        with self.lock:
            results = dict(self.results)
        return {"results": results, "verdict": brake_verdict(results)}

    def reset(self):
        with self.lock:
            self.results = {}
        return self.state()

    def read(self, step):
        if step not in BRAKE_STEPS:
            raise LaunchError("Unknown step.")
        cable_free_for_check()
        with self.lock:
            if self.busy:
                raise LaunchError("Already reading.")
            if step != "released" and "released" not in self.results:
                raise LaunchError("Do the foot-off reading first.")
            self.busy = True
        try:
            claim_cable("the brake test")
        except LaunchError:
            with self.lock:
                self.busy = False
            raise
        try:
            MGR.stop()  # the test needs the cable to itself
            result = read_brake_switches()
            with self.lock:
                if step == "released":
                    self.results = {}  # a new baseline starts a new test
                self.results[step] = result
        finally:
            free_cable()
            with self.lock:
                self.busy = False
        return self.state()


BRAKE = BrakeTest()


# --- ABS check (read-only) -------------------------------------------------------------
# Talks to the Wabco ABS unit at the Discovery 2 address (0x29) through discovery2-diag.
# Safety: the helper wraps the two K-line functions every message goes through
# (KLine.request and KLine.converse) and refuses anything that isn't on the allowlist below
# BEFORE it reaches the cable. So it can't clear faults (14), run tests, bleeds or the pump
# (31), drive outputs (30), unlock (27) or write anything; only connect, identify, read,
# keep-alive and disconnect can be sent. Reading doesn't change anything in the ECU.

ABS_HELPER = PORT_GUARD + r"""
import json, sys
from d2diag.kline import KLine
from d2diag.kwp2000 import KWP2000
from d2diag.transport import SerialTransport
from d2diag.slabs import SLABS_ADDRESS, Slabs

ALLOWED = {0x81: "StartCommunication", 0x82: "StopCommunication", 0x1A: "ReadEcuIdentification",
           0x21: "ReadDataByLocalIdentifier", 0x3E: "TesterPresent", 0x20: "StopDiagnosticSession"}
install_port_guard(lambda d: bool(d) and d[0] in ALLOWED, SLABS_ADDRESS)

def guard(fn):
    def wrapped(data, *a, **k):
        data = bytes(data)
        if not data or data[0] not in ALLOWED:
            blocked.append(data[:4].hex(" "))
            raise Blocked("blocked a request that isn't a read: " + data[:4].hex(" "))
        return fn(data, *a, **k)
    return wrapped

def build(port):
    kline = KLine(SerialTransport(port, timeout=1.0), target=SLABS_ADDRESS)
    kline.request = guard(kline.request)
    kline.converse = guard(kline.converse)
    return Slabs(KWP2000(kline, tolerant=True))

def main(port):
    out = {"answered": False, "blocked": blocked}
    s = build(port)
    s.open()
    try:
        try:
            # 3 tries with discovery2-diag's 28 s quiet period between them: the Wabco unit only
            # answers a wake-up after the line has been quiet for a while.
            out["c1"] = s.establish(attempts=3, progress=lambda m: print("progress:", m, flush=True)).hex(" ")
        except Exception as e:
            out["error"] = f"{type(e).__name__}: {e}"
            return out
        reads = 0
        try:
            out["versions"] = s.read_software_versions()
            reads += 1
        except Exception as e:
            out["versions_error"] = f"{type(e).__name__}: {e}"
        for key, read in (("current", s.read_current_faults_raw), ("logged", s.read_logged_faults_raw)):
            try:
                out[key] = {"raw": read().hex(" ")}
                reads += 1
            except Exception as e:
                out[key] = {"error": f"{type(e).__name__}: {e}"}
            try:
                s.tester_present()
            except Exception:
                pass
        switches = {}
        for lid in (0x42, 0x48, 0x56, 0x58):
            try:
                switches[f"21 {lid:02X}"] = s.read_data(lid).hex(" ")
                s.tester_present()
            except Exception as e:
                switches[f"21 {lid:02X}"] = f"{type(e).__name__}"
        out["switch_blocks"] = switches
        # A wake-up reply alone can be line noise (discovery2-diag saw this on a car), so it only
        # counts as an answer once a real read has come back.
        out["answered"] = reads > 0
        if not reads:
            out["error"] = "It seemed to answer the wake-up, but none of the reads came back."
        return out
    finally:
        s.release()

if __name__ == "__main__":
    result = main(sys.argv[1])
    print("ABSJSON " + json.dumps(result), flush=True)
"""


# Wabco D fault memory: 21 47 (current) and 21 11 (stored), 16 bytes, one bit per fault.
# Names: RSW Solutions' Discovery 2 Wabco list. Its numbers follow a pattern, code "XYb" =
# byte XY-1, bit b, which matches every bit discovery2-diag proved on cars (3.4, 5.4 to 5.7,
# 10.4). Nanocom shows the same bits as byte+1 and bit+1, and the codes Defender owners post
# agree: 01-03, 01-04, 01-05 pump, 02-02 engine PWM signal, 11-05 shuttle valve switch. So the
# Defender's unit uses the same list. The four "bad output" sensor bits (byte 7) are placed by
# the pattern only; RSW doesn't print their numbers.
_WHEELS = ("front right", "rear left", "front left", "rear right")  # the unit's sensor order
_VALVES = ("front right inlet", "front right outlet", "front left inlet", "front left outlet",
           "rear right inlet", "rear right outlet", "rear left inlet", "rear left outlet")


def _wabco_faults():
    t = {(0, 2): "pump failure - monitor line", (0, 3): "pump failure - pump not running when on",
         (0, 4): "pump failure - pump sticking", (0, 5): "pump failure - pump running when off",
         (0, 6): "shuttle valve switch - long-term failure", (0, 7): "ECU internal valve relay bad",
         (1, 0): "no battery supply voltage", (1, 1): "engine PWM signal bad (from the engine ECU)",
         (1, 2): "ECU earth or reference earth bad", (1, 3): "gear information not valid",
         (10, 0): "sticking throttle detected", (10, 1): "shuttle valve sticking",
         (10, 2): "internal ECU comms error", (10, 3): "shuttle valve switch - dynamic failure",
         (10, 4): "shuttle valve switch - electrical failure"}
    for byte, kind in ((2, "open circuit"), (4, "short to earth"), (6, "short to supply"),
                       (8, "drive short to supply")):
        for bit, valve in enumerate(_VALVES):
            t[(byte, bit)] = f"{valve} valve - {kind}"
    for byte, kind in ((3, "open circuit"), (5, "short to earth"), (7, "short to supply"),
                       (9, "drive short to supply")):
        t[(byte, 0)] = f"pump relay - {kind}"
        t[(byte, 1)] = f"brake light relay - {kind}"
    for byte, kind in ((3, "output low"), (5, "electrical failure"), (7, "bad output")):
        for bit, wheel in enumerate(_WHEELS, start=4):
            t[(byte, bit)] = f"{wheel} wheel sensor - {kind}"
    return t


WABCO_FAULTS = _wabco_faults()
WABCO_KIND = {(0, 2): "pump", (0, 3): "pump", (0, 4): "pump", (0, 5): "pump", (0, 6): "shuttle", (10, 1): "shuttle", (10, 3): "shuttle", (10, 4): "shuttle",
              (1, 1): "engine", (10, 0): "engine", (1, 2): "earth", (1, 0): "supply"}


def decode_wabco(raw_hex):
    """[{code, text, kind}] for every set bit; code is Nanocom style (byte+1, bit+1)."""
    out = []
    for i, byte in enumerate(bytes.fromhex(raw_hex)[:16]):
        for b in range(8):
            if byte >> b & 1:
                out.append({"code": f"{i + 1:02d}-{b + 1:02d}",
                            "text": WABCO_FAULTS.get((i, b), f"not in the list (byte {i}, bit {b})"),
                            "kind": WABCO_KIND.get((i, b), "")})
    return out


class AbsCheck:
    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.progress = []
        self.result = None
        self.error = None
        self.log = ""
        self.started = 0.0
        self.finished = None   # monotonic time the last check ended, so the page can tell which came last
        self.saved = None      # the History report the last check went into

    def state(self):
        with self.lock:
            return {"running": self.running, "progress": list(self.progress[-6:]),
                    "elapsed": int(time.monotonic() - self.started) if self.running else None,
                    "result": self.result, "error": self.error, "log": self.log, "finished": self.finished,
                    "saved": self.saved}

    def start(self):
        if not (D2_DIR / "src" / "d2diag" / "slabs").exists():
            raise LaunchError("discovery2-diag isn't installed. Run td5-setup.sh on the Pi.")
        cable = find_cable()
        if not cable:
            raise LaunchError("No USB cable found. Plug the KKL cable into the Pi and the vehicle, then try again.")
        cable_free_for_check()
        with self.lock:
            if self.running:
                return
            claim_cable("the ABS check")
            self.running, self.progress, self.result, self.error, self.log = True, [], None, None, ""
            self.saved = None
            self.started = time.monotonic()
        threading.Thread(target=self._run, args=(cable,), daemon=True).start()

    def _run(self, cable):
        lines = []
        try:
            MGR.stop()  # the check needs the cable to itself
            proc = subprocess.Popen([sys.executable, "-c", ABS_HELPER, cable], cwd=D2_DIR,
                                    env={**os.environ, "PYTHONPATH": "src"}, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            # Three wake-ups with quiet periods take about 90 s; kill it if it hangs past this.
            watchdog = threading.Timer(210, proc.kill)
            watchdog.start()
            try:
                for line in proc.stdout:
                    line = line.rstrip()
                    lines.append(line)
                    if line.startswith("progress:"):
                        with self.lock:
                            self.progress.append(line.split(":", 1)[1].strip().replace("funktionell", "functional"))
                proc.wait(timeout=10)
            finally:
                watchdog.cancel()
                line_used()
            result = next((json.loads(l[8:]) for l in reversed(lines) if l.startswith("ABSJSON ")), None)
            for key in ("current", "logged"):
                block = (result or {}).get(key)
                if block and "raw" in block:
                    block["faults"] = decode_wabco(block["raw"])
            with self.lock:
                if result is None:
                    self.error = "The check stopped before it finished."
                    self.log = "\n".join(lines[-15:])
                else:
                    self.result = result
            saved = HISTORY.add("abs_read", result)
            with self.lock:
                self.saved = saved
        except Exception as e:  # noqa: BLE001
            with self.lock:
                self.error = f"{type(e).__name__}: {e}"
                self.log = "\n".join(lines[-15:])
        finally:
            free_cable()
            with self.lock:
                self.running, self.finished = False, time.monotonic()


ABS = AbsCheck()


# --- ABS tools: clear codes, pump run, live view ------------------------------------------
# These go past the read-only rule on purpose, and were agreed one by one. Each write is allowed
# byte for byte, and only in its own mode; everything else is the same reads as the ABS check.
#   clear  14 FF FF                       discovery2-diag and ostler: proven on a Discovery 2's
#                                         Wabco, and on the reference Defender's in Dec 2026
#   pump   31 25 08 FA                    sniffed from the factory tool on a Discovery 2 as the
#                                         ABS pump relay. FA looks like a time, so it's sent once
#                                         and the session is ended after a few seconds. 31 25 02 FA,
#                                         the other variant seen, is NOT sent: the notes disagree on
#                                         what it is (pump off, or the SLS buzzer).
#   watch  reads only: 21 47 current faults, 21 50 wheel sensor volts, 21 44 supply, 21 42/48
#          switch blocks, 21 43 wheel speeds. These are the ones the Defender's unit answers
#          (it refuses 21 54, 21 56 and 21 58), so the session stays up.
ABS_TOOL_HELPER = PORT_GUARD + r"""
import json, signal, sys, time
from d2diag.kline import KLine
from d2diag.kwp2000 import KWP2000, NegativeResponse
from d2diag.transport import SerialTransport
from d2diag.slabs import SLABS_ADDRESS, Slabs

MODE = sys.argv[2]
READS = {0x81, 0x82, 0x1A, 0x21, 0x3E, 0x20}
EXTRA = {"clear": {bytes.fromhex("14ffff")}, "pump": {bytes.fromhex("312508fa")}, "watch": set()}[MODE]
STANDSTILL = "7c 00 7c 00 7c 00 7c 00"   # 21 43 with the wheels still (the reference Defender and a D2)

def ok(payload):
    return bool(payload) and (payload[0] in READS or payload in EXTRA)

install_port_guard(ok, SLABS_ADDRESS)

def guard(fn):
    def wrapped(data, *a, **k):
        data = bytes(data)
        if not ok(data):
            raise Blocked("blocked a request: " + data[:6].hex(" "))
        return fn(data, *a, **k)
    return wrapped

def stop(*_):
    raise KeyboardInterrupt
signal.signal(signal.SIGTERM, stop)

def say(kind, obj):
    print(kind + " " + json.dumps(obj), flush=True)

def read(s, lid):
    try:
        return s.read_data(lid).hex(" ")
    except Blocked:
        raise
    except Exception:
        return None

def faults(s):
    out = {}
    for key, fn in (("current", s.read_current_faults_raw), ("logged", s.read_logged_faults_raw)):
        try:
            out[key] = fn().hex(" ")
        except Blocked:
            raise
        except Exception as e:
            out[key] = None
            out[key + "_error"] = f"{type(e).__name__}: {e}"
    return out

def attempt(fn, out):
    try:
        out["answer"] = (fn() or b"").hex(" ")
        out["done"] = True
    except Blocked:
        raise
    except NegativeResponse as e:
        out["refused"] = str(e)       # the unit answered "no": nothing happened
    except Exception as e:
        out["noreply"] = f"{type(e).__name__}: {e}"   # no clear answer: it may have happened

def main(port):
    transport = SerialTransport(port, timeout=1.0)
    kline = KLine(transport, target=SLABS_ADDRESS)
    kline.request = guard(kline.request)
    kline.converse = guard(kline.converse)
    s = Slabs(KWP2000(kline, tolerant=True))
    s.open()
    out = {"mode": MODE}
    try:
        try:
            s.establish(attempts=3, progress=lambda m: print("progress:", m, flush=True))
        except Exception as e:
            out["error"] = f"No answer from the ABS unit ({type(e).__name__})."
            return out
        if MODE == "watch":
            t0, fails = time.monotonic(), 0
            while True:
                start = time.monotonic()
                frame = {"t": round(start - t0, 1)}
                try:
                    frame["current"] = s.read_current_faults_raw().hex(" ")
                except Blocked:
                    raise
                except Exception:
                    frame["current"] = None
                for lid in (0x50, 0x44, 0x42, 0x48, 0x43):
                    frame["%02X" % lid] = read(s, lid)
                fails = 0 if any(v for k, v in frame.items() if k != "t") else fails + 1
                say("FRAME", frame)
                if fails >= 3:
                    out["error"] = "The ABS unit stopped answering."
                    return out
                time.sleep(max(0.2, 1.5 - (time.monotonic() - start)))
        out["before"] = faults(s)
        if MODE == "clear":
            print("progress: Clearing the ABS fault memory", flush=True)
            attempt(lambda: s.clear_faults(), out)
            time.sleep(0.5)
        elif MODE == "pump":
            out["speeds"] = read(s, 0x43)
            if out["speeds"] != STANDSTILL:
                out["refused"] = "standstill"
            else:
                print("progress: Running the ABS pump", flush=True)
                attempt(lambda: s.start_routine(0x25, b"\x08\xfa"), out)
                for _ in range(4):   # let a timed run finish with the session still open
                    time.sleep(1.0)
                    try:
                        s.tester_present()
                    except Exception:
                        pass
        out["after"] = faults(s)
        return out
    finally:
        s.release()   # ends the session, so the unit takes its outputs back

if __name__ == "__main__":
    try:
        result = main(sys.argv[1])
    except KeyboardInterrupt:
        result = {"mode": MODE, "stopped": True}
    except Blocked as e:
        result = {"mode": MODE, "error": str(e), "blocked": True}
    say("ABSTOOL", result)
"""

ABS_SENSOR_ORDER = ("front right", "front left", "rear right", "rear left")  # 21 50, D2 notes
ABS_SENSOR_V = 0.019          # 0x72 = 2.17 V (discovery2-diag, read off the factory tool)
ABS_SENSOR_OK = (1.9, 2.5)    # Wabco: 2.0 to 2.4 V at rest, with a little margin for the scale
# 21 43: two bytes a wheel. 7C 00 with the wheels still (the reference Defender and a D2, where the factory
# tool shows it as 1.7 km/h, its floor). The scale and the wheel order aren't known for sure, so
# the live view only says still or turning, and which wheels have turned since it started.
ABS_STILL = bytes.fromhex("7c00")


def _bits(hexstr):
    return bytes.fromhex(hexstr) if hexstr else b""


class AbsTools:
    """One ABS job at a time: clear, pump or watch. Shares the cable rules with the checks."""
    def __init__(self):
        self.lock = threading.Lock()
        self.mode, self.running, self.proc = None, False, None
        self.progress, self.result, self.error, self.log = [], None, None, ""
        self.started = self.seen_at = 0.0
        self.finished = None
        self.saved = None   # the History report the last clear went into
        self.frame, self.first, self.changes, self.flipped = None, None, [], {}
        self.turned = set()

    def state(self):
        with self.lock:
            if self.mode == "watch":
                self.seen_at = time.monotonic()
            return {"mode": self.mode, "running": self.running, "progress": self.progress[-6:],
                    "elapsed": int(time.monotonic() - self.started) if self.running else None,
                    "result": self.result, "error": self.error, "log": self.log,
                    "finished": self.finished, "live": self._live_locked(), "saved": self.saved}

    def _live_locked(self):
        f = self.frame
        if not f:
            return None
        out = {"t": f.get("t"), "current": decode_wabco(f["current"]) if f.get("current") else None,
               "changes": self.changes[-8:], "sensors": None, "supply": None, "still": None, "switches": []}
        b50 = _bits(f.get("50"))
        if len(b50) >= 4:
            out["sensors"] = [{"wheel": w, "volts": round(b * ABS_SENSOR_V, 2),
                               "ok": ABS_SENSOR_OK[0] <= b * ABS_SENSOR_V <= ABS_SENSOR_OK[1]}
                              for w, b in zip(ABS_SENSOR_ORDER, b50[:4])]
        b44 = _bits(f.get("44"))
        if len(b44) >= 14:
            out["supply"] = round(b44[12] / 16, 1)
        b43 = _bits(f.get("43"))
        if len(b43) >= 8:
            words = [b43[i:i + 2] for i in range(0, 8, 2)]
            out["still"] = all(w == ABS_STILL for w in words)
            out["speeds"] = [{"wheel": w, "raw": v.hex(" ").upper(), "turning": v != ABS_STILL,
                              "turned": w in self.turned} for w, v in zip(ABS_SENSOR_ORDER, words)]
        for lid in ("42", "48"):
            out["switches"].append({"lid": f"21 {lid}", "raw": (f.get(lid) or "-").upper(),
                                    "flipped": sorted(self.flipped.get(lid, set()))})
        return out

    def _take_frame(self, frame):
        with self.lock:
            if self.first is None:
                self.first = frame
            b43 = _bits(frame.get("43"))
            for w, i in zip(ABS_SENSOR_ORDER, range(0, 8, 2)):
                if len(b43) >= i + 2 and b43[i:i + 2] != ABS_STILL:
                    self.turned.add(w)
            prev = self.frame
            self.frame = frame
            # bits in the switch blocks that have changed since the view started
            for lid in ("42", "48"):
                a, b = _bits(self.first.get(lid)), _bits(frame.get(lid))
                for i, (x, y) in enumerate(zip(a, b)):
                    for bit in range(8):
                        if (x ^ y) >> bit & 1:
                            self.flipped.setdefault(lid, set()).add(f"byte {i} bit {bit}")
            if prev and prev.get("current") is not None and frame.get("current") is not None:
                was = {x["code"]: x["text"] for x in decode_wabco(prev["current"])}
                now = {x["code"]: x["text"] for x in decode_wabco(frame["current"])}
                stamp = clock_text(frame.get("t") or 0)
                for code in sorted(now.keys() - was.keys()):
                    self.changes.append({"at": stamp, "code": code, "text": now[code], "came": True})
                for code in sorted(was.keys() - now.keys()):
                    self.changes.append({"at": stamp, "code": code, "text": was[code], "came": False})

    def start(self, mode):
        if mode not in ("clear", "pump", "watch"):
            raise LaunchError("Unknown ABS job.")
        if not (D2_DIR / "src" / "d2diag" / "slabs").exists():
            raise LaunchError("discovery2-diag isn't installed. Run td5-setup.sh on the Pi.")
        cable = find_cable()
        if not cable:
            raise LaunchError("No USB cable found. Plug the KKL cable into the Pi and the vehicle, then try again.")
        cable_free_for_check()
        with self.lock:
            if self.running:
                raise LaunchError("Another ABS job is running. Stop it first.")
            claim_cable({"clear": "clearing ABS codes", "pump": "the ABS pump run",
                         "watch": "the ABS live view"}[mode])
            self.mode, self.running = mode, True
            self.progress, self.result, self.error, self.log, self.saved = [], None, None, "", None
            self.started = self.seen_at = time.monotonic()
            self.frame, self.first, self.changes, self.flipped = None, None, [], {}
            self.turned = set()
        threading.Thread(target=self._run, args=(cable, mode), daemon=True).start()

    def stop(self):
        with self.lock:
            p = self.proc
        if p and p.poll() is None:
            p.terminate()   # the helper turns this into a clean release of the ABS session

    def yield_cable(self):
        """Before a tool starts: end a live view (it only reads), but never cut a clear or pump run."""
        with self.lock:
            mode, running = self.mode, self.running
        if not running:
            return
        if mode != "watch":
            raise LaunchError("An ABS job is still running. Wait for it to finish.")
        self.stop()
        for _ in range(50):
            if not self.running:
                return
            time.sleep(0.1)

    def _run(self, cable, mode):
        lines = []
        try:
            MGR.stop()
            proc = subprocess.Popen([sys.executable, "-c", ABS_TOOL_HELPER, cable, mode], cwd=D2_DIR,
                                    env={**os.environ, "PYTHONPATH": "src"}, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            with self.lock:
                self.proc = proc
            watchdog = threading.Timer(15 * 60 if mode == "watch" else 240, proc.kill)
            watchdog.start()
            if mode == "watch":   # stop when nobody is looking at the live view
                def idle_stop():
                    while proc.poll() is None:
                        time.sleep(2)
                        with self.lock:
                            idle = time.monotonic() - self.seen_at > 15
                        if idle:
                            proc.terminate()
                            return
                threading.Thread(target=idle_stop, daemon=True).start()
            try:
                for line in proc.stdout:
                    line = line.rstrip()
                    if line.startswith("FRAME "):
                        self._take_frame(json.loads(line[6:]))
                        continue
                    lines.append(line)
                    if line.startswith("progress:"):
                        with self.lock:
                            self.progress.append(line.split(":", 1)[1].strip().replace("funktionell", "functional"))
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
            finally:
                watchdog.cancel()
                line_used()
            result = next((json.loads(l[8:]) for l in reversed(lines) if l.startswith("ABSTOOL ")), None)
            for key in ("before", "after"):
                block = (result or {}).get(key) or {}
                for k in ("current", "logged"):
                    if block.get(k):
                        block[k + "_faults"] = decode_wabco(block[k])
            with self.lock:
                if result is None:
                    self.error, self.log = "It stopped before it finished.", "\n".join(lines[-15:])
                else:
                    self.result = result
                    if result.get("error"):
                        self.error, self.log = result["error"], "\n".join(lines[-15:])
            if mode == "clear":
                saved = HISTORY.add("abs_clear", result)
                with self.lock:
                    self.saved = saved
        except Exception as e:  # noqa: BLE001
            with self.lock:
                self.error, self.log = f"{type(e).__name__}: {e}", "\n".join(lines[-15:])
        finally:
            free_cable()   # before running goes False, so a waiting yield_cable finds it free
            with self.lock:
                self.running, self.proc, self.finished = False, None, time.monotonic()


ABS_TOOLS = AbsTools()


def clock_text(seconds):
    seconds = int(seconds)
    return f"{seconds // 60}:{seconds % 60:02d}"


# --- Gauges -------------------------------------------------------------------------------

# Readings outside these limits are physically impossible for a Td5, so they're cable glitches:
# discovery2-diag logged a KKL cable passing 4.5 bar of boost and 429 °C coolant on a motorway run.
# They're dropped (and counted) instead of flicking the needles.
PLAUSIBLE = {"rpm": (0, 6000), "speed": (0, 200), "battery": (6, 17), "coolant": (-40, 130),
             "airTemp": (-40, 100), "fuelTemp": (-40, 130), "boost": (-0.5, 3.0), "maf": (0, 1000),
             "ambientKpa": (50, 115), "pedal": (0, 5.5), "pedal2": (0, 5.5), "pedal3": (0, 5.5),
             "pedalSupply": (3, 6), "idleError": (-1500, 1500), "fuel": (0, 120),
             "brake": (0, 1), "clutch": (0, 1), "mapKpa": (40, 400), "mafVolts": (0, 5.5), "wastegate": (0, 100),
             **{f"balance{n}": (-200, 200) for n in range(1, 6)}}

# Columns of a drive recording, in order (speed in km/h as the ECU gives it).
RECORD_KEYS = ["rpm", "speed", "boost", "coolant", "fuelTemp", "airTemp", "maf", "fuel", "battery",
               "pedal", "pedal2", "pedal3", "pedalSupply", "idleError",
               "balance1", "balance2", "balance3", "balance4", "balance5", "ambientKpa", "brake", "clutch",
               "mapKpa", "mafVolts", "wastegate"]
# The Mark buttons while recording: what the vehicle was doing, so the data can be matched to it.
MARKS = ("Idle", "Full throttle", "Lift off", "Steady cruise", "Something odd")
RECORD_LIMIT = 200 * 1024 * 1024  # each file of a recording stops there
RX_PEDAL = re.compile(r"<- ((?:[0-9A-F]{2} )*?)61 1B ((?:[0-9A-F]{2} ?)+)")
RX_MANIFOLD = re.compile(r"<- (?:[0-9A-F]{2} )*?61 1C ((?:[0-9A-F]{2} ?)+)")
RX_FUELLING = re.compile(r"<- (?:[0-9A-F]{2} )*?61 1D ((?:[0-9A-F]{2} ?)+)")


def traffic_time(line):
    """openhood's clock (seconds since it started) at the front of one of its traffic lines."""
    try:
        return float(line.split(" ", 1)[0])
    except ValueError:
        return None


def diagnostic_header(csv_name):
    """The top of a diagnostic data file: what it is, so nobody mistakes it for a drive log."""
    ecu = (ECU.saved or {}).get("info") or {}
    names = [x for x in (ecu.get("part_number"), ecu.get("family") and f"{ecu['family']} ECU") if x]
    names += [f"{k} {ecu[v]}" for k, v in (("map", "config_tune"), ("fuel tune", "fuel_tune")) if ecu.get(v)]
    lines = ["Td5 diagnostic data, for testing",
             f"Recorded {time.strftime('%Y-%m-%d %H:%M:%S')} by td5-launcher, while openhood read the engine ECU.",
             "It's every message openhood sent the engine ECU and every answer, kept to work out new",
             "values and to test the launcher. It isn't needed for everyday use. Nothing extra was sent",
             "to the ECU to make it.",
             f"The gauge values for the same drive are in {csv_name}."]
    if names:
        lines.append(f"Engine ECU: {', '.join(names)}.")
    if HISTORY.vehicle()["model"]:
        lines.append(f"Vehicle: Land Rover {model_name(HISTORY.vehicle())}.")
    if clock_synced() is False:
        lines.append("The Pi's clock wasn't set from the internet, so the date may be wrong.")
    lines += ["Each line: seconds since Record was pressed (below 0 is from before), then openhood's",
              "line: its own clock in seconds, -> sent or <- received, and the bytes.",
              "MARK lines are the Mark button, with the same number as in the CSV's mark column."]
    return "".join(f"# {x}\n" for x in lines)


class GaugeFeed:
    """Follows openhood's live view stream (server-sent events on its watch port) and keeps the
    latest engine values for the gauges screen. It only listens: openhood does the reading with
    its read-only Td5 profile. The listener runs while the gauges screen keeps asking, or while a
    drive is being recorded, then stops."""

    def __init__(self):
        self.lock = threading.Lock()
        self.thread = None
        self.wanted_until = 0.0
        self.rec = None        # the recording in progress
        self.last_rec = None   # how the last one ended
        self.dropped = 0
        self.refusals = 0      # openhood connects refused because the ECU kept its old session
        self.recover_after = 0.0
        self.recent = collections.deque(maxlen=500)  # openhood's latest traffic lines
        self._clear()

    def _clear(self):
        self.values, self.unavailable = {}, []
        self.status, self.error, self.faults, self.updated = "idle", None, None, None

    def _ensure_listener(self):
        if not (self.thread and self.thread.is_alive()):
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()

    def state(self):
        tool, waiting = MGR.status(), MGR.waiting()
        note = None
        if waiting:
            left, why = waiting
            note = (why or "Letting the line go quiet so the engine ECU closes its last session.") + \
                f" Starting openhood in {left} s."
        with self.lock:
            self.wanted_until = time.monotonic() + 10
            self._ensure_listener()
            age = None if self.updated is None else round(time.monotonic() - self.updated, 1)
            rec = None
            if self.rec:
                r = self.rec
                rec = {"file": r["path"].name, "rows": r["rows"], "seconds": int(time.monotonic() - r["started"]),
                       "diagnostic": r["diag"]["path"].name if r["diag"] else None,
                       "marks": r["marks"], "last_mark": r["last_mark"]}
            return {"tool": tool["state"] if tool.get("tool") == "openhood" else None,
                    "status": self.status, "error": self.error, "values": dict(self.values),
                    "unavailable": list(self.unavailable), "faults": self.faults, "age": age,
                    "dropped": self.dropped, "recording": rec, "last_recording": self.last_rec,
                    "log_dir": str(LOG_DIR), "note": note, "mark_names": MARKS}

    # --- recording ---
    def start_recording(self, diagnostic=False):
        """A drive log: the gauge values as CSV, five rows a second. With diagnostic, also every
        line of openhood's traffic, in a text file next to it, for working out new values."""
        with self.lock:
            if self.rec:
                return
            if MGR.tool != "openhood":
                raise LaunchError("Open the gauges first, so openhood is reading the engine ECU.")
            LOG_DIR.mkdir(exist_ok=True)
            free = shutil.disk_usage(LOG_DIR).free
            if free < 300 * 1024 * 1024:
                raise LaunchError(f"Only {free // (1024 * 1024)} MB free on the SD card. Delete old "
                                  f"recordings in {LOG_DIR} first.")
            stamp = time.strftime("%Y%m%d-%H%M%S")
            path = LOG_DIR / f"drive-{stamp}.csv"
            f = open(path, "w", buffering=1)
            f.write("time,seconds," + ",".join(RECORD_KEYS) + ",mark\n")
            diag = None
            if diagnostic:
                dpath = LOG_DIR / f"drive-{stamp}-diagnostic.txt"
                try:
                    d = open(dpath, "w", buffering=1)
                    d.write(diagnostic_header(path.name))
                except OSError as e:
                    f.close()
                    raise LaunchError(f"Couldn't make the diagnostic data file: {e.strerror or e}.")
                diag = {"path": dpath, "file": d, "lines": 0, "last_t": None}
            now = time.monotonic()
            self.rec = {"path": path, "file": f, "rows": 0, "started": now, "last_row": 0.0,
                        "last_flush": now, "away_since": None, "diag": diag, "marks": 0, "last_mark": None}
            if diag and self.recent:
                # the lines just before Record was pressed, so the file starts with some context
                self._diag_write_locked("# from before Record was pressed\n")
                self._diag_backlog_locked(list(self.recent))
                if self.rec and self.rec["diag"]:
                    self._diag_write_locked("# Record pressed\n")
            self.last_rec = None
            self.wanted_until = max(self.wanted_until, now + 10)
            self._ensure_listener()

    def stop_recording(self, reason="Stopped."):
        with self.lock:
            self._stop_locked(reason)

    def _stop_locked(self, reason):
        if not self.rec:
            return
        r = self.rec
        for f in (r["file"], r["diag"] and r["diag"]["file"]):
            try:
                if f:
                    f.close()
            except OSError:
                pass
        self.last_rec = {"file": r["path"].name, "rows": r["rows"], "reason": reason, "marks": r["marks"],
                         "diagnostic": r["diag"]["path"].name if r["diag"] else None,
                         "diag_lines": r["diag"]["lines"] if r["diag"] else 0}
        self.rec = None

    def mark(self, label):
        """The Mark button: a numbered note in both files, at the moment it was pressed."""
        if label not in MARKS:
            raise LaunchError("Unknown mark.")
        with self.lock:
            r = self.rec
            if not r:
                raise LaunchError("Nothing is being recorded.")
            r["marks"] += 1
            secs = time.monotonic() - r["started"]
            text = f"{r['marks']} {label}"
            r["last_mark"] = {"n": r["marks"], "label": label, "seconds": int(secs)}
            self._diag_write_locked(f"{secs:.3f} MARK {text}\n")
            if self.rec:
                self._write_row_locked(mark=text)
        return self.state()

    def _write_row_locked(self, mark=""):
        r, now = self.rec, time.monotonic()
        if now - r["last_row"] < 0.2 and not mark:  # at most five rows a second, and a row per mark
            return
        r["last_row"] = now
        cells = [time.strftime("%Y-%m-%d %H:%M:%S"), f"{now - r['started']:.1f}"]
        cells += ["" if k not in self.values else f"{self.values[k]:g}" for k in RECORD_KEYS]
        cells.append(mark)
        try:
            r["file"].write(",".join(cells) + "\n")
            r["rows"] += 1
            self._flush_locked(now)
            if r["rows"] % 500 == 0 and r["path"].stat().st_size > RECORD_LIMIT:
                self._stop_locked("Stopped at 200 MB. Start a new recording to carry on.")
        except OSError as e:
            self._stop_locked(f"Couldn't write the file: {e}")

    def _flush_locked(self, now):
        """A power cut loses a second at most, of either file."""
        r = self.rec
        if now - r["last_flush"] > 1:
            for f in (r["file"], r["diag"] and r["diag"]["file"]):
                if f:
                    f.flush()
                    os.fsync(f.fileno())
            r["last_flush"] = now

    def _diag_write_locked(self, text):
        d = self.rec and self.rec["diag"]
        if not d:
            return
        try:
            d["file"].write(text)
            d["lines"] += 1
            self._flush_locked(time.monotonic())
            if d["lines"] % 500 == 0 and d["path"].stat().st_size > RECORD_LIMIT:
                self._stop_locked("Stopped at 200 MB. Start a new recording to carry on.")
        except OSError as e:
            self._stop_locked(f"Couldn't write the file: {e}")

    def _diag_traffic_locked(self, line):
        """One live line of openhood's traffic, as it comes."""
        d = self.rec and self.rec["diag"]
        if not d or not line:
            return
        t = traffic_time(line)
        if t is not None:
            d["last_t"] = t
        self._diag_write_locked(f"{time.monotonic() - self.rec['started']:.3f} {line}\n")

    def _diag_backlog_locked(self, lines):
        """openhood starts each new connection with its last 500 lines. Write the ones the file
        hasn't got: all of them the first time (so it starts with the connect), after a dropped
        connection only the newer ones, and all again after openhood started afresh (its clock
        went back). Their time is worked out from openhood's clock, taking the newest as now."""
        d = self.rec and self.rec["diag"]
        stamped = [(traffic_time(x), x) for x in lines or []]
        stamped = [(t, x) for t, x in stamped if t is not None]
        if not d or not stamped:
            return
        newest, oldest, last = stamped[-1][0], stamped[0][0], d["last_t"]
        if last is not None and newest < last:
            self._diag_write_locked("# openhood started again\n")
            last = None
        elif last is not None and oldest > last:
            self._diag_write_locked("# some lines are missing here: the connection to openhood dropped\n")
        now = time.monotonic() - self.rec["started"]
        for t, x in stamped:
            if last is None or t > last:
                self._diag_write_locked(f"{now - (newest - t):.3f} {x}\n")
                if not self.rec:
                    return
        if self.rec and self.rec["diag"]:
            self.rec["diag"]["last_t"] = newest

    # --- listening ---
    def _wanted(self):
        return self.rec is not None or time.monotonic() < self.wanted_until

    def _run(self):
        port = TOOLS["openhood"]["port"]
        while self._wanted():
            if MGR.tool != "openhood" or not port_open(port):
                waiting = MGR.waiting() is not None
                with self.lock:
                    self._clear()
                    if self.rec and waiting:
                        self.rec["away_since"] = None  # openhood is only waiting for a quiet line
                    elif self.rec:
                        away = self.rec["away_since"] = self.rec["away_since"] or time.monotonic()
                        if time.monotonic() - away > 5:
                            self._stop_locked("openhood stopped, so the recording ended.")
                time.sleep(0.5)
                continue
            if self.rec:
                self.rec["away_since"] = None
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            try:
                conn.request("GET", "/events")
                resp = conn.getresponse()
                if resp.status != 200:
                    raise OSError(f"openhood answered {resp.status}")
                while self._wanted():
                    line = resp.readline()
                    if not line:
                        break
                    if line.startswith(b"data: "):
                        self._apply(json.loads(line[6:]))
            except (OSError, ValueError, http.client.HTTPException):
                time.sleep(1)
            finally:
                conn.close()

    def _clean(self, d):
        out = {}
        for k, v in (d or {}).items():
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                continue
            lo, hi = PLAUSIBLE.get(k, (float("-inf"), float("inf")))
            if lo <= v <= hi:
                out[k] = v
            else:
                self.dropped += 1
        return out

    def _raw_values(self, line):
        """Values openhood reads but doesn't name, taken from its raw answers: the pedal tracks
        (61 1B), and from 61 1C and 61 1D the manifold's absolute pressure, the MAF sensor's
        voltage and the wastegate control. No extra requests: openhood asks for all three."""
        return self._pedal_tracks(line) or self._manifold(line) or self._fuelling(line)

    def _manifold(self, line):
        """61 1C: 16-bit words, manifold pressure in 0.01 kPa at data offset 0 (openhood and
        discovery2-diag agree, and it reads the outside air pressure with the engine off) and the
        MAF sensor in mV at offset 6. discovery2-diag has the voltage only as a candidate; on the
        reference Defender it went with the air mass: 0.06 V with the key on, 1.75 to 2.0 V at idle."""
        m = RX_MANIFOLD.search(line)
        data = bytes.fromhex(m.group(1))[:-1] if m else b""
        if len(data) < 8:
            return {}
        word = lambda i: int.from_bytes(data[i:i + 2], "big")
        return self._clean({"mapKpa": word(0) / 100, "mafVolts": word(6) / 1000})

    def _fuelling(self, line):
        """61 1D: the wastegate control, data offset 17, 0 to 255 for 0 to 100 % (a discovery2-diag
        candidate, not confirmed: the reference Defender has only been logged at idle, where it
        drifted from 16 % to 8 % as the engine warmed). discovery2-diag's EGR at offset 15 is left
        out: on that Defender, offsets 14 and 15 repeat the injected fuel (offset 6) in 197 of 198 answers, so
        it's a fuel figure, not the EGR valve."""
        m = RX_FUELLING.search(line)
        data = bytes.fromhex(m.group(1))[:-1] if m else b""
        if len(data) < 18:
            return {}
        return self._clean({"wastegate": round(data[17] * 100 / 255, 1)})

    def _pedal_tracks(self, line):
        """The accelerator pedal tracks, from the raw 61 1B answer openhood logs. openhood names
        only track 1 and the supply; the tracks are 16-bit mV at data offsets 0, 2 and 4
        (discovery2-diag and openhood agree on that layout). The supply sits at offset 8 in a
        10-byte answer (openhood's 1999 Defender) and at offset 6 in an 8-byte one: the reference 1999
        Defender answers `61 1B 02 66 11 42 00 00 13 9D`, so 0.61 V, 4.42 V, track 3 unused
        and a 5.02 V supply. openhood shows no supply for the short answer, so this fills it in.
        The frame's last byte is its checksum."""
        m = RX_PEDAL.search(line)
        if not m:
            return {}
        data = bytes.fromhex(m.group(2))[:-1]
        if len(data) < 6:
            return {}
        word = lambda i: int.from_bytes(data[i:i + 2], "big") / 1000
        # Track 1 and the supply are taken from the same frame too, so all the tracks shown come
        # from one reading even while the pedal is moving.
        out = {"pedal": word(0), "pedal2": word(2), "pedal3": word(4)}
        if len(data) >= 10:
            out["pedalSupply"] = word(8)
        elif len(data) >= 8:
            out["pedalSupply"] = word(6)
        return self._clean(out)

    def _apply(self, e):
        with self.lock:
            kind = e.get("type")
            if kind == "state":
                st = e.get("state") or {}
                self.status, self.error = st.get("status") or "idle", st.get("error")
                self._watch_refusals()
                self.unavailable = list(st.get("unavailable") or [])
                self.values = self._clean(st.get("values"))
                for line in e.get("traffic") or []:
                    self.values.update(self._raw_values(line))
                self.recent.clear()
                self.recent.extend(e.get("traffic") or [])
                if self.rec:
                    self._diag_backlog_locked(e.get("traffic"))
                self.faults = None if st.get("faults") is None else len(st["faults"])
                self.updated = time.monotonic() if self.values else None
            elif kind == "values":
                self.values.update(self._clean(e.get("values")))
                self.status, self.updated = "connected", time.monotonic()
                if self.rec:
                    self._write_row_locked()
            elif kind == "traffic":
                self.values.update(self._raw_values(e.get("line") or ""))
                self.recent.append(e.get("line") or "")
                if self.rec:
                    self._diag_traffic_locked(e.get("line") or "")
            elif kind == "faults":
                self.faults = None if e.get("faults") is None else len(e["faults"])

    def _watch_refusals(self):
        """openhood retries a refused connect every 5 s, and each try keeps the ECU's old session
        alive, so it can be refused for good. After two refusals in a row, restart it after
        15 s of quiet, which is what openhood's own notes say to do."""
        if self.status == "connected":
            self.refusals = 0
        elif self.status == "failed" and "last session open" in (self.error or ""):
            self.refusals += 1
            if self.refusals >= 2 and time.monotonic() > self.recover_after:
                self.refusals, self.recover_after = 0, time.monotonic() + 60
                threading.Thread(target=self._restart_openhood, daemon=True).start()

    def _restart_openhood(self):
        if MGR.tool == "openhood":
            try:
                MGR.start("openhood", quiet=QUIET_AFTER_REFUSAL, restart=True,
                          note="The engine ECU kept its last session open, so openhood is starting again.")
            except LaunchError:
                pass


GAUGES = GaugeFeed()


# --- ECU info ---------------------------------------------------------------------------
# What Nanocom shows under Settings as read-only identification, from Ekaitza_Itzali's Td5 tool:
#   21 32  config tune ID (8 ASCII), fuel tune ID (8 ASCII), homologation (4 ASCII)
#   1A 87  VIN: 11 ASCII + 3 BCD bytes (only a later NNN ECU gives the long answer)
#   1A 9A  ECU part number: 3 ASCII + 3 BCD bytes, e.g. NNN000120 (Ekaitza asks only an NNN)
# Ekaitza tells the two Td5 ECUs apart by the VIN answer: an NNN gives a long one (over 40 bytes
# on the wire), an early MSB doesn't. Read once when asked and kept in a file, so it adds nothing
# to the gauges' traffic.

ECU_INFO_FILE = APP_DIR / "ecu-info.json"
NNN_VIN_BYTES = 30  # data bytes after 5A 87; Ekaitza's "> 40 on the wire" is about 37
ECU_ANSWER = {"21 32": re.compile(r"61 32((?: [0-9A-F]{2})+)", re.I),
              "1A 87": re.compile(r"5A 87((?: [0-9A-F]{2})+)", re.I),
              "1A 9A": re.compile(r"5A 9A((?: [0-9A-F]{2})+)", re.I)}

# One discovery2-diag session for all three reads, used if openhood can't connect. Like the ABS
# check, every request is checked before it reaches the cable: only connect, session and unlock
# (what any Td5 reading needs), identification reads, data reads, keep-alive and disconnect.
ECU_HELPER = PORT_GUARD + r"""
import sys
from d2diag.kline import KLine
from d2diag.kwp2000 import KWP2000, NegativeResponse
from d2diag.transport import SerialTransport
from d2diag.td5 import Td5

def allowed(d):
    if not d:
        return False
    sid = d[0]
    if sid in (0x81, 0x82, 0x3E, 0x1A, 0x21, 0x20):
        return True
    if sid == 0x10:
        return len(d) > 1 and d[1] == 0xA0          # the Td5's diagnostic session only
    if sid == 0x27:
        return len(d) > 1 and d[1] in (0x01, 0x02)  # unlock: ask for the seed, send the key
    return False

def guard(fn):
    def wrapped(data, *a, **k):
        data = bytes(data)
        if not allowed(data):
            raise Blocked("blocked a request that isn't a read: " + data[:4].hex(" "))
        return fn(data, *a, **k)
    return wrapped

install_port_guard(allowed, 0x13)
kline = KLine(SerialTransport(sys.argv[1], timeout=1.0))
kline.request = guard(kline.request)
kline.converse = guard(kline.converse)
kwp = KWP2000(kline, tolerant=True)
NNN_VIN_BYTES = {NNN_VIN_BYTES}
t = Td5(kwp)
t.open()
try:
    t.establish(idle=5.0, attempts=3)  # 5 s quiet first, as discovery2-diag does
    long_vin = False
    for sid, ident, pos in ((0x21, 0x32, 0x61), (0x1A, 0x87, 0x5A), (0x1A, 0x9A, 0x5A)):
        if ident == 0x9A and not long_vin:
            break  # like Ekaitza: only an NNN is asked for its part number
        try:
            data = kwp.request(sid, bytes([ident]))   # starts with the echoed identifier
            print("ANSWER %02X %s" % (pos, data.hex(" ").upper()), flush=True)
            if ident == 0x87:
                long_vin = len(data) - 1 >= NNN_VIN_BYTES
        except Blocked:
            raise
        except NegativeResponse as e:
            print("REFUSED %02X %02X %s" % (sid, ident, e), flush=True)  # it answered: "no"
        except Exception as e:
            print("NOANSWER %02X %02X %s" % (sid, ident, e), flush=True)
finally:
    t.release()
""".replace("{NNN_VIN_BYTES}", str(NNN_VIN_BYTES))


def _ascii(b):
    return "".join(chr(c) for c in b if 32 <= c < 127).strip()


def _bcd(b):
    return "".join(f"{(c >> 4) * 10 + (c & 0x0F):02d}" for c in b)


def decode_ecu_info(raw):
    """raw: {"21 32": bytes after 61 32, ...}. Returns what could be decoded."""
    info = {}
    d = raw.get("21 32")
    if d and len(d) >= 16:
        info["config_tune"], info["fuel_tune"] = _ascii(d[0:8]), _ascii(d[8:16])
        if len(d) >= 20:
            info["homologation"] = _ascii(d[16:20])
    v = raw.get("1A 87")
    long_vin = bool(v) and len(v) >= NNN_VIN_BYTES
    if long_vin and _ascii(v[0:11]).isalnum():
        info["vin"] = _ascii(v[0:11]) + _bcd(v[11:14])
    e = raw.get("1A 9A")
    if e and len(e) >= 6 and _ascii(e[0:3]).isalpha():
        info["part_number"] = _ascii(e[0:3]) + _bcd(e[3:6])
    pn = info.get("part_number", "")
    if pn[:3] in ("NNN", "MSB"):
        info["family"], info["family_from"] = pn[:3], "part number"
    elif long_vin:
        info["family"], info["family_from"] = "NNN", "VIN answer"
    elif d and v is not None:
        # Answered the VIN read, but not with the long answer: Ekaitza's sign of an early MSB.
        info["family"], info["family_from"] = "MSB", "VIN answer"
    else:
        info["family"] = None
    return info


class EcuInfo:
    def __init__(self):
        self.lock = threading.Lock()
        self.running, self.error, self.log = False, None, ""
        try:
            self.saved = json.loads(ECU_INFO_FILE.read_text())
        except (OSError, ValueError):
            self.saved = None

    def state(self):
        with self.lock:
            return {"running": self.running, "error": self.error, "log": self.log, "saved": self.saved}

    def start(self):
        cable = find_cable()
        if not cable:
            raise LaunchError("No USB cable found. Plug the KKL cable into the Pi and the vehicle, then try again.")
        cable_free_for_check()
        with self.lock:
            if self.running:
                return
            claim_cable("the ECU info read")
            self.running, self.error, self.log = True, None, ""
        threading.Thread(target=self._run, args=(cable,), daemon=True).start()

    def _openhood(self, exe, cable, logs):
        """The fallback. openhood refuses anything that isn't a read, but it connects once per
        request, and on the reference Defender the second connect straight after the first was refused (the
        ECU still had the session), so each one waits for a quiet line first. The long VIN answer
        means an NNN ECU, and Ekaitza only asks an NNN for its part number."""
        raw = {}
        for req in ("21 32", "1A 87", "1A 9A"):
            if req == "1A 9A" and len(raw.get("1A 87", b"")) < NNN_VIN_BYTES:
                break
            wait_for_quiet(QUIET_BEFORE_CONNECT)
            try:
                r = subprocess.run([exe, "request", "--profile", OPENHOOD_PROFILE, "--port", cable,
                                    "--adapter", "kkl", req], capture_output=True, text=True, timeout=60)
                out = (r.stdout + r.stderr).strip()
            except (OSError, subprocess.TimeoutExpired) as e:
                out = str(e)
            finally:
                line_used()
            m = ECU_ANSWER[req].search(out)
            if m:
                raw[req] = bytes.fromhex(m.group(1))
            elif req == "1A 87" and re.search(r"7F 1A", out, re.I):
                raw[req] = b""  # it answered "no": not an NNN, by Ekaitza's rule
            else:
                logs.append(f"--- openhood {req} ---\n" + "\n".join(out.splitlines()[-6:]))
                if req == "21 32" and ("connect" in out.lower() or "no answer" in out.lower()):
                    raise LaunchError("openhood couldn't connect.")
        return raw

    def _d2(self, cable, logs):
        """First choice: one session for all three reads. discovery2-diag clears any stale session
        and waits for a quiet line before it connects, which worked every time on the reference Defender."""
        try:
            r = subprocess.run([sys.executable, "-c", ECU_HELPER, cable], cwd=D2_DIR,
                               env={**os.environ, "PYTHONPATH": "src"}, capture_output=True, text=True, timeout=90)
            out = (r.stdout + r.stderr).strip()
        except (OSError, subprocess.TimeoutExpired) as e:
            out = str(e)
        finally:
            line_used()
        raw = {}
        for line in out.splitlines():
            if line.startswith("ANSWER "):
                parts = bytes.fromhex(line[7:])
                key = {0x61: "21", 0x5A: "1A"}.get(parts[0])
                if key and len(parts) > 1:
                    raw[f"{key} {parts[1]:02X}"] = parts[2:]
            elif line.startswith("REFUSED 1A 87"):
                raw["1A 87"] = b""
        if not raw:
            logs.append("--- discovery2-diag ---\n" + "\n".join(out.splitlines()[-8:]))
        return raw

    def _run(self, cable):
        logs, raw, via = [], {}, None
        try:
            MGR.stop()  # reading needs the cable to itself
            if (D2_DIR / "src" / "d2diag").exists():
                raw = self._d2(cable, logs)
                via = "discovery2-diag" if any(raw.values()) else None
            exe = openhood_exe()
            if not any(raw.values()) and exe:
                try:
                    raw = self._openhood(exe, cable, logs)
                    via = "openhood" if any(raw.values()) else None
                except LaunchError:
                    raw = {}
            if not any(raw.values()):
                raise LaunchError("The engine ECU didn't answer. Check the ignition is on (engine off) "
                                  "and the cable is plugged into the diagnostic socket.")
            saved = {"read_at": time.strftime("%Y-%m-%d %H:%M"), "via": via,
                     "info": decode_ecu_info(raw),
                     "raw": {k: v.hex(" ").upper() or "(refused)" for k, v in raw.items()}}
            tmp = ECU_INFO_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(saved, indent=2))
            tmp.replace(ECU_INFO_FILE)
            with self.lock:
                self.saved = saved
        except LaunchError as e:
            with self.lock:
                self.error, self.log = str(e), "\n\n".join(logs)
        except Exception as e:
            with self.lock:
                self.error, self.log = f"{type(e).__name__}: {e}", "\n\n".join(logs)
        finally:
            free_cable()
            with self.lock:
                self.running = False


ECU = EcuInfo()


# --- Engine fault codes ---------------------------------------------------------------------
# The Td5 keeps its faults as a 35-byte block, one bit a fault, read with 21 3B (not the standard
# fault services). The names come from discovery2-diag's list, Ekaitza's Td5 tool checked against
# the factory tool; a name ends in (Current) for a fault there now, or (Logged) for a stored one.
# Clearing is StartRoutine DD with 18 zero bytes, added on purpose: it's what the Dashboard sent
# on the reference Defender, three times, and the ECU answered 71 DD each time (raw logs in
# reference/; the engine was idling). It's allowed byte for byte and only in clear mode. Apart
# from that, both modes send exactly what ECU info sends: connect, the session and unlock every
# Td5 read needs, reads, keep-alive and disconnect.

ENGINE_FAULTS_HELPER = PORT_GUARD + r"""
import json, signal, sys, time
from d2diag.kline import KLine
from d2diag.kwp2000 import KWP2000, NegativeResponse
from d2diag.transport import SerialTransport
from d2diag.td5 import Td5

MODE = sys.argv[2]
CLEAR = bytes.fromhex("31dd") + bytes(18)
EXTRA = {"read": set(), "clear": {CLEAR}}[MODE]

def allowed(d):
    if not d:
        return False
    if d in EXTRA:
        return True
    sid = d[0]
    if sid in (0x81, 0x82, 0x3E, 0x1A, 0x21, 0x20):
        return True
    if sid == 0x10:
        return len(d) > 1 and d[1] == 0xA0          # the Td5's diagnostic session only
    if sid == 0x27:
        return len(d) > 1 and d[1] in (0x01, 0x02)  # unlock: ask for the seed, send the key
    return False

install_port_guard(allowed, 0x13)

def guard(fn):
    def wrapped(data, *a, **k):
        data = bytes(data)
        if not allowed(data):
            blocked.append(data[:4].hex(" "))
            raise Blocked("blocked a request: " + data[:6].hex(" "))
        return fn(data, *a, **k)
    return wrapped

try:
    from d2diag.td5.faults import decode_faults
except Exception:
    decode_faults = None   # the launcher still shows the set bits

def stop(*_):
    raise KeyboardInterrupt
signal.signal(signal.SIGTERM, stop)

def u16(kwp, lid):
    try:
        d = kwp.read_local_identifier(lid)
    except Blocked:
        raise
    except Exception:
        return None
    return d[0] << 8 | d[1] if len(d) >= 2 else None

def vitals(kwp):
    rpm, mv, coolant = u16(kwp, 0x09), u16(kwp, 0x10), u16(kwp, 0x1A)
    return {"rpm": rpm, "volts": None if mv is None else round(mv / 1000, 2),
            "coolant": None if coolant is None else round(coolant / 10 - 273.2, 1)}

def faults(kwp):
    raw = kwp.read_local_identifier(0x3B)[:35]
    names = None
    if decode_faults:
        try:
            names = decode_faults(raw)
        except Exception:
            names = None
    return {"raw": raw.hex(" "), "names": names}

def main(port):
    kline = KLine(SerialTransport(port, timeout=1.0))
    kline.request = guard(kline.request)
    kline.converse = guard(kline.converse)
    kwp = KWP2000(kline, tolerant=True)
    t = Td5(kwp)
    t.open()
    out = {"mode": MODE}
    try:
        try:
            t.establish(idle=5.0, attempts=3, progress=lambda m: print("progress:", m, flush=True))
        except Blocked:
            raise
        except Exception as e:
            out["error"] = f"No answer from the engine ECU ({type(e).__name__})."
            return out
        try:
            first = faults(kwp)
        except Blocked:
            raise
        except Exception as e:
            out["error"] = f"The engine ECU didn't send its fault codes ({type(e).__name__})."
            return out
        if MODE == "read":
            out["faults"] = first
            out["vitals"] = vitals(kwp)    # for the Quick check: reads only
            return out
        out["before"] = first
        print("progress: Clearing the engine fault codes", flush=True)
        try:
            kwp.request(CLEAR[0], CLEAR[1:])
            out["done"] = True
        except Blocked:
            raise
        except NegativeResponse as e:
            out["refused"] = str(e)       # the ECU answered "no": nothing was cleared
        except Exception as e:
            out["noreply"] = f"{type(e).__name__}: {e}"   # no clear answer: it may have cleared
        time.sleep(0.5)
        try:
            out["after"] = faults(kwp)
        except Blocked:
            raise
        except Exception as e:
            out["after_error"] = f"{type(e).__name__}"
        return out
    finally:
        t.release()

if __name__ == "__main__":
    try:
        result = main(sys.argv[1])
    except KeyboardInterrupt:
        result = {"mode": MODE, "stopped": True}
    except Blocked as e:
        result = {"mode": MODE, "error": str(e), "blocked": blocked}
    print("ENGINEFAULTS " + json.dumps(result), flush=True)
"""

_FAULT_STATUS = re.compile(r"\s*\((Current|Logged)(?: (Low|High))?\)$")
_UNNAMED_BIT = re.compile(r"byte(\d+)\.bit(\d)$")


def group_engine_faults(names, raw_hex=""):
    """discovery2-diag's fault names, sorted into faults there now, stored faults and set bits
    with no name. Without names (an older or newer discovery2-diag), every set bit is unnamed."""
    if names is None:
        raw = bytes.fromhex(raw_hex or "")
        names = [f"byte{i}.bit{b}" for i, x in enumerate(raw) for b in range(8) if x >> b & 1]
    out = {"current": [], "stored": [], "unnamed": []}
    for name in names:
        m = _UNNAMED_BIT.match(name)
        if m:
            out["unnamed"].append({"text": f"byte {m.group(1)}, bit {m.group(2)}"})
            continue
        m = _FAULT_STATUS.search(name)
        text = name[:m.start()] if m else name
        if m and m.group(2):
            text += f", signal {m.group(2).lower()}"
        kind = "aircon" if text.startswith("air conditioning") else ""
        out["current" if m and m.group(1) == "Current" else "stored"].append({"text": text, "kind": kind})
    return out


class EngineFaults:
    """Reads the engine ECU's fault codes, or clears them. One job at a time, on the cable lock."""

    def __init__(self):
        self.lock = threading.Lock()
        self.mode, self.running = None, False
        self.progress, self.result, self.error, self.log = [], None, None, ""
        self.started = 0.0
        self.saved = None   # the History report the last job went into

    def state(self):
        with self.lock:
            return {"mode": self.mode, "running": self.running, "progress": self.progress[-6:],
                    "elapsed": int(time.monotonic() - self.started) if self.running else None,
                    "result": self.result, "error": self.error, "log": self.log, "saved": self.saved}

    def start(self, mode):
        if mode not in ("read", "clear"):
            raise LaunchError("Unknown engine fault job.")
        if not (D2_DIR / "src" / "d2diag").exists():
            raise LaunchError("discovery2-diag isn't installed. Run td5-setup.sh on the Pi.")
        cable = find_cable()
        if not cable:
            raise LaunchError("No USB cable found. Plug the KKL cable into the Pi and the vehicle, then try again.")
        cable_free_for_check()
        with self.lock:
            if self.running:
                raise LaunchError("Already talking to the engine ECU. Wait for it to finish.")
            claim_cable({"read": "reading the engine fault codes",
                         "clear": "clearing the engine fault codes"}[mode])
            self.mode, self.running = mode, True
            self.progress, self.result, self.error, self.log, self.saved = [], None, None, "", None
            self.started = time.monotonic()
        threading.Thread(target=self._run, args=(cable, mode), daemon=True).start()

    def _run(self, cable, mode):
        lines = []
        try:
            MGR.stop()   # it needs the cable to itself
            proc = subprocess.Popen([sys.executable, "-c", ENGINE_FAULTS_HELPER, cable, mode], cwd=D2_DIR,
                                    env={**os.environ, "PYTHONPATH": "src"}, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            # Three wake-ups with quiet periods take under a minute; kill it if it hangs past this.
            watchdog = threading.Timer(120, proc.kill)
            watchdog.start()
            try:
                for line in proc.stdout:
                    line = line.rstrip()
                    lines.append(line)
                    if line.startswith("progress:"):
                        with self.lock:
                            self.progress.append(line.split(":", 1)[1].strip().replace("funktionell", "functional"))
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
            finally:
                watchdog.cancel()
                line_used()
            result = next((json.loads(l[13:]) for l in reversed(lines) if l.startswith("ENGINEFAULTS ")), None)
            for key in ("faults", "before", "after"):
                block = (result or {}).get(key)
                if block:
                    block.update(group_engine_faults(block.get("names"), block.get("raw")))
            with self.lock:
                if result is None:
                    self.error, self.log = "It stopped before it finished.", "\n".join(lines[-15:])
                else:
                    self.result = result
                    if result.get("error"):
                        self.error, self.log = result["error"], "\n".join(lines[-15:])
            saved = HISTORY.add("engine_" + mode, result)
            with self.lock:
                self.saved = saved
        except Exception as e:  # noqa: BLE001
            with self.lock:
                self.error, self.log = f"{type(e).__name__}: {e}", "\n".join(lines[-15:])
        finally:
            free_cable()
            with self.lock:
                self.running = False


ENGINE_FAULTS = EngineFaults()


# --- Test benches: engine output tests and ABS bleeds ---------------------------------------
# These are writes, added on purpose: the engine output tests and injector click, and the ABS power
# and modulator bleeds, but nothing to do with the immobiliser. Like a Nanocom, a bench
# connects once, then runs one test at a time when asked, so the ABS unit's long wake-up happens
# once, not once a wheel. Each write is allowed byte for byte, and only in its own bench. The bytes
# were captured from the factory tool by discovery2-diag (on a Discovery 2 Td5 and its Wabco unit)
# and aren't confirmed on a Defender yet.
#
# Engine ECU, and only with the engine stopped (21 09 must read 0 rpm right before each test):
#   30 A1 FF  fuel pump               30 A2 FF  engine warning lamp
#   30 B3 FF  glow plugs              30 B7 FF  rev counter sweep        30 BA FF  temp gauge sweep
#   31 C2 0n  injector n click, n 1 to 5 (the click test in Land Rover's injector bulletin)
#   Not added: A/C clutch and fan, EGR and wastegate (PWM, with parameters), and the immobiliser
#   routines, which are ruled out.
# ABS unit, and only with all four wheels still (21 43):
#   31 22 04 00 49 C4 + 8 x 00   power bleed start: runs the pump through the modulator
#   31 22 04 00 40 00 + 8 x 00   power bleed stop: always sent after a start, whatever happens
#   31 22 1n 00 C0 7D 00 BB + 6 x 00, n 1 to 4   modulator bleed, four steps 2.3 s apart, as the
#                                                factory tool does them
#   Not added: the wheel valve tests (31 22 10 to 13 with a valve mask), SLS and lamp routines.

# Shared by both bench helpers: commands come in on stdin, one a line, read without blocking.
BENCH_COMMON = r"""
import os, select

_inbox = [b""]

def next_command(timeout):
    if b"\n" not in _inbox[0]:
        ready, _, _ = select.select([0], [], [], timeout)
        if ready:
            chunk = os.read(0, 256)
            if not chunk:
                return "quit"          # the launcher has gone: end the session
            _inbox[0] += chunk
    if b"\n" in _inbox[0]:
        line, _inbox[0] = _inbox[0].split(b"\n", 1)
        return line.decode(errors="replace").strip()
    return None

def put_back(cmd):
    _inbox[0] = cmd.encode() + b"\n" + _inbox[0]
"""

ENGINE_BENCH_HELPER = PORT_GUARD + BENCH_COMMON + r"""
import json, signal, sys, time
from d2diag.kline import KLine
from d2diag.kwp2000 import KWP2000, NegativeResponse
from d2diag.transport import SerialTransport
from d2diag.td5 import Td5

H = bytes.fromhex
TESTS = {"fuel_pump": H("30a1ff"), "mil_lamp": H("30a2ff"), "glow_plugs": H("30b3ff"),
         "rev_counter": H("30b7ff"), "temp_gauge": H("30baff")}
TESTS.update({f"injector_{n}": H("31c2") + bytes([n]) for n in range(1, 6)})
WRITES = set(TESTS.values())
# How long to watch the battery after each test: a dip shows the output drew current.
WATCH = {"fuel_pump": 4.0, "mil_lamp": 3.0, "glow_plugs": 6.0, "rev_counter": 5.0, "temp_gauge": 5.0}
IDLE_LIMIT = 300   # seconds without a test before the bench lets go of the engine ECU

def allowed(d):
    if not d:
        return False
    if d in WRITES:
        return True
    sid = d[0]
    if sid in (0x81, 0x82, 0x3E, 0x1A, 0x21, 0x20):
        return True
    if sid == 0x10:
        return len(d) > 1 and d[1] == 0xA0          # the Td5's diagnostic session only
    if sid == 0x27:
        return len(d) > 1 and d[1] in (0x01, 0x02)  # unlock: ask for the seed, send the key
    return False

install_port_guard(allowed, 0x13)

def guard(fn):
    def wrapped(data, *a, **k):
        data = bytes(data)
        if not allowed(data):
            blocked.append(data[:4].hex(" "))
            raise Blocked("blocked a request: " + data[:6].hex(" "))
        return fn(data, *a, **k)
    return wrapped

def stop(*_):
    raise KeyboardInterrupt
signal.signal(signal.SIGTERM, stop)

def say(kind, obj):
    print(kind + " " + json.dumps(obj), flush=True)

def u16(kwp, lid):
    try:
        d = kwp.read_local_identifier(lid)
    except Blocked:
        raise
    except Exception:
        return None
    return d[0] << 8 | d[1] if len(d) >= 2 else None

def vitals(kwp):
    mv = u16(kwp, 0x10)
    return {"rpm": u16(kwp, 0x09), "volts": None if mv is None else round(mv / 1000, 2)}

def run_test(kwp, name):
    out = {"cmd": name, "before": vitals(kwp)}
    rpm = out["before"]["rpm"]
    if rpm is None:
        out["refused"] = "no rpm"       # can't tell that the engine is stopped, so nothing is sent
        return out
    if rpm > 0:
        out["refused"] = "running"
        return out
    say("BUSY", {"cmd": name})
    p = TESTS[name]
    try:
        out["answer"] = kwp.request(p[0], p[1:]).hex(" ")
        out["done"] = True
    except Blocked:
        raise
    except NegativeResponse as e:
        out["refused"] = str(e)           # the ECU said no: nothing happened
    except Exception as e:
        out["noreply"] = f"{type(e).__name__}: {e}"   # no clear answer: it may have run
    volts, end = [], time.monotonic() + WATCH.get(name, 1.5)
    while time.monotonic() < end:
        mv = u16(kwp, 0x10)
        if mv is not None:
            volts.append(round(mv / 1000, 2))
        time.sleep(0.2)
    out["volts"] = volts
    return out

def main(port):
    kline = KLine(SerialTransport(port, timeout=1.0))
    kline.request = guard(kline.request)
    kline.converse = guard(kline.converse)
    kwp = KWP2000(kline, tolerant=True)
    t = Td5(kwp)
    t.open()
    out = {}
    try:
        try:
            t.establish(idle=5.0, attempts=3, progress=lambda m: print("progress:", m, flush=True))
        except Blocked:
            raise
        except Exception as e:
            out["error"] = f"No answer from the engine ECU ({type(e).__name__})."
            return out
        say("READY", vitals(kwp))
        last, fails = time.monotonic(), 0
        while True:
            cmd = next_command(1.0)
            if cmd == "quit":
                return out
            if cmd in TESTS:
                say("RESULT", run_test(kwp, cmd))
                last = time.monotonic()
                continue
            if cmd:
                continue
            if time.monotonic() - last > IDLE_LIMIT:
                out["idle"] = True
                return out
            v = vitals(kwp)                # a read a second also keeps the session open
            fails = 0 if v["rpm"] is not None or v["volts"] is not None else fails + 1
            say("STATUS", v)
            if fails >= 3:
                out["error"] = "The engine ECU stopped answering."
                return out
    finally:
        t.release()

if __name__ == "__main__":
    try:
        result = main(sys.argv[1])
    except KeyboardInterrupt:
        result = {"stopped": True}
    except Blocked as e:
        result = {"error": str(e), "blocked": blocked}
    say("END", result)
"""

ABS_BENCH_HELPER = PORT_GUARD + BENCH_COMMON + r"""
import json, signal, sys, time
from d2diag.kline import KLine
from d2diag.kwp2000 import KWP2000, NegativeResponse
from d2diag.transport import SerialTransport
from d2diag.slabs import SLABS_ADDRESS, Slabs

H = bytes.fromhex
READS = {0x81, 0x82, 0x1A, 0x21, 0x3E, 0x20}
POWER_START = H("3122 0400 49c4") + bytes(8)
POWER_STOP = H("3122 0400 4000") + bytes(8)
MODULATOR = [H("3122") + bytes([sub]) + H("00c07d00bb") + bytes(6) for sub in (0x11, 0x12, 0x13, 0x14)]
WRITES = {POWER_START, POWER_STOP, *MODULATOR}
STANDSTILL = "7c 00 7c 00 7c 00 7c 00"   # 21 43 with the wheels still
POWER_MAX = 10.0    # seconds: the stop goes out by then if nobody presses Stop sooner
STEP_GAP = 2.3      # seconds between modulator bleed steps, the factory tool's cadence
IDLE_LIMIT = 300

def ok(payload):
    return bool(payload) and (payload[0] in READS or payload in WRITES)

install_port_guard(ok, SLABS_ADDRESS)

def guard(fn):
    def wrapped(data, *a, **k):
        data = bytes(data)
        if not ok(data):
            blocked.append(data[:4].hex(" "))
            raise Blocked("blocked a request: " + data[:6].hex(" "))
        return fn(data, *a, **k)
    return wrapped

def stop(*_):
    raise KeyboardInterrupt
signal.signal(signal.SIGTERM, stop)

def say(kind, obj):
    print(kind + " " + json.dumps(obj), flush=True)

def speeds(s):
    try:
        return s.read_data(0x43).hex(" ")
    except Blocked:
        raise
    except Exception:
        return None

def send(kwp, payload):
    out = {}
    try:
        out["answer"] = kwp.request(payload[0], payload[1:]).hex(" ")
        out["done"] = True
    except Blocked:
        raise
    except NegativeResponse as e:
        out["refused"] = str(e)           # the unit said no: nothing happened
    except Exception as e:
        out["noreply"] = f"{type(e).__name__}: {e}"   # no clear answer: it may have happened
    return out

def power_bleed(s, kwp):
    out = {"cmd": "power_bleed", "speeds": speeds(s)}
    if out["speeds"] != STANDSTILL:
        out["refused"] = "standstill"
        return out
    say("BUSY", {"cmd": "power_bleed", "max": POWER_MAX})
    started, interrupted, t0 = False, False, time.monotonic()
    try:
        started = True                    # before the send: if it times out, the pump may be running
        out.update(send(kwp, POWER_START))
        if out.get("refused"):
            started = False
            return out
        beat = time.monotonic()
        while time.monotonic() - t0 < POWER_MAX:
            cmd = next_command(0.25)
            if cmd in ("power_stop", "quit"):
                out["stopped_by"] = "you"
                if cmd == "quit":
                    put_back("quit")
                break
            if time.monotonic() - beat >= 1.0:
                beat = time.monotonic()
                try:
                    s.tester_present()
                except Blocked:
                    raise
                except Exception:
                    pass
    except KeyboardInterrupt:
        interrupted = True
        out["stopped_by"] = "stop"
    finally:
        out["ran"] = round(time.monotonic() - t0, 1)
        if started:
            old = signal.signal(signal.SIGTERM, signal.SIG_IGN)   # nothing may cut the stop short
            try:
                out["stop"] = send(kwp, POWER_STOP)
            finally:
                signal.signal(signal.SIGTERM, old)
    if interrupted:
        say("RESULT", out)
        raise KeyboardInterrupt
    return out

def modulator_bleed(s, kwp):
    out = {"cmd": "modulator_bleed", "speeds": speeds(s), "steps": []}
    if out["speeds"] != STANDSTILL:
        out["refused"] = "standstill"
        return out
    say("BUSY", {"cmd": "modulator_bleed", "steps": len(MODULATOR)})
    for i, p in enumerate(MODULATOR, 1):
        step = send(kwp, p)
        out["steps"].append(step)
        say("STEP", {"cmd": "modulator_bleed", "step": i})
        if not step.get("done"):
            break                         # a step the unit refused or didn't answer ends it
        if i < len(MODULATOR):
            time.sleep(STEP_GAP)          # nothing is sent between steps, as the factory tool does
    out["done"] = len(out["steps"]) == len(MODULATOR) and all(x.get("done") for x in out["steps"])
    return out

def main(port):
    kline = KLine(SerialTransport(port, timeout=1.0), target=SLABS_ADDRESS)
    kline.request = guard(kline.request)
    kline.converse = guard(kline.converse)
    kwp = KWP2000(kline, tolerant=True)
    s = Slabs(kwp)
    s.open()
    out = {}
    try:
        try:
            s.establish(attempts=3, progress=lambda m: print("progress:", m, flush=True))
        except Blocked:
            raise
        except Exception as e:
            out["error"] = f"No answer from the ABS unit ({type(e).__name__})."
            return out
        sp = speeds(s)
        say("READY", {"speeds": sp, "still": sp == STANDSTILL})
        last, fails = time.monotonic(), 0
        while True:
            cmd = next_command(1.5)
            if cmd == "quit":
                return out
            if cmd in ("power_bleed", "modulator_bleed"):
                say("RESULT", (power_bleed if cmd == "power_bleed" else modulator_bleed)(s, kwp))
                last = time.monotonic()
                continue
            if cmd:
                continue                  # power_stop with nothing running: nothing to do
            if time.monotonic() - last > IDLE_LIMIT:
                out["idle"] = True
                return out
            sp = speeds(s)                # a read every 1.5 s also keeps the session open
            fails = 0 if sp else fails + 1
            say("STATUS", {"speeds": sp, "still": sp == STANDSTILL})
            if fails >= 3:
                out["error"] = "The ABS unit stopped answering."
                return out
    finally:
        s.release()   # ends the session, so the unit takes its pump and valves back

if __name__ == "__main__":
    try:
        result = main(sys.argv[1])
    except KeyboardInterrupt:
        result = {"stopped": True}
    except Blocked as e:
        result = {"error": str(e), "blocked": blocked}
    say("END", result)
"""


class Bench:
    """A held connection for tests that switch things on, one unit at a time, like a Nanocom:
    connect once, then run one test at a time when asked. The helper owns the session and takes
    commands on stdin. It lets go when asked, when nobody has looked at the screen for 20 s, or
    after five minutes without a test."""

    def __init__(self, what, helper, commands, stop_commands=()):
        self.what, self.helper = what, helper
        self.commands, self.stop_commands = commands, set(stop_commands)
        self.lock = threading.Lock()
        self.proc, self.running, self.ready, self.busy, self.step = None, False, False, None, None
        self.progress, self.status, self.results = [], None, []
        self.error, self.log, self.end = None, "", None
        self.started = self.seen_at = 0.0

    def state(self):
        with self.lock:
            self.seen_at = time.monotonic()
            return {"running": self.running, "ready": self.ready, "busy": self.busy, "step": self.step,
                    "progress": self.progress[-6:], "status": self.status, "results": self.results[-12:],
                    "elapsed": int(time.monotonic() - self.started) if self.running else None,
                    "error": self.error, "log": self.log, "end": self.end}

    def start(self):
        if not (D2_DIR / "src" / "d2diag").exists():
            raise LaunchError("discovery2-diag isn't installed. Run td5-setup.sh on the Pi.")
        cable = find_cable()
        if not cable:
            raise LaunchError("No USB cable found. Plug the KKL cable into the Pi and the vehicle, then try again.")
        with self.lock:
            if self.running:
                return                      # already connected, or connecting
        cable_free_for_check()
        with self.lock:
            if self.running:
                return
            claim_cable(self.what)
            self.running, self.ready, self.busy, self.step = True, False, None, None
            self.progress, self.status, self.results = [], None, []
            self.error, self.log, self.end = None, "", None
            self.started = self.seen_at = time.monotonic()
        threading.Thread(target=self._run, args=(cable,), daemon=True).start()

    def run(self, cmd):
        if cmd not in self.commands and cmd not in self.stop_commands:
            raise LaunchError("Unknown test.")
        with self.lock:
            if not self.ready or not self.proc:
                raise LaunchError("Not connected yet. Wait for it to connect.")
            if self.busy and cmd not in self.stop_commands:
                raise LaunchError("A test is still running. Wait for it to finish.")
            p = self.proc
            if cmd not in self.stop_commands:
                self.busy, self.step = cmd, None      # until its result comes back
        try:
            p.stdin.write(cmd + "\n")
            p.stdin.flush()
        except (OSError, ValueError):
            with self.lock:
                self.busy = None
            raise LaunchError("The connection has closed. Connect again.")

    def stop(self):
        with self.lock:
            p = self.proc
        if not p or p.poll() is not None:
            return
        try:
            p.stdin.write("quit\n")
            p.stdin.flush()
        except (OSError, ValueError):
            pass

        def make_sure():
            try:
                p.wait(12)        # a power bleed sends its stop first
            except subprocess.TimeoutExpired:
                p.terminate()
                try:
                    p.wait(10)
                except subprocess.TimeoutExpired:
                    p.kill()
        threading.Thread(target=make_sure, daemon=True).start()

    def yield_cable(self):
        """Before another job takes the cable: let go if idle, but never cut a test short."""
        with self.lock:
            running, busy = self.running, self.busy
        if not running:
            return
        if busy:
            raise LaunchError(f"A test is running on {self.what}. Wait for it to finish.")
        self.stop()
        for _ in range(150):
            if not self.running:
                return
            time.sleep(0.1)

    def _take(self, line):
        kind, _, rest = line.partition(" ")
        if line.startswith("progress:"):
            with self.lock:
                self.progress.append(line.split(":", 1)[1].strip().replace("funktionell", "functional"))
            return
        if kind not in ("READY", "STATUS", "BUSY", "STEP", "RESULT", "END"):
            return
        try:
            data = json.loads(rest)
        except ValueError:
            return
        with self.lock:
            if kind in ("READY", "STATUS"):
                self.status = data
                self.ready = True
            elif kind == "BUSY":
                self.busy = data.get("cmd")
            elif kind == "STEP":
                self.step = data.get("step")
            elif kind == "RESULT":
                data["t"] = int(time.monotonic() - self.started)
                self.results.append(data)
                self.busy, self.step = None, None
            elif kind == "END":
                self.end = data

    def _run(self, cable):
        lines = []
        try:
            MGR.stop()   # it needs the cable to itself
            proc = subprocess.Popen([sys.executable, "-c", self.helper, cable], cwd=D2_DIR,
                                    env={**os.environ, "PYTHONPATH": "src"}, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
            with self.lock:
                self.proc = proc
            watchdog = threading.Timer(45 * 60, proc.terminate)   # never hold the cable for ever
            watchdog.start()

            def idle_stop():   # let go when nobody is looking at the screen, unless a test is running
                while proc.poll() is None:
                    time.sleep(2)
                    with self.lock:
                        idle = not self.busy and time.monotonic() - self.seen_at > 20
                    if idle:
                        self.stop()
                        return
            threading.Thread(target=idle_stop, daemon=True).start()
            try:
                for line in proc.stdout:
                    line = line.rstrip()
                    lines.append(line)
                    del lines[:-200]
                    self._take(line)
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
            finally:
                watchdog.cancel()
                line_used()
            with self.lock:
                if self.end is None:
                    self.error, self.log = "It stopped before it finished.", "\n".join(lines[-15:])
                elif self.end.get("error"):
                    self.error, self.log = self.end["error"], "\n".join(lines[-15:])
        except Exception as e:  # noqa: BLE001
            with self.lock:
                self.error, self.log = f"{type(e).__name__}: {e}", "\n".join(lines[-15:])
        finally:
            free_cable()   # before running goes False, so a waiting yield_cable finds it free
            with self.lock:
                self.running, self.ready, self.busy, self.step, self.proc = False, False, None, None, None


ENGINE_TESTS = {"fuel_pump": "Fuel pump", "mil_lamp": "Engine warning lamp", "glow_plugs": "Glow plugs",
                "rev_counter": "Rev counter", "temp_gauge": "Temp gauge",
                **{f"injector_{n}": f"Injector {n}" for n in range(1, 6)}}
BENCHES = {
    "engine": Bench("the engine output tests", ENGINE_BENCH_HELPER, ENGINE_TESTS),
    "abs": Bench("the ABS bleed", ABS_BENCH_HELPER, {"power_bleed": "Power bleed",
                                                     "modulator_bleed": "Modulator bleed"},
                 stop_commands=("power_stop",)),
}


# --- Fault history: every finished fault read and clear, kept as a report -------------------
# The fault codes are kept as reports (PDF on request, with the reg), and the logs can be cleared
# so they don't fill the SD card. Every engine or ABS read and clear that got an answer is saved.
# Jobs less than REPORT_GAP apart go in one report, so a Quick check and the clear after it are
# one sheet. A report is a JSON file in ~/td5-logs/history. Its PDF is made when asked, by the
# Pi's own Chromium running headless, and can be copied to a USB stick. Nothing here touches the
# cable or either ECU.

HISTORY_DIR = LOG_DIR / "history"
VEHICLE_FILE = APP_DIR / "vehicle.json"
# The vehicle the launcher is fitted to. The model and what's fitted change the hints, the wording,
# which faults count and which output tests show, never what's sent to either ECU.
MODELS = {"defender": "Defender Td5", "discovery2": "Discovery 2 Td5"}
# Fitted or not, under Your vehicle: True, False, or None until set.
FITTED = {"aircon": "Air con", "revcounter": "The rev counter"}


# The name openhood keeps its test history under, for each model.
OPENHOOD_CAR = {"defender": "Defender", "discovery2": "Discovery 2"}


def model_name(v):
    return MODELS.get((v or {}).get("model"), "Td5")


REPORT_GAP = 15 * 60
REPORT_ID = re.compile(r"^\d{8}-\d{6}(?:-\d{1,3})?$")
KEEP_JOB = {"engine_read": lambda r: "faults" in r, "engine_clear": lambda r: "before" in r,
            "abs_read": lambda r: bool(r.get("answered")), "abs_clear": lambda r: "before" in r}
DROP_KEYS = ("switch_blocks", "c1", "blocked", "log")
USB_FSTYPES = {"vfat", "exfat", "ntfs", "ntfs3", "ext2", "ext3", "ext4"}
USB_FOLDER = "td5-reports"


def clean_reg(text):
    reg = " ".join(str(text or "").upper().split())
    if len(reg) > 10 or not re.fullmatch(r"[A-Z0-9 ]*", reg):
        raise LaunchError("A reg is up to 10 letters, numbers and spaces.")
    return reg


def clean_mileage(value):
    text = str(value if value is not None else "").replace(",", "").strip()
    if not text:
        return None
    if not text.isdigit() or len(text) > 7:
        raise LaunchError("Mileage is a whole number, up to 7 digits.")
    return int(text)


def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(json.dumps(obj, indent=1))
    tmp.replace(path)


def _counted(items):
    """The faults that count. Without air con fitted, the engine ECU always reports the air con fan
    and clutch drives as open loads, so they're left out then, and only then."""
    skip = HISTORY.vehicle()["aircon"] is False
    return [f for f in items or [] if not (skip and f.get("kind") == "aircon")]


def engine_after(job):
    """The engine fault block a job ended with: the read, or the read after a clear."""
    r = job.get("result") or {}
    return r.get("faults") if job["kind"] == "engine_read" else r.get("after")


def abs_after(job):
    """(current, stored) fault lists a job ended with; None for a list that didn't come back."""
    r = job.get("result") or {}
    if job["kind"] == "abs_read":
        return tuple(None if not r.get(k) or "error" in r[k] else r[k].get("faults") or []
                     for k in ("current", "logged"))
    a = r.get("after") or {}
    return tuple(None if a.get(k) is None else a.get(k + "_faults") or [] for k in ("current", "logged"))


def report_summary(rep):
    """What the History list shows for a report: the state each unit was left in."""
    out = {k: rep.get(k) for k in ("id", "started", "updated", "reg", "mileage")}
    out["clock_ok"] = all(j.get("clock_ok") for j in rep.get("jobs", []))
    out["jobs"] = [j["kind"] for j in rep.get("jobs", [])]
    out["engine"] = out["abs"] = None
    for job in rep.get("jobs", []):
        if job["kind"].startswith("engine"):
            b = engine_after(job)
            if b:
                out["engine"] = {"current": len(_counted(b.get("current"))), "stored": len(_counted(b.get("stored")))}
        else:
            cur, sto = abs_after(job)
            if cur is not None or sto is not None:
                out["abs"] = {"current": len(cur or []), "stored": len(sto or [])}
    out["pdf"] = (HISTORY_DIR / f"{rep['id']}.pdf").exists()
    return out


# The report page: the same file shows in the History screen and prints to the PDF.
REPORT_CSS = """
  @page { size:A4; margin:15mm 16mm 16mm; }
  * { box-sizing:border-box; }
  body { margin:0; color:#1f2c24; background:#fff; font:10.5pt/1.4 "Fira Sans", "DejaVu Sans", sans-serif; }
  @media screen { body { padding:14px 16px 24px; font-size:15px; user-select:none; -webkit-user-select:none; } }
  .head { display:flex; justify-content:space-between; align-items:flex-start; gap:16px;
          border-bottom:3px solid #2d3e33; padding-bottom:8px; margin-bottom:10px; }
  h1 { margin:0; font-size:1.7em; font-weight:800; line-height:1.1; }
  .sub { margin:2px 0 0; color:#56615a; }
  .reg { border:2px solid #1f2c24; border-radius:6px; padding:4px 10px; background:#f7d117;
         font-size:1.5em; font-weight:800; letter-spacing:.04em; white-space:nowrap; }
  .reg.none { background:#fff; color:#56615a; font-size:1em; font-weight:500; letter-spacing:0; }
  table.facts { border-collapse:collapse; margin:0 0 6px; }
  .facts th { text-align:left; padding:2px 14px 2px 0; color:#56615a; font-weight:600; vertical-align:top; white-space:nowrap; }
  .facts td { padding:2px 0; }
  .warn { color:#8a4b00; }
  section { break-inside:avoid; border-top:1px solid #b5beb4; padding-top:6px; margin-top:12px; }
  h2 { margin:0 0 4px; font-size:1.15em; font-weight:800; }
  h2 .at { color:#56615a; font-weight:600; margin-right:8px; }
  h3 { margin:6px 0 2px; font-size:.95em; font-weight:700; color:#56615a; }
  ul { margin:0; padding-left:1.2em; }
  li { margin:1px 0; }
  .code { display:inline-block; min-width:3.6em; font-weight:700; }
  p { margin:3px 0; }
  .lead { font-weight:700; }
  .fine { color:#56615a; font-size:.9em; }
  .cols { display:grid; grid-template-columns:1fr 1fr; gap:14px; }
  .foot { margin-top:18px; border-top:1px solid #b5beb4; padding-top:5px; color:#56615a; font-size:.85em; }
"""


def _when(t, fmt):
    return time.strftime(fmt, time.localtime(t))


def _fault_items(items, with_code):
    if items is None:
        return "<p>Didn't come back.</p>"
    if not items:
        return "<p>None.</p>"
    if with_code:
        rows = (f'<li><span class="code">{html.escape(f.get("code", ""))}</span>{html.escape(f.get("text", ""))}</li>' for f in items)
    else:
        rows = (f"<li>{html.escape(f.get('text', ''))}</li>" for f in items)
    return "<ul>" + "".join(rows) + "</ul>"


def _engine_lists(b, label=""):
    if not b:
        return "<p>Didn't come back.</p>"
    cur, sto = b.get("current") or [], b.get("stored") or []
    out = (f'<div class="cols"><div><h3>{label}Current faults</h3>{_fault_items(_counted(cur), False)}</div>'
           f'<div><h3>{label}Stored faults</h3>{_fault_items(_counted(sto), False)}</div></div>')
    ac = sorted({f["text"] for f in cur + sto if f.get("kind") == "aircon"})
    if ac and HISTORY.vehicle()["aircon"] is False:
        out += (f'<p class="fine">Also set: {html.escape(", ".join(ac))}. Normal with no air con fitted, '
                "so they don't count.</p>")
    if b.get("unnamed"):
        out += f'<p class="fine">Set bits with no name: {html.escape("; ".join(f["text"] for f in b["unnamed"]))}.</p>'
    return out


def _abs_lists(cur, sto, label=""):
    return (f'<div class="cols"><div><h3>{label}Current faults</h3>{_fault_items(cur, True)}</div>'
            f'<div><h3>{label}Stored faults</h3>{_fault_items(sto, True)}</div></div>')


def _vitals(v):
    if not v:
        return ""
    bits = []
    if v.get("volts") is not None:
        bits.append(f"Battery {v['volts']:.1f} V, " + ("engine running" if (v.get("rpm") or 0) > 400 else "engine off"))
    if v.get("coolant") is not None:
        bits.append(f"coolant {round(v['coolant'])}°C")
    return f"<p>{html.escape(', '.join(bits))}.</p>" if bits else ""


def _clear_outcome(r, unit):
    if r.get("refused"):
        return f"The {unit} refused the clear. Nothing was changed."
    if r.get("noreply"):
        return f"No reply from the {unit} to the clear, so it may or may not have cleared."
    if r.get("done"):
        return f"The {unit} cleared its fault codes."
    return "It stopped before the clear."


def _job_html(job):
    kind, r = job["kind"], job.get("result") or {}
    title = {"engine_read": "Engine ECU, fault codes read", "engine_clear": "Engine ECU, fault codes cleared",
             "abs_read": "ABS, fault codes read", "abs_clear": "ABS, fault codes cleared"}[kind]
    out = f'<section><h2><span class="at">{_when(job["at"], "%H:%M")}</span>{title}</h2>'
    if kind == "engine_read":
        out += _engine_lists(r.get("faults")) + _vitals(r.get("vitals"))
    elif kind == "engine_clear":
        out += f'<p class="lead">{html.escape(_clear_outcome(r, "engine ECU"))}</p>'
        out += _engine_lists(r.get("before"), "Before: ")
        out += _engine_lists(r.get("after"), "After: ") if r.get("after") else "<p>The read after the clear didn't come back.</p>"
    elif kind == "abs_read":
        out += _abs_lists(*abs_after(job))
    else:
        b = r.get("before") or {}
        out += f'<p class="lead">{html.escape(_clear_outcome(r, "ABS unit"))}</p>'
        out += _abs_lists(*(None if b.get(k) is None else b.get(k + "_faults") or [] for k in ("current", "logged")), "Before: ")
        out += _abs_lists(*abs_after(job), "After: ")
    return out + "</section>"


def report_html(rep):
    jobs = rep.get("jobs") or []
    start, end = rep.get("started") or 0, rep.get("updated") or rep.get("started") or 0
    day = _when(start, "%a %d %b %Y, %H:%M") + ("" if _when(end, "%H:%M") == _when(start, "%H:%M") else _when(end, " to %H:%M"))
    if not all(j.get("clock_ok") for j in jobs):
        day = (html.escape(day) + ' <span class="warn">(not confirmed: the Pi had no internet to set its clock, '
               "so the date and time may be wrong)</span>")
    else:
        day = html.escape(day)
    reg = rep.get("reg") or ""
    facts = [("Date", day)]
    if rep.get("mileage") is not None:
        facts.append(("Mileage", f"{rep['mileage']:,} miles"))
    ecu = rep.get("ecu") or {}
    names = ", ".join(x for x in (ecu.get("part_number"), ecu.get("family") and f"{ecu['family']} ECU") if x)
    tunes = ", ".join(f"{k} {ecu[v]}" for k, v in (("config tune", "config_tune"), ("fuel tune", "fuel_tune")) if ecu.get(v))
    if names or tunes:
        facts.append(("Engine ECU", html.escape(", ".join(x for x in (names, tunes) if x))))
    if ecu.get("vin"):
        facts.append(("VIN", html.escape(ecu["vin"])))
    rows = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in facts)
    reg_html = f'<div class="reg">{html.escape(reg)}</div>' if reg else '<div class="reg none">No reg entered</div>'
    body = (f'<div class="head"><div><h1>Fault report</h1><p class="sub">Land Rover {html.escape(model_name(HISTORY.vehicle()))}</p></div>{reg_html}</div>'
            f'<table class="facts">{rows}</table>' + "".join(_job_html(j) for j in jobs) +
            '<p class="foot">Saved by the Td5 launcher. Fault codes are as the engine ECU and ABS unit reported '
            "them.</p>")
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Fault report {html.escape(rep["id"])}'
            f"</title><style>{font_css()}{REPORT_CSS}</style></head><body>{body}</body></html>")


def chromium_bin():
    for exe in (os.environ.get("TD5_CHROMIUM_BIN"), shutil.which("chromium"), shutil.which("chromium-browser")):
        if exe:
            return exe
    return None


def print_pdf(page_html, out_path):
    """Print a page to a PDF with headless Chromium, in its own profile so the screen's browser
    isn't disturbed. Raises LaunchError if it can't."""
    exe = chromium_bin()
    if not exe:
        raise LaunchError("Chromium isn't installed, so a PDF can't be made.")
    with tempfile.TemporaryDirectory(prefix="td5-pdf-") as tmp:
        src, pdf = Path(tmp, "report.html"), Path(tmp, "report.pdf")
        src.write_text(page_html)
        argv = [exe, "--headless", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                "--disable-extensions", "--disable-sync", f"--user-data-dir={tmp}/profile",
                "--no-pdf-header-footer", "--print-to-pdf-no-header", f"--print-to-pdf={pdf}", src.as_uri()]
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            argv.insert(1, "--no-sandbox")   # Chromium won't run as root without it (only in tests)
        _, out = run(argv, timeout=120)
        if not pdf.exists() or pdf.stat().st_size < 200:
            raise LaunchError("Chromium didn't make the PDF.", out[-2000:])
        part = out_path.with_name(out_path.name + ".part")
        shutil.copyfile(pdf, part)
        part.replace(out_path)


def usb_sticks():
    """Partitions on USB drives the Pi could write a report to, never the disk it runs from."""
    code, out = run(["lsblk", "-J", "-o", "NAME,PATH,TRAN,TYPE,FSTYPE,LABEL,SIZE,MOUNTPOINT"], timeout=10)
    if code:
        return []
    try:
        disks = json.loads(out).get("blockdevices") or []
    except ValueError:
        return []
    found = []
    for disk in disks:
        if disk.get("tran") != "usb":
            continue
        parts = [disk] + list(disk.get("children") or [])
        if any((p.get("mountpoint") or "") in ("/", "[SWAP]") or (p.get("mountpoint") or "").startswith("/boot")
               for p in parts):
            continue   # the Pi booted from this one
        found += [p for p in parts if p.get("fstype") in USB_FSTYPES and p.get("path")]
    return found


def copy_to_usb(files):
    """Copy [(source, name on the stick)] into td5-reports on the first USB stick. Mounts it if
    it isn't, and unmounts it again after. Returns the message to show."""
    sticks = usb_sticks()
    if not sticks:
        raise LaunchError("No USB stick found. Plug one into the Pi and try again.")
    stick = sticks[0]
    where, mounted = stick.get("mountpoint"), False
    if not where:
        code, out = run(["udisksctl", "mount", "-b", stick["path"], "--no-user-interaction"], timeout=30)
        m = re.search(r" at (/\S.*?)\.?\s*$", out.strip())
        if code or not m:
            raise LaunchError("Couldn't open the USB stick.", out)
        where, mounted = m.group(1), True
    name = stick.get("label") or stick.get("name") or "the USB stick"
    try:
        dest = Path(where) / USB_FOLDER
        dest.mkdir(exist_ok=True)
        for src, as_name in files:
            shutil.copyfile(src, dest / as_name)
        os.sync()
    except OSError as e:
        raise LaunchError(f"Couldn't write to {name}: {e.strerror or e}.")
    finally:
        if mounted:
            run(["udisksctl", "unmount", "-b", stick["path"], "--no-user-interaction"], timeout=30)
    what = files[0][1] if len(files) == 1 else f"{len(files)} files"
    return f"Copied {what} to {name}, in the {USB_FOLDER} folder. You can take the stick out."


def _files(folder, pattern="*"):
    try:
        return [p for p in folder.glob(pattern) if p.is_file() and not p.is_symlink()]
    except OSError:
        return []


def _size(files):
    total = 0
    for f in files:
        try:
            total += f.stat().st_size
        except OSError:
            pass
    return total


class History:
    def __init__(self):
        self.lock = threading.RLock()
        self.busy = threading.Lock()   # one PDF or USB copy at a time

    # --- the vehicle ---
    def vehicle(self):
        """The reg, the model (None until chosen), and whether air con and a rev counter are fitted
        (None until set)."""
        try:
            v = json.loads(VEHICLE_FILE.read_text())
        except (OSError, ValueError):
            v = {}
        v = v if isinstance(v, dict) else {}
        return {"reg": v.get("reg") or "", "model": v.get("model") if v.get("model") in MODELS else None,
                **{k: v[k] if isinstance(v.get(k), bool) else None for k in FITTED}}

    def set_vehicle(self, data):
        """Change any of the reg, the model, air con and the rev counter, leaving the others as they are."""
        with self.lock:
            v = self.vehicle()
            if "model" in data:
                if not isinstance(data["model"], str) or data["model"] not in MODELS:
                    raise LaunchError("Choose a Defender Td5 or a Discovery 2 Td5.")
                v["model"] = data["model"]
            for k, what in FITTED.items():
                if k in data:
                    if not isinstance(data[k], bool):
                        raise LaunchError(f"{what} is either fitted or not.")
                    v[k] = data[k]
            if "reg" in data:
                clean_reg(data["reg"])      # refuse a bad reg before saving anything
            write_json(VEHICLE_FILE, v)
            return self.set_reg(data["reg"]) if "reg" in data else v

    def set_reg(self, reg):
        """The reg: it goes on every new report, and on saved ones that have none yet."""
        with self.lock:
            v = {**self.vehicle(), "reg": clean_reg(reg)}
            write_json(VEHICLE_FILE, v)
            if v["reg"]:
                for rid in self._ids():
                    try:
                        rep = self.get(rid)
                    except LaunchError:
                        continue
                    if not rep.get("reg"):
                        rep["reg"] = v["reg"]
                        write_json(self._path(rid), rep)
                        (HISTORY_DIR / f"{rid}.pdf").unlink(missing_ok=True)
            return v

    # --- reports ---
    def _path(self, rid):
        if not isinstance(rid, str) or not REPORT_ID.match(rid):
            raise LaunchError("No such report.")
        return HISTORY_DIR / f"{rid}.json"

    def get(self, rid):
        try:
            rep = json.loads(self._path(rid).read_text())
        except (OSError, ValueError):
            raise LaunchError("That report has gone. It may have been deleted.")
        return rep

    def _ids(self):
        return sorted((p.stem for p in _files(HISTORY_DIR, "*.json") if REPORT_ID.match(p.stem)), reverse=True)

    def add(self, kind, result):
        """Save a finished fault job. Called from the job's thread, so it never raises; returns the
        report's id, or None if there was nothing worth saving."""
        try:
            if not result or not KEEP_JOB[kind](result):
                return None
            job = {"kind": kind, "at": time.time(), "clock_ok": clock_synced() is True,
                   "result": {k: v for k, v in result.items() if k not in DROP_KEYS}}
            ecu = (ECU.state().get("saved") or {}).get("info")
            with self.lock:
                ids = self._ids()
                rep = None
                if ids:
                    try:
                        last = self.get(ids[0])
                        if 0 <= job["at"] - (last.get("updated") or 0) < REPORT_GAP:
                            rep = last
                    except LaunchError:
                        pass
                if rep is None:
                    rid = _when(job["at"], "%Y%m%d-%H%M%S")
                    n = 2
                    while (HISTORY_DIR / f"{rid}.json").exists():
                        rid, n = f"{_when(job['at'], '%Y%m%d-%H%M%S')}-{n}", n + 1
                    rep = {"id": rid, "started": job["at"], "reg": self.vehicle()["reg"], "mileage": None, "jobs": []}
                rep["jobs"].append(job)
                rep["updated"] = job["at"]
                if ecu:
                    rep["ecu"] = ecu
                write_json(self._path(rep["id"]), rep)
                (HISTORY_DIR / f"{rep['id']}.pdf").unlink(missing_ok=True)   # out of date now
                return rep["id"]
        except Exception as e:  # noqa: BLE001
            print(f"td5-launcher: couldn't save the fault history: {type(e).__name__}: {e}", file=sys.stderr)
            return None

    def listing(self):
        reports = []
        for rid in self._ids():
            try:
                reports.append(report_summary(self.get(rid)))
            except LaunchError:
                pass
        return {"reports": reports, "vehicle": self.vehicle()}

    def update(self, rid, body):
        with self.lock:
            rep = self.get(rid)
            if "reg" in body:
                rep["reg"] = clean_reg(body["reg"])
            if "mileage" in body:
                rep["mileage"] = clean_mileage(body["mileage"])
            write_json(self._path(rid), rep)
            (HISTORY_DIR / f"{rid}.pdf").unlink(missing_ok=True)
            return report_summary(rep)

    def delete(self, rid):
        with self.lock:
            path = self._path(rid)
            path.unlink(missing_ok=True)
            (HISTORY_DIR / f"{rid}.pdf").unlink(missing_ok=True)

    # --- PDF and USB stick ---
    def _hold(self):
        if not self.busy.acquire(blocking=False):
            raise LaunchError("Still making the last PDF or copy. Wait for it to finish.")

    def _pdf_locked(self, rid):
        pdf = HISTORY_DIR / f"{rid}.pdf"
        rep = self.get(rid)
        if not pdf.exists():
            print_pdf(report_html(rep), pdf)
        return pdf, rep

    def pdf(self, rid):
        self._hold()
        try:
            pdf, _ = self._pdf_locked(rid)
            return {"file": str(pdf), "message": f"Saved the PDF on the Pi as {pdf}."}
        finally:
            self.busy.release()

    def to_usb(self, rid):
        self._hold()
        try:
            pdf, rep = self._pdf_locked(rid)
            tag = "".join(c for c in rep.get("reg") or "" if c.isalnum()) or "td5"
            name = f"{tag}-{_when(rep['started'], '%Y-%m-%d-%H%M')}.pdf"
            return {"message": copy_to_usb([(pdf, name)])}
        finally:
            self.busy.release()

    # --- storage: what the logs take up, and clearing them ---
    def _groups(self):
        rec = GAUGES.rec
        recording = {rec["path"], rec.get("diag") and rec["diag"]["path"]} if rec else set()
        drives = _files(LOG_DIR, "drive-*.csv") + _files(LOG_DIR, "drive-*-diagnostic.txt")
        return {
            "history": _files(HISTORY_DIR),
            "drives": [p for p in drives if p not in recording],
            "logs": _files(LOG_DIR, "*.log") + _files(LOG_DIR, "*.log.old") + _files(OLD_LOG_DIR),
            "d2logs": _files(D2_DIR / "logs"),
        }

    def storage(self):
        groups = self._groups()
        out = {k: {"count": len(v), "bytes": _size(v)} for k, v in groups.items()}
        out["history"]["count"] = len(self._ids())
        out["drives"]["count"] = sum(p.suffix == ".csv" for p in groups["drives"])
        out["drives"]["diagnostic"] = sum(p.suffix == ".txt" for p in groups["drives"])
        try:
            du = shutil.disk_usage(LOG_DIR if LOG_DIR.exists() else HOME)
            out["disk"] = {"free": du.free, "total": du.total}
        except OSError:
            out["disk"] = None
        out["recording"] = GAUGES.rec is not None
        d2 = MGR.status()
        out["d2_running"] = d2.get("tool") == "d2" and d2.get("state") in ("starting", "ready")
        return out

    def clear(self, group):
        groups = self._groups()
        if group not in groups:
            raise LaunchError("Unknown group.")
        if group == "d2logs":
            st = MGR.status()
            if st.get("tool") == "d2" and st.get("state") in ("starting", "ready"):
                raise LaunchError("The Dashboard is writing to these. Stop it first, then clear them.")
        with self.lock:
            for f in groups[group]:
                try:
                    if group == "logs" and f.parent == LOG_DIR and f.name.endswith(".log"):
                        open(f, "w").close()   # a running tool appends to it, so empty it, don't delete it
                    else:
                        f.unlink()
                except OSError:
                    pass
        return self.storage()

    def drives_to_usb(self):
        files = sorted(self._groups()["drives"])
        if not files:
            raise LaunchError("There are no recorded drives to copy.")
        self._hold()
        try:
            return {"message": copy_to_usb([(f, f.name) for f in files])}
        finally:
            self.busy.release()


HISTORY = History()


# --- HTTP -----------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "td5-launcher"

    def log_message(self, *args):
        pass

    def _host_ok(self):
        return self.headers.get("Host", "") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def _send(self, code, body, ctype):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj), "application/json")

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, "Forbidden", "text/plain")
        if self.path in ("/", "/index.html"):
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if self.path == "/api/status":
            return self._json(200, MGR.status())
        if self.path == "/api/health":
            return self._json(200, health())
        if self.path == "/api/update":
            return self._json(200, UPDATER.state())
        if self.path == "/api/selfupdate":
            return self._json(200, SELF_UPDATE.state())
        if self.path == "/api/hotspot":
            return self._json(200, hotspot_details() or {})
        if self.path == "/api/braketest":
            return self._json(200, BRAKE.state())
        if self.path == "/api/abscheck":
            return self._json(200, ABS.state())
        if self.path == "/api/gauges":
            return self._json(200, GAUGES.state())
        if self.path == "/api/ecuinfo":
            return self._json(200, ECU.state())
        if self.path == "/api/abstools":
            return self._json(200, ABS_TOOLS.state())
        if self.path.startswith("/api/bench/") and self.path.count("/") == 3:
            bench = BENCHES.get(self.path.rsplit("/", 1)[-1])
            if not bench:
                return self._json(404, {"error": "Unknown bench."})
            return self._json(200, bench.state())
        if self.path == "/api/enginefaults":
            return self._json(200, ENGINE_FAULTS.state())
        if self.path == "/api/history":
            return self._json(200, HISTORY.listing())
        if self.path == "/api/storage":
            return self._json(200, HISTORY.storage())
        m = re.fullmatch(r"/api/history/([0-9-]+)/report", self.path.split("?", 1)[0])   # ?v= is for the page
        if m:
            try:
                return self._send(200, report_html(HISTORY.get(m.group(1))), "text/html; charset=utf-8")
            except LaunchError as e:
                return self._send(404, f"<p>{html.escape(str(e))}</p>", "text/html; charset=utf-8")
        self._send(404, "Not found", "text/plain")

    def do_POST(self):
        # The custom header can't be sent cross-origin without a preflight we never
        # answer, so pages in the iframe (or anywhere else) can't drive these.
        if not self._host_ok() or self.headers.get("X-Launcher") != "1":
            return self._send(403, "Forbidden", "text/plain")
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(min(length, 4096)) if length else b""
        try:
            self.body = json.loads(raw) if raw.strip() else {}
        except ValueError:
            self.body = {}
        if not isinstance(self.body, dict):
            self.body = {}
        try:
            return self._post()
        except LaunchError as e:
            return self._json(409, {"error": str(e), "log": e.log})

    def _post(self):
        p = self.path
        if p.startswith("/api/start/"):
            tool = p.rsplit("/", 1)[-1]
            if tool not in TOOLS:
                return self._json(404, {"error": "Unknown tool."})
            ABS_TOOLS.yield_cable()
            for bench in BENCHES.values():
                bench.yield_cable()
            MGR.start(tool)
            return self._json(200, MGR.status())
        if p == "/api/stop":
            MGR.stop()
            return self._json(200, MGR.status())
        if p == "/api/update":
            UPDATER.start()
            return self._json(200, UPDATER.state())
        if p.startswith("/api/selfupdate/"):
            SELF_UPDATE.start(p.rsplit("/", 1)[-1])
            return self._json(200, SELF_UPDATE.state())
        if p.startswith("/api/braketest/read/"):
            return self._json(200, BRAKE.read(p.rsplit("/", 1)[-1]))
        if p == "/api/abscheck":
            ABS.start()
            return self._json(200, ABS.state())
        if p == "/api/braketest/reset":
            return self._json(200, BRAKE.reset())
        if p == "/api/brightness":
            return self._json(200, {"brightness": cycle_brightness()})
        if p in ("/api/hotspot/on", "/api/hotspot/off"):
            if not hotspot_details():
                raise LaunchError("The hotspot isn't set up yet. Run td5-setup.sh on the Pi.")
            action = "up" if p.endswith("/on") else "down"
            code, out = run(["nmcli", "connection", action, HOTSPOT_CON], timeout=30)
            if code:
                raise LaunchError(out or "NetworkManager refused.")
            return self._json(200, {"ok": True})
        if p == "/api/ecuinfo":
            ECU.start()
            return self._json(200, ECU.state())
        if p in ("/api/abstools/clear", "/api/abstools/pump", "/api/abstools/watch"):
            ABS_TOOLS.start(p.rsplit("/", 1)[1])
            return self._json(200, ABS_TOOLS.state())
        if p == "/api/abstools/stop":
            ABS_TOOLS.stop()
            return self._json(200, ABS_TOOLS.state())
        if p.startswith("/api/bench/"):
            parts = p.split("/")[3:]            # engine/connect, abs/run/power_bleed, ...
            bench = BENCHES.get(parts[0]) if parts else None
            if not bench or len(parts) < 2:
                return self._json(404, {"error": "Unknown bench."})
            if parts[1:] == ["connect"]:
                bench.start()
            elif parts[1:] == ["disconnect"]:
                bench.stop()
            elif len(parts) == 3 and parts[1] == "run":
                bench.run(parts[2])
            else:
                return self._json(404, {"error": "Unknown bench action."})
            return self._json(200, bench.state())
        if p in ("/api/enginefaults/read", "/api/enginefaults/clear"):
            ENGINE_FAULTS.start(p.rsplit("/", 1)[1])
            return self._json(200, ENGINE_FAULTS.state())
        if p == "/api/gauges/record/start":
            GAUGES.start_recording(diagnostic=self.body.get("diagnostic") is True)
            return self._json(200, GAUGES.state())
        if p == "/api/gauges/record/mark":
            return self._json(200, GAUGES.mark(self.body.get("label")))
        if p == "/api/gauges/record/stop":
            GAUGES.stop_recording()
            return self._json(200, GAUGES.state())
        if p == "/api/vehicle":
            return self._json(200, HISTORY.set_vehicle(self.body))
        m = re.fullmatch(r"/api/history/([0-9-]+)/(edit|delete|pdf|usb)", p)
        if m:
            rid, what = m.groups()
            if what == "edit":
                return self._json(200, HISTORY.update(rid, self.body))
            if what == "delete":
                HISTORY.delete(rid)
                return self._json(200, {"ok": True})
            return self._json(200, HISTORY.pdf(rid) if what == "pdf" else HISTORY.to_usb(rid))
        m = re.fullmatch(r"/api/storage/(history|drives|logs|d2logs)/clear", p)
        if m:
            return self._json(200, HISTORY.clear(m.group(1)))
        if p == "/api/storage/drives/usb":
            return self._json(200, HISTORY.drives_to_usb())
        if p == "/api/poweroff":
            GAUGES.stop_recording("The Pi was powered off.")
            MGR.stop()
            code, out = run(["systemctl", "poweroff"], timeout=15)
            if code:
                raise LaunchError(out or "Power off was refused.")
            return self._json(200, {"ok": True})
        self._send(404, "Not found", "text/plain")


PAGE_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Td5 tools</title>
<style>
/*FONTS*/
  /* Daylight palette taken from a Defender: bare aluminium panels, Bronze Green, and the dash's
     tell-tale lamps. Colour only ever means status; everything else stays alloy and bronze. */
  :root { color-scheme:light;
    --paper:#ffffff; --alloy:#e8ece7; --alloy-press:#d9dfd8; --rivet:#b5beb4;
    --bronze:#2d3e33; --bronze-press:#1f2c24; --muted:#56615a;
    --go:#1e8449; --go-wash:#dff1e5;
    --amber:#f0a020; --amber-ink:#8a4b00; --amber-wash:#fff0d6;
    --stop:#c62d22; --stop-wash:#fbe3e0; }
  * { box-sizing:border-box; }
  html, body { margin:0; height:100%; background:var(--paper); color:var(--bronze);
               font:16px/1.4 "Fira Sans", "DejaVu Sans", sans-serif; user-select:none; -webkit-user-select:none; }
  body { display:flex; flex-direction:column; }
  button { font:inherit; color:inherit; cursor:pointer; -webkit-tap-highlight-color:transparent; }
  button:disabled { opacity:.45; cursor:default; }
  :focus-visible { outline:3px solid var(--amber); outline-offset:2px; }
  code, pre { font-family:"DejaVu Sans Mono", "Liberation Mono", monospace; }
  [hidden] { display:none !important; }

  /* ---- header: screen switcher, status lamps, screen and power ---- */
  header { flex:0 0 auto; display:flex; align-items:center; gap:8px; padding:7px 10px;
           background:var(--alloy); border-bottom:4px solid var(--bronze); }
  .seg { flex:none; display:flex; border:2px solid var(--bronze); border-radius:10px; overflow:hidden;
         background:var(--paper); }
  .seg button { min-height:44px; padding:0 13px; border:0; border-left:2px solid var(--bronze);
                background:transparent; font-weight:700; white-space:nowrap; }
  .seg button:first-child { border-left:0; }
  .seg button[aria-pressed="true"], .seg button[aria-current="page"] { background:var(--bronze); color:#fff; }
  .seg button:active { background:var(--alloy-press); }
  /* Laid out right to left and wrapping, so lamps that don't fit drop out whole, least important first. */
  #chips { flex:1; min-width:0; height:40px; display:flex; flex-direction:row-reverse; flex-wrap:wrap;
           align-content:flex-start; align-items:center; gap:4px 2px; padding-top:2px; overflow:hidden; }
  .chip { flex:0 0 auto; display:inline-flex; align-items:center; gap:7px; height:36px; padding:0 9px;
          border:0; border-radius:18px; background:transparent; font-size:14px; font-weight:500;
          white-space:nowrap; max-width:190px; }
  button.chip { border:2px solid var(--rivet); background:var(--paper); }
  .chip span { overflow:hidden; text-overflow:ellipsis; }
  .chip::before { content:""; flex:0 0 10px; height:10px; border-radius:50%; background:var(--rivet); }
  .chip.ok::before { background:var(--go); box-shadow:0 0 0 3px var(--go-wash); }
  .chip.accent::before { background:var(--bronze); }
  .chip.amber { color:var(--amber-ink); font-weight:700; }
  .chip.amber::before { background:var(--amber); box-shadow:0 0 0 3px var(--amber-wash); }
  .chip.bad { color:#fff; background:var(--stop); border-color:var(--stop); font-weight:700; }
  .chip.bad::before { background:#fff; }
  .chip.bare { font-size:17px; font-weight:700; font-variant-numeric:tabular-nums; padding:0 6px; }
  .chip.bare::before { display:none; }
  .hbtn { flex:none; display:inline-flex; align-items:center; gap:7px; min-height:44px; padding:0 11px;
          border:2px solid var(--rivet); border-radius:10px; background:var(--paper); font-weight:700;
          white-space:nowrap; font-variant-numeric:tabular-nums; }
  .hbtn svg { flex:none; }
  .hbtn:active { background:var(--alloy-press); }
  #power { color:var(--stop); border-color:#e6a39d; }
  #power.armed { color:#fff; background:var(--stop); border-color:var(--stop); }

  /* ---- shared pieces ---- */
  main { flex:1; position:relative; min-height:0; }
  iframe { position:absolute; inset:0; width:100%; height:100%; border:0; background:#fff; }
  .panel { position:absolute; inset:0; overflow:auto; padding:14px 22px 16px; }
  h1 { margin:0; font-size:26px; font-weight:800; letter-spacing:-.01em; line-height:1.15; }
  .note { margin:0; color:var(--muted); font-size:15px; }
  .btn { min-height:48px; padding:0 18px; border:2px solid var(--rivet); border-radius:10px;
         background:var(--paper); font-weight:700; white-space:nowrap; }
  .btn:active { background:var(--alloy-press); }
  .btn.primary { background:var(--bronze); border-color:var(--bronze); color:#fff; }
  .btn.primary:active { background:var(--bronze-press); }
  .btn.quiet { border-color:transparent; background:transparent; color:var(--bronze);
               text-decoration:underline; text-decoration-thickness:2px; text-underline-offset:4px; }
  .row { display:flex; gap:10px; flex-wrap:wrap; justify-content:center; }
  pre { margin:0; max-height:220px; overflow:auto; text-align:left; background:var(--alloy);
        border-radius:8px; padding:10px 12px; font-size:12px; line-height:1.45; white-space:pre-wrap;
        user-select:text; -webkit-user-select:text; }

  /* Tell-tale lamps: off is alloy, lit is the status colour with a halo, like a lamp in the dash. */
  .lamp { display:grid; place-items:center; min-height:56px; padding:4px 8px; border-radius:8px;
          border:2px solid var(--rivet); background:var(--alloy); color:var(--muted);
          font-size:15px; font-weight:800; line-height:1.1; text-align:center; }
  .lamp.pass { background:var(--go); border-color:var(--go); color:#fff; box-shadow:0 0 0 5px var(--go-wash); }
  .lamp.check { background:var(--amber); border-color:var(--amber); color:var(--bronze); box-shadow:0 0 0 5px var(--amber-wash); }
  .lamp.fail { background:var(--stop); border-color:var(--stop); color:#fff; box-shadow:0 0 0 5px var(--stop-wash); }
  .lamp.sm { min-height:28px; padding:2px 10px; border-radius:6px; font-size:13px; box-shadow:none; }
  .busy { animation:blink 1.4s steps(1, end) infinite; }
  @keyframes blink { 50% { background:var(--alloy); border-color:var(--rivet); color:var(--muted); box-shadow:none; } }
  @media (prefers-reduced-motion: reduce) { .busy { animation:none; } }

  /* ---- home ---- */
  #chooser { display:flex; flex-direction:column; gap:12px; }
  .group { display:flex; flex-direction:column; gap:10px; min-height:0; }
  .group > h2 { margin:0; font-size:15px; font-weight:700; color:var(--muted); }
  .tile { position:relative; display:flex; flex-direction:column; align-items:flex-start; gap:4px;
          min-height:0; padding:14px 16px; border:2px solid var(--rivet); border-radius:12px;
          background:var(--alloy); text-align:left; }
  .tile:active { background:var(--alloy-press); border-color:var(--bronze); }
  .tile.running { border-color:var(--go); }
  .tile b { font-size:27px; font-weight:800; line-height:1.1; letter-spacing:-.01em; }
  .tile .sub { font-size:14px; font-weight:500; color:var(--muted); }
  .tile .desc { margin-top:10px; font-size:15px; }
  .tile .go { margin-top:auto; align-self:stretch; display:flex; align-items:center; justify-content:center;
              min-height:48px; border-radius:8px; background:var(--bronze); color:#fff; font-size:17px; font-weight:700; }
  .tile:active .go { background:var(--bronze-press); }
  .tile .lamp { position:absolute; top:12px; right:12px; }
  .tag { margin-top:8px; padding:2px 9px; border:2px solid currentColor; border-radius:6px;
         font-size:13px; font-weight:700; background:var(--paper); }
  .tag.ro { color:var(--go); }  .tag.rw { color:var(--amber-ink); }
  .home-foot { display:flex; align-items:center; gap:8px; padding-top:10px; border-top:2px solid var(--alloy); }
  .home-foot .note { flex:1; }

  /* ---- work screens: brake test and ABS check ---- */
  .work { display:flex; flex-direction:column; align-items:center; gap:10px; }
  .work > * { width:min(920px, 100%); }
  .panel-head { display:grid; grid-template-columns:1fr auto 1fr; align-items:center; gap:12px; }
  .panel-head > :last-child { justify-self:end; }
  .panel-head > :first-child { justify-self:start; }
  .pre { display:flex; flex-wrap:wrap; justify-content:center; gap:8px; margin:0; padding:0; list-style:none; }
  .pre li { display:inline-flex; align-items:center; gap:7px; padding:4px 12px; border-radius:16px;
            background:var(--alloy); font-size:14px; font-weight:500; }
  .pre li::before { content:""; width:7px; height:7px; border-radius:50%; background:var(--bronze); }
  .work > .note { text-align:center; }

  .steps { margin:0; padding:0; list-style:none; display:flex; flex-direction:column; gap:8px; }
  .step { display:grid; grid-template-columns:36px 1fr auto 104px; align-items:center; gap:14px;
          min-height:62px; padding:6px 8px 6px 12px; border:2px solid var(--rivet); border-radius:12px; }
  .step.done { background:var(--alloy); border-color:var(--alloy); }
  .step .n { width:32px; height:32px; border-radius:50%; display:grid; place-items:center;
             border:2px solid var(--bronze); font-weight:800; font-variant-numeric:tabular-nums; }
  .step.done .n { background:var(--bronze); color:#fff; }
  .step b { display:block; font-size:18px; font-weight:700; }
  .step small { display:block; color:var(--muted); font-size:14px; }
  .step .btn { min-height:46px; width:100%; padding:0 10px; }
  .readout { display:flex; flex-direction:column; align-items:flex-end; gap:3px; }
  .readout .pair { display:flex; gap:6px; }
  .readout small { font-size:12px; }
  .mini { display:inline-flex; align-items:center; gap:6px; height:28px; padding:0 10px; border-radius:6px;
          border:2px solid var(--rivet); background:var(--paper); font-size:13px; font-weight:700; color:var(--muted); }
  .mini::before { content:""; width:8px; height:8px; border-radius:50%; background:var(--rivet); }
  .mini.on { background:var(--bronze); border-color:var(--bronze); color:#fff; }
  .mini.on::before { background:#fff; }

  .verdict { display:grid; grid-template-columns:150px 1fr; align-items:start; gap:18px; padding:14px;
             border:2px solid var(--rivet); border-radius:12px; background:var(--paper); text-align:left; }
  .verdict .lamp { min-height:92px; font-size:24px; letter-spacing:-.01em; }
  .verdict .body { min-width:0; }
  .verdict .lead { margin:0 0 6px; font-size:17px; font-weight:500; }
  .verdict ul { margin:0; padding-left:20px; }
  .verdict li { margin:2px 0; }
  .verdict .fine { margin:8px 0 0; color:var(--muted); font-size:13px; }
  .verdict h3 { margin:10px 0 4px; font-size:15px; font-weight:700; color:var(--muted); }
  .verdict h3:first-child { margin-top:0; }
  .faults { list-style:none; margin:0; padding:0; }
  .faults li { display:flex; align-items:baseline; gap:10px; margin:3px 0; font-size:16px; }
  .faults .code { flex:none; min-width:58px; padding:1px 7px; border-radius:6px; background:var(--alloy);
                  font-weight:700; font-variant-numeric:tabular-nums; text-align:center; }
  .faults li.hl { font-weight:700; }
  .faults li.hl .code { background:var(--amber); }
  .hint { margin:8px 0 0; padding:6px 10px; border-left:4px solid var(--amber); background:var(--amber-wash);
          border-radius:0 8px 8px 0; font-size:14px; }
  /* ---- ABS tools ---- */
  .abs-actions { display:flex; align-items:center; gap:10px; }
  .abs-actions .note { flex:1; }
  .abs-actions .btn { min-height:44px; padding:0 14px; }
  .btn.danger { border-color:var(--stop); color:var(--stop); }
  .btn.danger.solid { background:var(--stop); color:#fff; }
  .confirm { display:grid; grid-template-columns:150px 1fr; gap:18px; padding:16px; border-radius:12px;
             border:2px solid var(--amber); background:var(--amber-wash); }
  .confirm.danger { border-color:var(--stop); background:var(--stop-wash); }
  .confirm ol { margin:0; padding-left:22px; font-size:16px; }
  .confirm li { margin:4px 0; }
  .confirm .fine { margin:10px 0 0; font-size:13px; color:var(--muted); }
  .live { display:grid; grid-template-columns:1.15fr 1fr; gap:12px; flex:1; min-height:0; }
  .card { border:2px solid var(--rivet); border-radius:12px; padding:10px 14px; min-width:0; }
  .card h3 { margin:0 0 6px; font-size:15px; color:var(--muted); }
  .card + .card { margin-top:0; }
  .wheels { display:grid; grid-template-columns:1fr 1fr; gap:8px; }
  .wheel { padding:4px 10px; border-radius:10px; background:var(--alloy); }
  .wheel small { display:block; color:var(--muted); font-size:13px; font-weight:500; }
  .wheel b { font-size:20px; font-variant-numeric:tabular-nums; }
  .wheel.warn { background:var(--amber); }
  .wheel .spin { display:flex; justify-content:space-between; gap:6px; font-size:13px; color:var(--muted); }
  .wheel .turned { color:var(--go); font-weight:700; }
  .wheel.turning { box-shadow:inset 0 0 0 2px var(--go); }
  .changes { list-style:none; margin:6px 0 0; padding:0; font-size:14px; }
  .changes li { display:flex; gap:8px; margin:2px 0; }
  .changes .at { color:var(--muted); font-variant-numeric:tabular-nums; min-width:38px; }
  .changes .came { color:var(--stop); font-weight:700; }
  .changes .went { color:var(--go); font-weight:700; }
  .kv { display:flex; justify-content:space-between; gap:10px; margin:4px 0; font-size:15px; }
  .kv b { font-variant-numeric:tabular-nums; }
  .bitsraw { font-family:ui-monospace, monospace; font-size:14px; }
  /* ---- fault codes ---- */
  .fc-grid { flex:1; min-height:0; display:grid; grid-template-columns:1fr 1fr; gap:12px; }
  .fc { display:flex; flex-direction:column; gap:8px; min-height:0; padding:12px 14px; }
  .fc-head { display:flex; align-items:center; justify-content:space-between; gap:10px; }
  .fc-head h2 { margin:0; font-size:20px; font-weight:800; }
  .fc-body { flex:1; min-height:0; overflow-y:auto; }
  .fc-body h3 { margin:8px 0 3px; font-size:14px; font-weight:700; color:var(--muted); }
  .fc-body h3:first-child { margin-top:0; }
  .fc-body .lead { margin:0 0 4px; font-size:16px; font-weight:500; }
  .fc-body p { margin:4px 0; }
  .fc-body .fine { margin:6px 0 0; font-size:13px; color:var(--muted); }
  .fc-body ol { margin:0; padding-left:20px; font-size:15px; }
  .fc-body ol li { margin:3px 0; }
  .fc-body.ask { padding:8px 10px; border-radius:10px; border:2px solid var(--amber); background:var(--amber-wash); }
  .faults.eng li { font-size:15px; margin:2px 0; }
  .faults.eng li::before { content:""; flex:none; width:8px; height:8px; margin-top:6px; border-radius:50%; background:var(--stop); align-self:flex-start; }
  .faults.eng li.stored::before { background:var(--amber); }
  .fc-actions { display:flex; gap:10px; }
  .fc-actions .btn { flex:1; min-height:46px; padding:0 12px; }
  .up-commits { margin:4px 0 0; padding:0; list-style:none; font-size:14px; }
  .up-commits li { display:grid; grid-template-columns:68px 52px 1fr; gap:6px; padding:2px 0; }
  .up-commits code, .up-ver code { font-size:13px; }
  .fc-body pre { max-height:150px; margin-top:6px; font-size:12px; }

  /* ---- history, storage and the keypad ---- */
  .head-btns { display:flex; gap:8px; }
  .hist { flex:1; min-height:0; display:grid; grid-template-columns:290px 1fr; gap:12px; }
  .hist-side { display:flex; flex-direction:column; gap:8px; min-height:0; }
  .hist-reg { display:flex; align-items:center; gap:10px; padding:6px 8px 6px 12px; border-radius:12px; background:var(--alloy); }
  .hist-reg small { display:block; font-size:13px; font-weight:700; color:var(--muted); }
  .hist-reg .btn { margin-left:auto; min-height:42px; padding:0 12px; }
  .plate { display:inline-block; padding:1px 8px; border:2px solid var(--bronze); border-radius:6px; background:#f7d117;
           font-size:18px; font-weight:800; letter-spacing:.04em; }
  .plate.none { background:var(--paper); color:var(--muted); font-size:15px; font-weight:600; letter-spacing:0; }
  .hist-list { flex:1; min-height:0; overflow-y:auto; margin:0; padding:0; list-style:none; display:flex; flex-direction:column; gap:6px; }
  .hist-item { width:100%; display:grid; grid-template-columns:10px 1fr; gap:10px; padding:7px 10px; text-align:left;
               border:2px solid var(--rivet); border-radius:10px; background:var(--paper); }
  .hist-item[aria-current="true"] { border-color:var(--bronze); background:var(--alloy); }
  .hist-item .dot { border-radius:4px; background:var(--rivet); }
  .hist-item .dot.fail { background:var(--stop); }  .hist-item .dot.check { background:var(--amber); }
  .hist-item .dot.pass { background:var(--go); }
  .hist-item b { display:block; font-size:15px; }
  .hist-item span span { display:block; font-size:13.5px; color:var(--muted); }
  .hist-item .warn { color:var(--amber-ink); }
  .hist-view { display:flex; flex-direction:column; gap:8px; min-height:0; padding:8px; }
  .hist-frame { position:relative; flex:1; min-height:0; border-radius:8px; overflow:hidden; background:#fff; }
  .hist-frame .note { padding:20px; text-align:center; }
  .hist-acts { display:flex; gap:8px; }
  .hist-acts .btn { flex:1; min-height:46px; padding:0 8px; }
  .hist-msg { min-height:21px; margin:0; font-size:14px; }
  .st-list { display:flex; flex-direction:column; gap:8px; }
  .st-row { display:grid; grid-template-columns:1fr 100px auto; align-items:center; gap:14px; padding:8px 12px 8px 16px;
            border:2px solid var(--rivet); border-radius:12px; }
  .st-row h2 { margin:0; font-size:18px; font-weight:800; }
  .st-row p { margin:2px 0 0; font-size:14px; color:var(--muted); }
  .st-row .size { font-size:18px; font-weight:800; text-align:right; font-variant-numeric:tabular-nums; }
  .st-row .acts { display:flex; gap:8px; }
  .st-row .btn { min-height:46px; padding:0 14px; }
  #st-disk, #st-msg { text-align:center; }
  .keypad { position:fixed; inset:0; z-index:50; display:grid; place-items:center; background:rgba(31, 44, 36, .55); }
  .kp-box { width:min(760px, 96vw); display:flex; flex-direction:column; gap:10px; padding:14px;
            border:3px solid var(--bronze); border-radius:14px; background:var(--paper); }
  .kp-head { display:flex; align-items:center; gap:14px; }
  .kp-head b { font-size:18px; }
  .kp-value { flex:1; min-height:52px; display:flex; align-items:center; padding:0 14px; border:2px solid var(--bronze);
              border-radius:8px; font-size:28px; font-weight:800; letter-spacing:.05em; }
  .kp-value.reg { background:#f7d117; }
  #kp-note { margin:-4px 0 0; font-size:14px; }
  #kp-note:empty { display:none; }
  .kp-keys { display:grid; grid-template-columns:repeat(10, 1fr); gap:6px; }
  .kp-keys.num { grid-template-columns:repeat(3, 1fr); width:340px; align-self:center; }
  .kp-keys button { min-height:54px; border:2px solid var(--rivet); border-radius:8px; background:var(--alloy); font-size:20px; font-weight:700; }
  .kp-keys button:active { background:var(--alloy-press); }
  .kp-keys .wide { grid-column:span 3; font-size:16px; }
  .kp-keys.num .wide { grid-column:span 2; font-size:20px; }
  .kp-keys .del { font-size:15px; }
  .rec-box { width:min(700px, 96vw); }
  .rec-opts { display:grid; grid-template-columns:1fr 1fr; gap:12px; }
  .rec-opt { display:flex; flex-direction:column; align-items:flex-start; gap:6px; padding:14px 16px; text-align:left;
             border:2px solid var(--rivet); border-radius:12px; background:var(--paper); }
  .rec-opt:active { background:var(--alloy-press); }
  .rec-opt b { font-size:20px; font-weight:800; }
  .rec-opt span { font-size:15px; line-height:1.35; color:var(--muted); }
  .rec-opt.diag { border-color:var(--amber); background:var(--amber-wash); }
  .rec-opt.diag:active { background:#ffe3b0; }
  .rec-opt .tag { padding:2px 8px; border-radius:6px; background:var(--amber); color:var(--bronze);
                  font-size:13px; font-weight:800; letter-spacing:.03em; text-transform:uppercase; }
  .mark-keys { display:grid; grid-template-columns:repeat(3, 1fr); gap:10px; }
  .mark-keys button { min-height:76px; border:2px solid var(--rivet); border-radius:10px; background:var(--alloy);
                      font-size:20px; font-weight:700; }
  .mark-keys button:active { background:var(--alloy-press); }
  .kp-foot { display:flex; justify-content:flex-end; gap:10px; }
  .kp-foot .btn { min-width:120px; }

  /* ---- home: start here, engine ECU, ABS ---- */
  .home3 { flex:1; min-height:0; display:grid; grid-template-columns:1fr 1fr 1fr; gap:16px; }
  .col { display:flex; flex-direction:column; gap:9px; min-height:0; }
  .col > h2 { margin:0; font-size:15px; font-weight:700; color:var(--muted); }
  .tile.hero { flex:2.3; }
  .tile.hero b { font-size:30px; }
  .tile.hero .desc { margin-top:6px; }
  .item { flex:1; min-height:0; max-height:118px; display:grid; grid-template-columns:86px 1fr; align-items:center;
          gap:12px; padding:7px 12px 7px 7px; border:2px solid var(--rivet); border-radius:12px;
          background:var(--paper); text-align:left; }
  .item:active { background:var(--alloy); border-color:var(--bronze); }
  .item .lamp { align-self:stretch; min-height:46px; padding:4px; font-size:13.5px; }
  .item .lamp.icon { color:var(--bronze); background:var(--paper); }
  .item b { display:block; font-size:19px; font-weight:800; line-height:1.15; }
  .item .desc { display:block; margin-top:2px; font-size:13.5px; line-height:1.3; color:var(--muted); }
  .home-foot .other { font-size:14px; font-weight:700; color:var(--muted); }
  .home-foot .veh { display:flex; flex-direction:column; align-items:flex-start; justify-content:center; gap:1px;
                    padding:0 12px; line-height:1.15; text-align:left; }
  .home-foot .veh small { font-size:12px; font-weight:700; color:var(--muted); }
  .home-foot .veh.unset { border-color:var(--amber); background:var(--amber-wash); }
  .veh-rows { display:flex; flex-direction:column; gap:10px; }
  .veh-row { display:grid; grid-template-columns:1fr auto; align-items:center; gap:18px; padding:12px 16px;
             border:2px solid var(--rivet); border-radius:12px; }
  .veh-row h2 { margin:0; font-size:20px; font-weight:800; }
  #veh-msg.saved { color:var(--go); font-weight:700; }
  .veh-row p { margin:2px 0 0; font-size:15px; line-height:1.35; color:var(--muted); }
  .veh-seg button { min-height:52px; padding:0 18px; font-size:17px; font-weight:700; }
  .veh-reg { display:flex; align-items:center; gap:10px; }
  #veh-plate { font-size:20px; }
  .home-foot .btn.quiet { padding:0 10px; }

  /* ---- quick check ---- */
  .qc { flex:1; min-height:0; overflow-y:auto; display:flex; flex-direction:column; gap:8px; }
  .qc-row { display:grid; grid-template-columns:150px 120px 1fr auto; align-items:center; gap:14px;
            padding:8px 12px; border:2px solid var(--rivet); border-radius:12px; background:var(--paper); }
  .qc-row h2 { margin:0; font-size:18px; font-weight:800; }
  .qc-row .lamp { min-height:44px; }
  .qc-row p { margin:0; font-size:15px; }
  .qc-row .fine { margin-top:2px; font-size:13px; color:var(--muted); }
  .qc-row .btn { min-height:42px; }

  /* ---- benches: output tests and ABS bleed ---- */
  .bench { flex:1; min-height:0; display:grid; grid-template-columns:300px 1fr; gap:14px; }
  .bench-side, .bench-main { display:flex; flex-direction:column; gap:10px; min-height:0; }
  .bench-card { padding:10px 14px; border:2px solid var(--rivet); border-radius:12px; background:var(--paper); }
  .bench-card h2 { margin:0; font-size:18px; font-weight:800; }
  .bench-card h3, .bench-main > h3 { margin:0 0 4px; font-size:15px; font-weight:800; }
  .bench-card .note { font-size:14px; }
  .readings { display:flex; gap:22px; margin-top:8px; font-size:13px; color:var(--muted); }
  .readings b { display:block; font-size:24px; font-weight:800; color:var(--bronze); }
  .bench-note { flex:1; min-height:0; overflow-y:auto; font-size:14px; line-height:1.4; }
  .bench-note p { margin:0 0 6px; }
  .bench-note .lead { font-size:15px; font-weight:700; }
  .bench-note.warn { padding:8px 10px; border-radius:10px; background:var(--amber-wash); }
  .ot-grid { display:grid; grid-template-columns:1fr 1fr; gap:8px; }
  .ot-inj { display:grid; grid-template-columns:repeat(5, 1fr); gap:8px; }
  .ot { display:flex; flex-direction:column; align-items:flex-start; justify-content:center; gap:2px; min-height:62px;
        padding:6px 12px; border:2px solid var(--rivet); border-radius:10px; background:var(--paper); text-align:left; }
  .ot:active { background:var(--alloy-press); }
  .ot b { font-size:17px; font-weight:800; }
  .ot span { font-size:12.5px; line-height:1.25; color:var(--muted); }
  .ot.done { border-color:var(--go); }
  .ot.no { border-color:var(--amber); }
  .ot.running { background:var(--amber-wash); border-color:var(--amber); }
  .ot:disabled { opacity:.5; }
  .ot-inj .ot { align-items:center; text-align:center; padding:6px; }
  .steps ol { margin:0; padding-left:20px; font-size:14px; line-height:1.4; }
  .steps li { margin:0 0 6px; }
  .steps .fine { margin:4px 0 0; font-size:13px; color:var(--muted); }
  .bl-acts { display:grid; grid-template-columns:1fr 1fr; gap:10px; }
  .bl-acts .note { min-height:38px; margin-bottom:8px; }
  details { border:2px solid var(--alloy); border-radius:10px; }
  summary { min-height:40px; display:flex; align-items:center; padding:0 12px; font-weight:700; color:var(--muted); cursor:pointer; }
  details pre { border-radius:0 0 8px 8px; }

  /* ---- gauges ---- */
  #gauges { display:flex; flex-direction:column; gap:8px; padding:10px 18px 12px; }
  .g-bar { display:flex; align-items:center; gap:8px; min-height:44px; }
  .g-bar .seg button { min-height:40px; padding:0 12px; }
  .g-bar .state { flex:1; min-width:0; display:flex; align-items:center; gap:9px; font-size:14px; font-weight:500; line-height:1.25; }
  .g-page { flex:1; min-height:0; }
  #g-drive { display:grid; grid-template-columns:450px 1fr; gap:0 22px; }
  #g-rec.on { background:var(--stop); border-color:var(--stop); color:#fff; font-variant-numeric:tabular-nums; }
  #g-rec.diag { line-height:1.1; }
  #g-rec small { display:block; font-size:11px; font-weight:600; letter-spacing:.02em; }
  #g-rec.on::before { content:""; display:inline-block; width:10px; height:10px; margin-right:8px; border-radius:50%;
                      background:#fff; vertical-align:middle; }
  .g-bar .state::before { content:""; flex:0 0 12px; height:12px; border-radius:50%; background:var(--rivet); }
  .g-bar .state.ok::before { background:var(--go); box-shadow:0 0 0 4px var(--go-wash); }
  .g-bar .state.amber { color:var(--amber-ink); }
  .g-bar .state.amber::before { background:var(--amber); box-shadow:0 0 0 4px var(--amber-wash); }
  .g-bar .state.bad { color:var(--stop); font-weight:700; }
  .g-bar .state.bad::before { background:var(--stop); box-shadow:0 0 0 4px var(--stop-wash); }
  .g-bar .btn { min-height:40px; }
  .tach { align-self:center; width:100%; height:auto; display:block; }
  .g-right { display:flex; flex-direction:column; justify-content:center; gap:12px; min-width:0; }
  .arcs { display:grid; grid-template-columns:1fr 1fr; gap:12px; }
  .arcs svg { width:100%; height:auto; display:block; }
  .g-tiles { display:grid; grid-template-columns:repeat(3, 1fr); gap:8px; }
  .g-tile { padding:8px 12px 9px; border-radius:10px; background:var(--alloy); min-width:0; }
  .g-tile .k { display:block; font-size:13px; font-weight:500; color:var(--muted); }
  .g-tile .v { font-size:27px; font-weight:800; line-height:1.1; font-variant-numeric:tabular-nums; }
  .g-tile .u { font-size:14px; font-weight:500; color:var(--muted); margin-left:3px; }
  .g-tile .s { display:block; font-size:12px; color:var(--muted); line-height:1.25; margin-top:1px; }
  .g-tile.warn .s { color:var(--amber-ink); font-weight:700; }
  .g-tile.warn .v { color:var(--amber-ink); }
  .g-tile.hot .v { color:var(--stop); }
  .g-tile.pedals { display:flex; align-items:center; gap:8px; }
  .g-tile.pedals { padding:8px; gap:6px; }
  .g-tile.pedals .mini { flex:1; min-width:0; justify-content:center; height:42px; padding:0 6px; font-size:14px; }
  .dial-face { fill:var(--paper); stroke:var(--bronze); stroke-width:4; }
  .dial-tick { stroke:var(--bronze); stroke-linecap:round; }
  .dial-num { fill:var(--bronze); font-weight:800; text-anchor:middle; dominant-baseline:central; }
  .dial-red { fill:none; stroke:var(--stop); }
  .dial-track { fill:none; stroke:var(--alloy); stroke-linecap:round; }
  .dial-fill { fill:none; stroke:var(--bronze); stroke-linecap:round; transition:stroke-dasharray .3s ease-out; }
  .dial-fill.hot { stroke:var(--stop); }
  .dial-val { fill:var(--bronze); font-weight:800; text-anchor:middle; font-variant-numeric:tabular-nums; }
  .dial-val.hot { fill:var(--stop); }
  .dial-unit, .dial-lbl, .dial-end { fill:var(--muted); text-anchor:middle; }
  .dial-lbl { font-weight:700; }
  .needle { transform-box:view-box; transform-origin:200px 200px; transition:transform .3s cubic-bezier(.3,.7,.4,1); }
  .peak { fill:var(--amber); stroke:var(--bronze); stroke-width:1.5; transform-box:view-box; }
  .peak-line { stroke:var(--amber); stroke-width:5; stroke-linecap:round; transform-box:view-box; }

  /* engine check page */
  #g-check { display:flex; flex-direction:column; gap:8px; overflow:auto; }
  .ec-grid { display:grid; grid-template-columns:1fr 1fr; gap:12px; }
  .ec-card { padding:8px 14px 8px; border:2px solid var(--alloy); border-radius:12px; min-width:0; }
  .ec-card h2 { margin:0 0 4px; font-size:17px; font-weight:800; }
  .ec-card svg { display:block; width:100%; height:auto; max-height:168px; }
  .ec-note { margin:4px 0 0; font-size:14px; line-height:1.3; }
  .ec-note.warn { color:var(--amber-ink); font-weight:700; }
  .tracks { display:flex; flex-direction:column; gap:9px; margin-top:8px; }
  .track { display:grid; grid-template-columns:64px 1fr 66px; align-items:center; gap:10px; }
  .track .k { font-size:14px; font-weight:700; color:var(--muted); }
  .track .bar { height:18px; border-radius:9px; background:var(--alloy); overflow:hidden; }
  .track .bar i { display:block; height:100%; width:0; background:var(--bronze); border-radius:9px; transition:width .25s ease-out; }
  .track .v { font-size:18px; font-weight:800; text-align:right; font-variant-numeric:tabular-nums; }
  .track.warn .v { color:var(--amber-ink); }
  .ec-tiles { display:grid; grid-template-columns:repeat(5, 1fr); gap:8px; }
  .ec-tiles .g-tile .v { font-size:24px; }
  .ec-tiles .wide2 { grid-column:span 2; }
  .linkbtn { float:right; min-height:30px; padding:0 10px; border:2px solid var(--rivet); border-radius:8px;
             background:var(--paper); font-size:13px; font-weight:700; }
  @media (prefers-reduced-motion: reduce) { .track .bar i { transition:none; } }
  @media (prefers-reduced-motion: reduce) { .needle, .dial-fill { transition:none; } }
  .tile.wide { min-height:0; flex-direction:row; align-items:center; gap:16px; padding:12px 14px; }
  .tile.wide .go { margin:0 0 0 auto; align-self:center; min-width:120px; padding:0 18px; }
  .tile.wide svg { flex:none; }

  /* ---- message and network ---- */
  .net-body { display:flex; flex-direction:column; align-items:center; gap:14px; margin-top:28px; text-align:center; }
  .center { display:flex; flex-direction:column; align-items:center; justify-content:center; gap:14px; text-align:center; }
  .center > * { max-width:min(760px, 100%); }
  .center pre { width:min(900px, 100%); max-width:none; }
  dl { display:grid; grid-template-columns:auto 1fr; gap:0; margin:0; width:min(640px, 100%); text-align:left;
       border:2px solid var(--alloy); border-radius:12px; overflow:hidden; }
  dt, dd { margin:0; padding:9px 14px; border-top:2px solid var(--alloy); }
  dt:first-of-type, dd:first-of-type { border-top:0; }
  dt { color:var(--muted); background:var(--alloy); font-weight:500; }
  dd { font-weight:700; user-select:text; -webkit-user-select:text; overflow-wrap:anywhere; }
  .ecu-list { width:100%; margin:2px 0 0; }
  .ecu-list dt, .ecu-list dd { padding:7px 12px; }
  .ecu-list dd { font-size:18px; letter-spacing:.02em; }
  .muted { color:var(--muted); font-weight:400; font-size:15px; letter-spacing:0; }
</style>
</head>
<body>
<header>
  <nav class="seg" aria-label="Screens">
    <button type="button" id="home" aria-current="page">Home</button>
    <button type="button" id="gauges-nav">Gauges</button>
    <button type="button" data-tool="d2" aria-pressed="false" hidden>Dashboard</button>
    <button type="button" data-tool="openhood" aria-pressed="false" hidden>openhood</button>
  </nav>
  <div id="chips">
    <button type="button" class="chip" id="chip-rec" hidden><span></span></button>
    <span class="chip" id="chip-cable" hidden><span></span></span>
    <button type="button" class="chip" id="chip-power" hidden><span></span></button>
    <span class="chip" id="chip-temp" hidden><span></span></span>
    <button type="button" class="chip" id="chip-net" hidden><span></span></button>
    <span class="chip bare" id="chip-clock"><span></span></span>
  </div>
  <button type="button" class="hbtn" id="bright" hidden aria-label="Screen brightness">
    <svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round">
      <circle cx="12" cy="12" r="4.2"/><path d="M12 2.5v2.6M12 18.9v2.6M2.5 12h2.6M18.9 12h2.6M5.3 5.3l1.8 1.8M16.9 16.9l1.8 1.8M5.3 18.7l1.8-1.8M16.9 7.1l1.8-1.8"/>
    </svg><span id="bright-val"></span>
  </button>
  <button type="button" class="hbtn" id="power">
    <svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round">
      <path d="M12 3v8.5"/><path d="M6.6 6.6a7.6 7.6 0 1 0 10.8 0"/>
    </svg><span class="lbl">Power off</span>
  </button>
</header>
<main>
  <section id="chooser" class="panel">
    <div class="home3">
      <div class="col">
        <button type="button" class="tile hero" id="open-quick">
          <span class="lamp sm" id="lamp-quick">Not run</span>
          <b>Quick check</b>
          <span class="desc">Engine and ABS fault codes.</span>
          <span class="go">Run it</span>
        </button>
        <button type="button" class="item" id="open-faults">
          <span class="lamp" id="lamp-faults">Not read</span>
          <span><b>Fault codes</b><span class="desc">Engine ECU and ABS: read them, and clear them if you choose.</span></span>
        </button>
        <button type="button" class="item" id="open-history">
          <span class="lamp" id="lamp-history">None yet</span>
          <span><b>History</b><span class="desc">Every read and clear, saved with the reg. PDF or USB stick.</span></span>
        </button>
      </div>
      <div class="col">
        <h2>Engine ECU</h2>
        <button type="button" class="item" id="open-gauges">
          <span class="lamp icon" aria-hidden="true">
            <svg width="40" height="40" viewBox="0 0 64 64">
              <circle cx="32" cy="32" r="29" fill="#fff" stroke="currentColor" stroke-width="4"/>
              <path d="M44.4 17 A21 21 0 0 1 50 46" fill="none" stroke="#c62d22" stroke-width="5"/>
              <path d="M32 32 L20 18" stroke="currentColor" stroke-width="5" stroke-linecap="round"/>
              <circle cx="32" cy="32" r="5" fill="currentColor"/>
            </svg>
          </span>
          <span><b>Live data</b><span class="desc">Gauges, injector balance and the pedal tracks. Record a drive.</span></span>
        </button>
        <button type="button" class="item" id="open-outputs">
          <span class="lamp" id="lamp-outputs">Not run</span>
          <span><b>Output tests</b><span class="desc">Fuel pump, glow plugs, warning lamp, gauges, injector click.</span></span>
        </button>
        <button type="button" class="item" id="open-brake">
          <span class="lamp" id="lamp-brake">Not run</span>
          <span><b>Brake switch</b><span class="desc">Pedal sensor readings, with a pass or fail.</span></span>
        </button>
        <button type="button" class="item" id="open-ecu">
          <span class="lamp" id="lamp-ecu">Not read</span>
          <span><b>ECU info</b><span class="desc">Map and tune names.</span></span>
        </button>
      </div>
      <div class="col">
        <h2>ABS</h2>
        <button type="button" class="item" id="open-abs">
          <span class="lamp" id="lamp-abs">Not run</span>
          <span><b>ABS check</b><span class="desc">Faults with hints, wheel sensors and a live view.</span></span>
        </button>
        <button type="button" class="item" id="open-pump">
          <span class="lamp" id="lamp-pump">Not run</span>
          <span><b>Pump run</b><span class="desc">Runs the ABS pump once.</span></span>
        </button>
        <button type="button" class="item" id="open-bleed">
          <span class="lamp" id="lamp-bleed">Not run</span>
          <span><b>Bleed</b><span class="desc">Power bleed and modulator bleed, guided.</span></span>
        </button>
      </div>
    </div>
    <div class="home-foot">
      <button type="button" class="btn veh unset" id="open-vehicle"><small>Your vehicle</small><span id="veh-name">Not set yet</span></button>
      <p class="note" id="running"></p>
      <button type="button" class="btn" id="stop" hidden>Stop it</button>
      <span class="other">Other tools:</span>
      <button type="button" class="btn quiet" data-tool="d2">Dashboard</button>
      <button type="button" class="btn quiet" data-tool="openhood">openhood</button>
      <button type="button" class="btn quiet" id="open-net">Network and SSH</button>
      <button type="button" class="btn quiet" id="update">Update</button>
    </div>
  </section>

  <section id="quick" class="panel work" hidden>
    <div class="panel-head">
      <button type="button" class="btn back">Back</button>
      <h1>Quick check</h1>
      <div class="head-btns">
        <button type="button" class="btn" id="qc-report" hidden>Report</button>
        <button type="button" class="btn primary" id="qc-run">Run it</button>
      </div>
    </div>
    <ul class="pre"><li>Ignition on</li><li>Engine off or idling</li><li>Read-only, about two minutes</li></ul>
    <div class="qc" id="qc-list"></div>
  </section>

  <section id="outputs" class="panel work" hidden>
    <div class="panel-head">
      <button type="button" class="btn back">Back</button>
      <h1>Output tests</h1>
      <button type="button" class="btn primary" id="ot-conn">Connect</button>
    </div>
    <ul class="pre"><li>Ignition on</li><li>Engine off</li><li>Vehicle parked</li></ul>
    <div class="bench">
      <div class="bench-side">
        <div class="bench-card">
          <div class="fc-head"><h2>Engine ECU</h2><span class="lamp sm" id="ot-lamp">Not connected</span></div>
          <div class="readings" id="ot-read"></div>
        </div>
        <div class="bench-note" id="ot-note"></div>
      </div>
      <div class="bench-main">
        <div class="ot-grid" id="ot-tests"></div>
        <h3>Injector click</h3>
        <div class="ot-inj" id="ot-inj"></div>
      </div>
    </div>
  </section>

  <section id="bleed" class="panel work" hidden>
    <div class="panel-head">
      <button type="button" class="btn back">Back</button>
      <h1>ABS bleed</h1>
      <button type="button" class="btn primary" id="bl-conn">Connect</button>
    </div>
    <ul class="pre"><li>Ignition on, engine off</li><li>Wheels still</li><li>Reservoir full</li></ul>
    <div class="bench">
      <div class="bench-side">
        <div class="bench-card steps">
          <ol>
            <li>Bleed the brakes by hand first, the usual way, and top up the reservoir. Never let it run dry.</li>
            <li><b>Power bleed</b> each caliper in turn: open its nipple with a tube into a bottle, press Power bleed, and close the nipple when the pump stops. Top up between wheels.</li>
            <li><b>Modulator bleed</b> once, to flush the valves inside the modulator.</li>
            <li>Bleed by hand again to finish. Check the pedal is firm before you drive.</li>
          </ol>
          <p class="fine">If the workshop manual says otherwise, follow the manual.</p>
        </div>
      </div>
      <div class="bench-main">
        <div class="bench-card">
          <div class="fc-head"><h2>ABS unit</h2><span class="lamp sm" id="bl-lamp">Not connected</span></div>
          <p class="note" id="bl-read"></p>
        </div>
        <div class="bl-acts">
          <div class="bench-card">
            <h3>Power bleed</h3>
            <p class="note" id="bl-power-note">Runs the pump for up to 10 seconds. Stop ends it sooner.</p>
            <div class="fc-actions" id="bl-power"></div>
          </div>
          <div class="bench-card">
            <h3>Modulator bleed</h3>
            <p class="note" id="bl-mod-note">Four valve steps, 2.3 seconds apart, about 7 seconds.</p>
            <div class="fc-actions" id="bl-mod"></div>
          </div>
        </div>
        <div class="bench-note" id="bl-note"></div>
      </div>
    </div>
  </section>

  <section id="gauges" class="panel" hidden>
    <div class="g-bar">
      <button type="button" class="btn back">Back</button>
      <nav class="seg" aria-label="Gauge pages">
        <button type="button" data-gpage="drive" aria-pressed="true">Driving</button>
        <button type="button" data-gpage="check" aria-pressed="false">Engine check</button>
      </nav>
      <span class="state" id="g-state">Starting openhood…</span>
      <button type="button" class="btn" id="g-mark" hidden>Mark</button>
      <button type="button" class="btn" id="g-rec">Record</button>
      <button type="button" class="btn" id="g-faults" hidden></button>
      <button type="button" class="btn" id="g-retry" hidden>Try again</button>
      <button type="button" class="btn" id="g-values">All values</button>
    </div>
    <div class="g-page" id="g-drive">
    <svg class="tach" id="tach" viewBox="0 0 400 400" role="img" aria-label="Rev counter"></svg>
    <div class="g-right">
      <div class="arcs">
        <svg id="g-boost" viewBox="0 0 200 176" role="img" aria-label="Boost"></svg>
        <svg id="g-coolant" viewBox="0 0 200 176" role="img" aria-label="Coolant temperature"></svg>
      </div>
      <div class="g-tiles">
        <div class="g-tile" id="t-speed"><span class="k">Road speed</span><span class="v">-</span><span class="u">mph</span></div>
        <div class="g-tile" id="t-battery"><span class="k">Battery</span><span class="v">-</span><span class="u">V</span></div>
        <div class="g-tile" id="t-airTemp"><span class="k">Intake air</span><span class="v">-</span><span class="u">°C</span></div>
        <div class="g-tile" id="t-fuelTemp"><span class="k">Fuel temp</span><span class="v">-</span><span class="u">°C</span></div>
        <div class="g-tile" id="t-fueluse"><span class="k">Fuel use, estimate</span><span class="v">-</span><span class="u"></span><small class="s"></small></div>
        <div class="g-tile pedals"><span class="mini" id="p-brake">Brake</span><span class="mini" id="p-clutch">Clutch</span></div>
      </div>
    </div>
    </div>
    <div class="g-page" id="g-check" hidden>
      <div class="ec-grid">
        <section class="ec-card">
          <h2>Injector balance</h2>
          <svg id="ec-balance" viewBox="0 0 440 196" role="img" aria-label="Injector balance, cylinders 1 to 5"></svg>
          <p class="ec-note" id="ec-balance-note"></p>
        </section>
        <section class="ec-card">
          <h2>Accelerator pedal</h2>
          <div class="tracks">
            <div class="track" id="tr-pedal"><span class="k">Track 1</span><span class="bar"><i></i></span><span class="v">-</span></div>
            <div class="track" id="tr-pedal2"><span class="k">Track 2</span><span class="bar"><i></i></span><span class="v">-</span></div>
            <div class="track" id="tr-pedal3"><span class="k">Track 3</span><span class="bar"><i></i></span><span class="v">-</span></div>
            <div class="track" id="tr-pedalSupply"><span class="k">Supply</span><span class="bar"><i></i></span><span class="v">-</span></div>
          </div>
          <p class="ec-note" id="ec-pedal-note"></p>
        </section>
      </div>
      <div class="ec-tiles">
        <div class="g-tile" id="e-idle"><span class="k">Idle speed error</span><span class="v">-</span><span class="u">rpm</span><small class="s">Near 0 at a warm idle</small></div>
        <div class="g-tile wide2" id="e-fuelcool"><span class="k">Fuel temp against coolant</span><span class="v">-</span><small class="s"></small></div>
        <div class="g-tile wide2" id="e-peaks"><button type="button" class="linkbtn" id="peak-reset">Reset</button><span class="k">Peaks</span><span class="v">-</span><small class="s"></small></div>
        <div class="g-tile" id="e-maf"><span class="k">Air mass</span><span class="v">-</span><span class="u">kg/h</span><small class="s"></small></div>
        <div class="g-tile" id="e-fuel"><span class="k">Fuel injected</span><span class="v">-</span><span class="u">mg</span><small class="s">Per stroke, per cylinder</small></div>
        <div class="g-tile" id="e-map"><span class="k">Manifold pressure</span><span class="v">-</span><span class="u">kPa</span><small class="s"></small></div>
        <div class="g-tile" id="e-wg"><span class="k">Wastegate control</span><span class="v">-</span><span class="u">%</span><small class="s">Unconfirmed: check it on a drive</small></div>
        <div class="g-tile" id="e-dropped"><span class="k">Glitches ignored</span><span class="v">0</span><small class="s">Impossible readings from the cable</small></div>
      </div>
    </div>
  </section>

  <section id="network" class="panel work" hidden>
    <div class="panel-head">
      <button type="button" class="btn back">Back</button>
      <h1>Network and SSH</h1>
      <button type="button" class="btn primary" id="hotspot-toggle" hidden></button>
    </div>
    <div class="net-body">
      <dl id="net-list"></dl>
      <p class="note" id="net-note"></p>
    </div>
  </section>

  <section id="brake" class="panel work" hidden>
    <div class="panel-head">
      <button type="button" class="btn back">Back</button>
      <h1>Brake switch test</h1>
      <button type="button" class="btn" id="bt-reset">Start again</button>
    </div>
    <ul class="pre"><li>Ignition on, engine off</li><li>Cable in</li><li>Keep the pedal still while it reads</li></ul>
    <ol class="steps" id="bt-steps"></ol>
    <div class="verdict" id="bt-verdict" hidden></div>
  </section>

  <section id="abs" class="panel work" hidden>
    <div class="panel-head">
      <button type="button" class="btn back">Back</button>
      <h1>ABS check</h1>
      <button type="button" class="btn primary" id="abs-run">Run check</button>
    </div>
    <ul class="pre"><li>Not driven since the key went on</li><li>Ignition on, engine off</li><li>Up to two minutes</li></ul>
    <div class="abs-actions" id="abs-actions">
      <p class="note">The check only reads. Clearing codes and running the pump ask first.</p>
      <button type="button" class="btn" id="abs-live-btn">Live view</button>
      <button type="button" class="btn" id="abs-clear-btn">Clear codes</button>
      <button type="button" class="btn danger" id="abs-pump-btn">Run pump</button>
    </div>
    <div class="verdict" id="abs-out" hidden></div>
    <details id="abs-raw-wrap" hidden><summary>Raw bytes</summary><pre id="abs-raw"></pre></details>
  </section>

  <section id="abstool" class="panel work" hidden>
    <div class="panel-head">
      <button type="button" class="btn" id="abstool-back">Back</button>
      <h1 id="abstool-title">ABS</h1>
      <button type="button" class="btn primary" id="abstool-go">Start</button>
    </div>
    <div id="abstool-body"></div>
    <details id="abstool-raw-wrap" hidden><summary>Raw bytes</summary><pre id="abstool-raw"></pre></details>
  </section>

  <section id="abslive" class="panel work" hidden>
    <div class="panel-head">
      <button type="button" class="btn" id="abslive-back">Back</button>
      <h1>ABS live</h1>
      <button type="button" class="btn primary" id="abslive-go">Stop</button>
    </div>
    <p class="note" id="abslive-status">Waking the ABS unit…</p>
    <div class="live">
      <div class="card" id="abslive-faults"></div>
      <div style="display:flex;flex-direction:column;gap:12px;min-width:0">
        <div class="card" id="abslive-wheels"></div>
        <div class="card" id="abslive-misc"></div>
      </div>
    </div>
  </section>

  <section id="ecu" class="panel work" hidden>
    <div class="panel-head">
      <button type="button" class="btn back">Back</button>
      <h1>ECU info</h1>
      <button type="button" class="btn primary" id="ecu-run">Read</button>
    </div>
    <ul class="pre"><li>Ignition on, engine off</li><li>Cable in</li><li>Up to 30 seconds</li></ul>
    <p class="note">Read-only. It reads once when you press Read and keeps the answer, so it adds nothing to the gauges' traffic.</p>
    <div class="verdict" id="ecu-out" hidden></div>
    <details id="ecu-raw-wrap" hidden><summary>Raw bytes</summary><pre id="ecu-raw"></pre></details>
  </section>

  <section id="faults" class="panel work" hidden>
    <div class="panel-head">
      <button type="button" class="btn back">Back</button>
      <h1>Fault codes</h1>
      <div class="head-btns">
        <button type="button" class="btn" id="fc-report" hidden>Report</button>
        <button type="button" class="btn primary" id="fc-both">Read both</button>
      </div>
    </div>
    <ul class="pre"><li>Ignition on</li><li>Cable in</li><li>Engine about 30 s, ABS up to two minutes</li></ul>
    <div class="fc-grid">
      <div class="card fc" id="fc-engine">
        <div class="fc-head"><h2>Engine ECU</h2><span class="lamp sm" id="fc-engine-lamp">Not read</span></div>
        <div class="fc-body" id="fc-engine-body"></div>
        <div class="fc-actions" id="fc-engine-actions"></div>
      </div>
      <div class="card fc" id="fc-abs">
        <div class="fc-head"><h2>ABS</h2><span class="lamp sm" id="fc-abs-lamp">Not read</span></div>
        <div class="fc-body" id="fc-abs-body"></div>
        <div class="fc-actions" id="fc-abs-actions"></div>
      </div>
    </div>
  </section>

  <section id="history" class="panel work" hidden>
    <div class="panel-head">
      <button type="button" class="btn back">Back</button>
      <h1>History</h1>
      <button type="button" class="btn" id="open-storage">Storage</button>
    </div>
    <div class="hist">
      <div class="hist-side">
        <div class="hist-reg">
          <div><small>Your reg</small><span class="plate none" id="hist-plate">None</span></div>
          <button type="button" class="btn" id="hist-reg-btn">Change</button>
        </div>
        <ul class="hist-list" id="hist-list"></ul>
      </div>
      <div class="card hist-view">
        <div class="hist-frame">
          <iframe id="hist-frame" title="Fault report" hidden></iframe>
          <p class="note" id="hist-empty">Every engine and ABS read and clear is saved here by itself. Reads within 15 minutes of each other go in one report.</p>
        </div>
        <div class="hist-acts" id="hist-acts"></div>
        <p class="note hist-msg" id="hist-msg" role="status"></p>
      </div>
    </div>
  </section>

  <section id="storage" class="panel work" hidden>
    <div class="panel-head">
      <button type="button" class="btn back">Back</button>
      <h1>Storage</h1>
      <span></span>
    </div>
    <p class="note" id="st-disk"></p>
    <div class="st-list" id="st-list"></div>
    <p class="note" id="st-msg" role="status"></p>
  </section>

  <section id="vehicle" class="panel work" hidden>
    <div class="panel-head">
      <button type="button" class="btn back">Back</button>
      <h1>Your vehicle</h1>
      <span></span>
    </div>
    <div class="veh-rows">
      <div class="veh-row">
        <div><h2>Model</h2><p>Both have the same engine ECU and ABS unit. The hints and reports follow it.</p></div>
        <div class="seg veh-seg" role="group" aria-label="Model">
          <button type="button" data-model="defender" aria-pressed="false">Defender Td5</button>
          <button type="button" data-model="discovery2" aria-pressed="false">Discovery 2 Td5</button>
        </div>
      </div>
      <div class="veh-row">
        <div><h2>Air con</h2><p>With no air con fitted, the engine ECU always reports the air con fan and clutch drives as
          faults. Choose Not fitted and those show in grey and don't count.</p></div>
        <div class="seg veh-seg" role="group" aria-label="Air con">
          <button type="button" data-aircon="true" aria-pressed="false">Fitted</button>
          <button type="button" data-aircon="false" aria-pressed="false">Not fitted</button>
        </div>
      </div>
      <div class="veh-row">
        <div><h2>Rev counter</h2><p>Some Defenders have none. Choose Not fitted and Output tests leaves out the
          rev counter sweep.</p></div>
        <div class="seg veh-seg" role="group" aria-label="Rev counter">
          <button type="button" data-revcounter="true" aria-pressed="false">Fitted</button>
          <button type="button" data-revcounter="false" aria-pressed="false">Not fitted</button>
        </div>
      </div>
      <div class="veh-row">
        <div><h2>Reg</h2><p>Goes on every fault report. Optional.</p></div>
        <div class="veh-reg"><span class="plate none" id="veh-plate">None</span>
          <button type="button" class="btn" id="veh-reg-btn">Change</button></div>
      </div>
    </div>
    <p class="note">These change the hints, the wording, which faults count and which tests show, never what's sent
      to the engine ECU or the ABS unit.</p>
    <p class="note" id="veh-msg" role="status"></p>
  </section>

  <section id="updates" class="panel work" hidden>
    <div class="panel-head">
      <button type="button" class="btn back">Back</button>
      <h1>Update</h1>
      <span></span>
    </div>
    <ul class="pre"><li>Home Wi-Fi, not the hotspot</li><li>Nothing using the cable</li><li>The launcher restarts by itself</li></ul>
    <div class="fc-grid">
      <div class="card fc">
        <div class="fc-head"><h2>Launcher, from GitHub</h2><span class="lamp sm" id="up-lamp">Not checked</span></div>
        <div class="fc-body" id="up-body"></div>
        <div class="fc-actions">
          <button type="button" class="btn" id="up-check">Check GitHub</button>
          <button type="button" class="btn primary" id="up-install" hidden>Install</button>
          <button type="button" class="btn" id="up-back" hidden>Roll back</button>
        </div>
      </div>
      <div class="card fc">
        <div class="fc-head"><h2>discovery2-diag and openhood</h2></div>
        <div class="fc-body">
          <p class="lead">Moves both to their latest versions.</p>
          <p class="fine">They aren't pinned, and the launcher's helpers use discovery2-diag's insides: run the tests against a new version on the Mac first (INSTALL.md).</p>
        </div>
        <div class="fc-actions"><button type="button" class="btn" id="update-tools">Update tools</button></div>
      </div>
    </div>
  </section>

  <section id="message" class="panel center" hidden>
    <h1 id="msg-title"></h1>
    <p class="note" id="msg-text"></p>
    <pre id="msg-log" hidden></pre>
    <button type="button" class="btn primary" id="msg-back">Back</button>
  </section>
  <iframe id="view" title="Diagnostic tool" hidden></iframe>
</main>

<div class="keypad" id="keypad" hidden>
  <div class="kp-box" role="dialog" aria-modal="true" aria-labelledby="kp-title">
    <div class="kp-head"><b id="kp-title">Reg</b><output class="kp-value" id="kp-value"></output></div>
    <p class="note" id="kp-note"></p>
    <div class="kp-keys" id="kp-keys"></div>
    <div class="kp-foot">
      <button type="button" class="btn" id="kp-cancel">Cancel</button>
      <button type="button" class="btn" id="kp-clear">Clear</button>
      <button type="button" class="btn primary" id="kp-done">Save</button>
    </div>
  </div>
</div>
<div class="keypad" id="rec-pick" hidden>
  <div class="kp-box rec-box" role="dialog" aria-modal="true" aria-labelledby="rp-title">
    <div class="kp-head"><b id="rp-title">What to record</b></div>
    <div class="rec-opts">
      <button type="button" class="rec-opt" id="rp-drive">
        <b>Drive log</b>
        <span>The gauge values, five times a second, as a spreadsheet (CSV).</span>
      </button>
      <button type="button" class="rec-opt diag" id="rp-diag">
        <span class="tag">For testing</span>
        <b>Diagnostic data</b>
        <span>The drive log, plus every message to and from the engine ECU in a second file. It's for
          working out new values and testing the launcher, not for everyday use. A few MB an hour.</span>
      </button>
    </div>
    <p class="note">Both only keep what openhood already reads, so nothing extra is sent to the engine ECU.
      While it records, press Mark to note what the vehicle is doing.</p>
    <div class="kp-foot"><button type="button" class="btn" id="rp-cancel">Cancel</button></div>
  </div>
</div>

<div class="keypad" id="mark-pick" hidden>
  <div class="kp-box" role="dialog" aria-modal="true" aria-labelledby="mp-title">
    <div class="kp-head"><b id="mp-title">Mark this moment</b></div>
    <p class="note">The mark goes into the recording with the time, so the data can be matched to what the vehicle
      was doing. Best pressed by a passenger.</p>
    <div class="mark-keys" id="mp-keys"></div>
    <p class="note" id="mp-last"></p>
    <div class="kp-foot"><button type="button" class="btn" id="mp-cancel">Cancel</button></div>
  </div>
</div>
<script>
const $ = (s) => document.querySelector(s);
const view = $("#view");
const NAMES = { d2: "Dashboard", openhood: "openhood" };
let poll = null, busy = false, lastHealth = null;
let ohPage = false;  // openhood's own page was opened (All values, Other tools), not only Gauges
let runId = null;   // the launcher's: a new one means it restarted (an update), so reload
let liveOn = false;  // the live ABS view has a session open on the Pi
// The vehicle set under Your vehicle: it changes the hints and wording, never what's sent.
let vehicle = { reg: "", model: null, aircon: null, revcounter: null };
const MODEL_NAMES = { defender: "Defender Td5", discovery2: "Discovery 2 Td5" };
const modelName = () => MODEL_NAMES[vehicle.model] || "Td5";

// Back goes to the screen you came from (Home if none), not always Home. Each screen notes where
// it was opened from; going back doesn't note anything, so Back then Back walks back out.
const REOPEN = {
  chooser: () => goHome(), quick: () => openQuick(), faults: () => openFaults(), abs: () => openAbs(),
  brake: () => openBrake(), ecu: () => openEcu(), outputs: () => openBench("engine"), bleed: () => openBench("abs"),
  gauges: () => openGauges(), network: () => openNetwork(), updates: () => openUpdates(),
  abslive: () => openAbsLive(), abstool: () => openAbsJob(absJob), history: () => openHistory(),
  storage: () => openStorage(), vehicle: () => openVehicle(),
};
let here = "chooser", backing = null;
const cameFrom = {};
function goBack() {
  const to = cameFrom[here] && REOPEN[cameFrom[here]] ? cameFrom[here] : "chooser";
  backing = to;
  REOPEN[to]();
}

function show(which) {
  if (which !== "message" && which !== here) {      // the message screen has its own Back
    if (backing === which) backing = null;
    else cameFrom[which] = here;
    here = which;
  }
  for (const id of ["chooser", "gauges", "network", "brake", "abs", "abstool", "abslive", "ecu", "faults", "quick",
                    "outputs", "bleed", "updates", "history", "storage", "vehicle", "message"]) $("#" + id).hidden = which !== id;
  // Leaving a bench's screen lets go of its unit (the Pi also does after 20 s unseen).
  if (bench.key && which !== (bench.key === "engine" ? "outputs" : "bleed")) {
    api(`/api/bench/${bench.key}/disconnect`, "POST").catch(() => {});
    bench.key = null;
  }
  // Leaving the live view ends its session with the ABS unit (the Pi also stops it after 15 s unseen).
  if (which !== "abslive" && liveOn) { liveOn = false; api("/api/abstools/stop", "POST").catch(() => {}); }
  view.hidden = which !== "view";
  // The switcher shows where you are: Gauges, a tool while its screen is open, or Home for the rest.
  const nav = which === "view" ? null : which === "gauges" ? "#gauges-nav" : "#home";
  for (const id of ["#home", "#gauges-nav"]) {
    if (id === nav) $(id).setAttribute("aria-current", "page"); else $(id).removeAttribute("aria-current");
  }
  if (which !== "view") setActive(null);
}
function setActive(tool) {
  document.querySelectorAll("header [data-tool]").forEach((b) =>
    b.setAttribute("aria-pressed", String(b.dataset.tool === tool)));
}
let msgBack = null;  // where the message screen's Back button goes; Home if not set
function message(title, text, log, back) {
  msgBack = back || null;
  $("#msg-title").textContent = title;
  $("#msg-text").textContent = text || "";
  const pre = $("#msg-log");
  pre.hidden = !log;
  pre.textContent = log || "";
  show("message");
}
function stopPolling() { if (poll) { clearInterval(poll); poll = null; } }
function clearView() { view.removeAttribute("src"); delete view.dataset.src; }
function esc(t) { const d = document.createElement("div"); d.textContent = t; return d.innerHTML; }
function setLamp(el, [cls, text], extra = "") {
  el.className = "lamp" + (extra ? " " + extra : "") + (cls ? " " + cls : "");
  el.textContent = text;
}

async function api(path, method = "GET", data) {
  const headers = method === "POST" ? { "X-Launcher": "1" } : {};
  if (data !== undefined) headers["Content-Type"] = "application/json";
  const r = await fetch(path, { method, headers, body: data === undefined ? undefined : JSON.stringify(data) });
  let body = {};
  try { body = await r.json(); } catch (e) {}
  if (!r.ok) {
    const err = new Error(body.error || `Request failed (${r.status}).`);
    err.log = body.log || "";
    throw err;
  }
  return body;
}

/* ---- tools ---- */
function openTool(st) {
  if (st.tool === "openhood") ohPage = true;
  toolTabs(st.tool);
  setActive(st.tool);
  if (view.dataset.src !== st.url) { view.src = st.url; view.dataset.src = st.url; }
  show("view");
}

async function launch(tool) {
  if (busy) return;
  busy = true;
  stopPolling();
  const name = NAMES[tool];
  message(`Starting ${name}…`, "Stopping anything else on the cable first, so only one thing uses it.");
  try {
    await api(`/api/start/${tool}`, "POST");
  } catch (e) {
    busy = false;
    message(`Couldn't start ${name}`, e.message);
    return;
  }
  const started = Date.now();
  poll = setInterval(async () => {
    let st;
    try { st = await api("/api/status"); } catch (e) { return; }
    if (st.tool !== tool) { stopPolling(); busy = false; return; }
    if (st.state === "ready") {
      stopPolling(); busy = false; openTool(st);
    } else if (st.state === "exited") {
      stopPolling(); busy = false; setActive(null); clearView();
      message(`${name} stopped`, `It exited with code ${st.code}. The end of its log:`, st.log);
    } else if (Date.now() - started > 30000) {
      stopPolling(); busy = false;
      message(`${name} is taking a while`, "Still starting after 30 seconds. The end of its log:", st.log);
    }
  }, 500);
}

/* ---- home ---- */
function brakeLamp(st) {
  const v = st && st.verdict;
  if (v) return [v.status, { pass: "Pass", check: "Check", fail: "Fail" }[v.status]];
  if (st && Object.keys(st.results || {}).length) return ["", "Started"];
  return ["", "Not run"];
}
const faultCount = (b) => (b && b.faults ? b.faults.length : 0);
function absLamp(st, idle = "Not run") {
  if (!st) return ["", idle];
  if (st.running) return ["check busy", "Checking"];
  if (st.error) return ["check", "Didn't finish"];
  const r = st.result;
  if (!r) return ["", idle];
  if (r.blocked && r.blocked.length) return ["fail", "Stopped"];
  if (!r.answered) return ["check", "No answer"];
  const cur = faultCount(r.current), stored = faultCount(r.logged);
  return cur ? ["fail", "Current faults"] : stored ? ["check", "Stored faults"] : ["pass", "No faults"];
}

async function goHome() {
  stopPolling(); busy = false;
  show("chooser");
  const [st, bt, abs, ecu, eng, tools, ob, bb] = await Promise.all(["/api/status", "/api/braketest", "/api/abscheck",
    "/api/ecuinfo", "/api/enginefaults", "/api/abstools", "/api/bench/engine", "/api/bench/abs"]
    .map((p) => api(p).catch(() => null)));
  const running = st && st.tool && st.state !== "exited" ? st.tool : null;
  $("#running").textContent = !running ? ""
    : running === "openhood" && !ohPage ? "openhood is running for Gauges." : `${NAMES[running]} is running.`;
  $("#stop").hidden = !running;
  toolTabs(running);
  setLamp($("#lamp-brake"), brakeLamp(bt));
  setLamp($("#lamp-abs"), absLamp(abs));
  setLamp($("#lamp-ecu"), ecuLamp(ecu));
  setLamp($("#lamp-faults"), faultsLamp(eng, abs, tools));
  setLamp($("#lamp-quick"), quickLamp(eng, abs), "sm");
  setLamp($("#lamp-outputs"), benchHomeLamp(ob));
  setLamp($("#lamp-bleed"), benchHomeLamp(bb));
  setLamp($("#lamp-pump"), pumpLamp(tools));
  const hl = await api("/api/history").catch(() => null);
  const n = hl ? hl.reports.length : 0;
  setLamp($("#lamp-history"), ["", n ? `${n} saved` : "None yet"]);
}

/* ---- status lamps ---- */
function chip(id, text, cls) {
  const el = $(id);
  if (text === null) { el.hidden = true; return; }
  el.hidden = false;
  el.className = "chip" + (cls ? " " + cls : "") + (id === "#chip-clock" ? " bare" : "");
  el.querySelector("span").textContent = text;
}

function renderHealth(h) {
  if (runId && h.run && h.run !== runId) return location.reload();
  runId = runId || h.run;
  lastHealth = h;
  setVehicle(h.vehicle);
  chip("#chip-rec", num(h.recording) ? `Rec ${clock(h.recording)}` : null, "bad");
  chip("#chip-cable", h.cable ? "Cable" : "No cable", h.cable ? "ok" : "");
  const p = h.power;
  if (!p) chip("#chip-power", null);
  else if (p.now) chip("#chip-power", "Low power", "bad");
  else if (p.earlier) chip("#chip-power", "Power dipped", "amber");
  else chip("#chip-power", null);
  if (h.temp !== null && h.temp >= 75) chip("#chip-temp", `${h.temp}°C`, h.temp >= 80 ? "bad" : "amber");
  else chip("#chip-temp", null);
  const n = h.net;
  if (n.hotspot) chip("#chip-net", "Hotspot", "accent");
  else if (n.connections.length) chip("#chip-net", n.connections[0].split(" ")[0], "ok");
  else chip("#chip-net", "Offline", "");
  const t = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
  chip("#chip-clock", h.clock_synced === false ? `${t} ?` : t);
  const b = $("#bright");
  b.hidden = h.brightness === null;
  if (h.brightness !== null) $("#bright-val").textContent = `${h.brightness}%`;
  if (!$("#network").hidden) renderNetwork();
}

async function refreshHealth() {
  try { renderHealth(await api("/api/health")); } catch (e) {}
}

/* ---- network ---- */
async function renderNetwork() {
  const h = lastHealth;
  if (!h) return;
  const n = h.net, list = $("#net-list");
  const rows = [["Connection", n.hotspot ? "Hotspot (this Pi is the Wi-Fi)" : (n.connections.join(", ") || "None")],
                ["IP address", n.ips.join(", ") || "None"]];
  if (n.ips.length) rows.push(["SSH", `ssh ${h.user}@${n.ips[0]}`]);
  let hs = {};
  if (n.hotspot_setup) { try { hs = await api("/api/hotspot"); } catch (e) {} }
  if (hs.ssid) rows.push(["Hotspot name", hs.ssid], ["Hotspot password", hs.password]);
  list.replaceChildren(...rows.flatMap(([k, v]) => {
    const dt = document.createElement("dt"); dt.textContent = k;
    const dd = document.createElement("dd"); dd.textContent = v;
    return [dt, dd];
  }));
  const tog = $("#hotspot-toggle");
  tog.hidden = !n.hotspot_setup;
  tog.textContent = n.hotspot ? "Turn hotspot off" : "Turn hotspot on";
  $("#net-note").textContent = !n.hotspot_setup
    ? "The hotspot isn't set up yet. Run td5-setup.sh on the Pi."
    : n.hotspot
      ? "Turning the hotspot off lets the Pi join your home Wi-Fi again."
      : "If no network turns up within a minute of starting, the Pi starts the hotspot by itself.";
}

/* ---- update ---- */
// The launcher updates itself from GitHub (check, install, roll back; the Pi tests a new one
// before it's put in place, then restarts); discovery2-diag and openhood update as before.
let upRestart = false;  // seen the launcher restarting: reload the page once it's back
async function openUpdates() {
  stopPolling(); show("updates");
  try { renderUpdates(await api("/api/selfupdate")); } catch (e) {}
}
const UP_BUSY = { check: "Checking", install: "Installing", rollback: "Rolling back" };
function renderUpdates(st) {
  const lamp = $("#up-lamp"), body = $("#up-body"), res = st.result;
  // The end of the log is what matters (how it ended); the box shows only what fits.
  const log = st.log ? `<pre>${esc(st.log.split("\n").slice(st.busy ? -8 : -5).join("\n"))}</pre>` : "";
  const busy = !!st.busy || !!st.restarting;
  $("#up-check").disabled = busy || !st.set_up;
  $("#up-install").hidden = busy || !res || res.up_to_date || res.older || !st.set_up;
  $("#up-back").hidden = busy || !st.backups;
  if (st.restarting) {
    setLamp(lamp, ["check", "Restarting"], "sm");
    body.innerHTML = `<p class="lead">Restarting with the new version. This page reloads by itself.</p>${log}`;
    return;
  }
  if (st.busy) {
    setLamp(lamp, ["", UP_BUSY[st.busy] || "Working"], "sm");
    body.innerHTML = `<p class="lead">${UP_BUSY[st.busy] || "Working"}…</p>${log}`;
    return;
  }
  const inst = st.installed || {};
  const ver = inst.known
    ? `<code>${esc(inst.short)}</code> from ${esc(inst.date)}: ${esc(inst.subject)}`
    : inst.missing ? "No launcher.py in ~/td5-launcher."
    : !st.set_up ? "Not known until updates are set up."
    : "A copy put there by hand, not a version GitHub has.";
  const parts = [`<p class="up-ver"><b>Installed:</b> ${ver}</p>`];
  if (!st.set_up) {
    setLamp(lamp, ["", "Not set up"], "sm");
    parts.push(`<p class="fine">Not set up yet. Run td5-setup.sh once: it makes the clone of the repo that updates come from (INSTALL.md, Updating the launcher).</p>`);
  } else {
    parts.push(`<p class="fine">Follows <b>${esc(st.branch || "?")}</b> on GitHub.${st.backups ? ` ${st.backups} backup${st.backups > 1 ? "s" : ""} kept for Roll back.` : ""}</p>`);
    if (!res) setLamp(lamp, ["", "Not checked"], "sm");
    else if (res.up_to_date) setLamp(lamp, ["pass", "Up to date"], "sm");
    else if (res.older) setLamp(lamp, ["", "Nothing newer"], "sm");
    else setLamp(lamp, ["check", "Update ready"], "sm");
    if (res && !res.up_to_date && !res.older) {
      parts.push(`<h3>On GitHub: <code>${esc(res.short)}</code> from ${esc(res.date)}</h3>`);
      parts.push(`<ul class="up-commits">${res.commits.map((c) =>
        `<li><code>${esc(c.short)}</code><span>${esc(c.date)}</span><span>${esc(c.subject)}</span></li>`).join("")}</ul>`);
    }
  }
  if (st.ok === false || (res && res.older) || (st.last && st.last !== "check")) parts.push(log);
  if (!st.runs_installed) parts.push(`<p class="fine">This launcher isn't the one in ~/td5-launcher, so it won't restart itself after an install.</p>`);
  body.innerHTML = parts.join("");
}
async function upRun(what) {
  stopPolling(); upRestart = false;
  try { renderUpdates(await api(`/api/selfupdate/${what}`, "POST")); }
  catch (e) { return message("Couldn't start that", e.message, e.log, openUpdates); }
  poll = setInterval(upTick, 1000);
}
async function upTick() {
  let st;
  try { st = await api("/api/selfupdate"); } catch (e) { return; }   // down while it restarts
  if (upRestart && !st.restarting) { stopPolling(); return location.reload(); }
  if (st.restarting) upRestart = true;
  renderUpdates(st);
  if (!st.busy && !st.restarting) stopPolling();
}

async function runUpdate() {
  stopPolling();
  try { await api("/api/update", "POST"); }
  catch (e) { return message("Couldn't start the update", e.message, "", openUpdates); }
  setActive(null); clearView();
  const tick = async () => {
    let u;
    try { u = await api("/api/update"); } catch (e) { return; }
    if (u.running) return message("Updating tools…", "This needs the internet and can take a few minutes.", u.log, openUpdates);
    stopPolling();
    message(u.ok ? "Tools updated" : "The update didn't finish",
            u.ok ? "Both tools are on their latest versions." : "Check the Pi is online, then try again.", u.log,
            openUpdates);
  };
  await tick();
  poll = setInterval(tick, 1000);
}

/* ---- brake switch test ---- */
const BT_STEPS = [
  ["released", "Foot off the brake", "Rest your foot away from the pedal."],
  ["hard", "Press the pedal firmly", "Hold it down while it reads."],
  ["light", "Light touch", "Press about a centimetre and hold it there."],
  ["released2", "Foot off again", "Let the pedal right back up."],
];
const VERDICT_WORD = { pass: "Pass", check: "Check", fail: "Fail" };
let btBusy = false;

function readout(res, base) {
  const second = base ? res.second_bit !== base.second_bit : false;
  return `<span class="pair"><span class="mini${res.main_pressed ? " on" : ""}" title="Lit: pressed">Main</span>` +
         `<span class="mini${second ? " on" : ""}" title="Lit: changed from foot off">Second</span></span>` +
         `<small><code>${esc(res.raw)}</code> via ${esc(res.via)}</small>`;
}

function renderBrake(state, readingStep) {
  const r = state.results || {}, base = r.released;
  $("#bt-reset").hidden = !Object.keys(r).length;
  const next = BT_STEPS.findIndex(([key]) => !r[key]);
  const list = $("#bt-steps");
  list.replaceChildren(...BT_STEPS.map(([key, title, hint], i) => {
    const li = document.createElement("li");
    li.className = "step" + (r[key] ? " done" : "");
    const out = readingStep === key ? '<span class="lamp sm check busy">Reading</span>'
              : r[key] ? readout(r[key], key === "released" ? null : base) : "";
    li.innerHTML = `<span class="n">${i + 1}</span><span><b>${title}</b><small>${hint}</small></span>` +
                   `<span class="readout">${out}</span>`;
    const b = document.createElement("button");
    b.type = "button";
    b.className = "btn" + (i === next && !readingStep ? " primary" : "");
    b.textContent = r[key] ? "Again" : "Read";
    b.disabled = btBusy || (key !== "released" && !base);
    b.addEventListener("click", () => btRead(key));
    li.appendChild(b);
    return li;
  }));
  const v = state.verdict, box = $("#bt-verdict");
  const appearing = v && box.hidden;
  box.hidden = !v;
  if (appearing) requestAnimationFrame(() => box.scrollIntoView({ block: "end",
    behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" }));
  if (v) {
    box.innerHTML = `<span class="lamp ${v.status}">${VERDICT_WORD[v.status]}</span><div class="body"><ul></ul>` +
      '<p class="fine">This reads the switch through the engine ECU, so it shows the switch and its wiring to the ' +
      "engine ECU work. It can't see what the ABS unit sees: for that, use the ABS check.</p></div>";
    const ul = box.querySelector("ul");
    v.reasons.forEach((t) => { const li = document.createElement("li"); li.textContent = t; ul.appendChild(li); });
  }
}

async function openBrake() {
  stopPolling(); show("brake");
  try { renderBrake(await api("/api/braketest")); } catch (e) { renderBrake({ results: {} }); }
}

async function btRead(step) {
  if (btBusy) return;
  btBusy = true;
  setActive(null); clearView();
  let state = {};
  try { state = await api("/api/braketest"); } catch (e) {}
  renderBrake(state, step);
  try {
    state = await api(`/api/braketest/read/${step}`, "POST");
    btBusy = false;
    renderBrake(state);
  } catch (e) {
    btBusy = false;
    message("Couldn't read the brake switch", e.message, e.log, openBrake);
  }
}

/* ---- ABS check ---- */
function faultList(block) {
  if (!block) return "<p>Not read.</p>";
  if (block.error) return `<p>Couldn't read: ${esc(block.error)}</p>`;
  if (!block.faults || !block.faults.length) return "<p>None.</p>";
  return '<ul class="faults">' + block.faults.map((f) =>
    `<li${f.kind ? ' class="hl"' : ""}><span class="code">${esc(f.code)}</span><span>${esc(f.text)}</span></li>`).join("") + "</ul>";
}

const ABS_HINTS = {
  pump: "Pump: check the ABS pump fuse and relay first, as they're cheap. If they're fine, the pump motor itself is " +
        "sticking. It's part of the modulator, and owners with this code report the ABS, traction control " +
        "and red brake lights.",
  shuttle: "Shuttle valve: the switch on the modulator or its plug is the usual cause. The switch is sold on its own " +
           "(Wabco SWO500030, same part on Defender and Discovery 2). Check the ABS unit's earth as well.",
  engine: "Engine signal: the ABS unit gets throttle data from the engine ECU over one wire. Check that wire and " +
          "read the engine ECU's faults.",
  earth: "Earth: check the ABS unit's earth and its plugs under the seat.",
  supply: "Supply: check the ABS fuses and the battery voltage.",
};

function humanProgress(p) {
  let m;
  if ((m = /try (\d+)\/(\d+)/.exec(p))) return `Waking the ABS unit, try ${m[1]} of ${m[2]}`;
  if ((m = /quiet period: (\d+)\s*s/.exec(p))) return `Waiting ${m[1]} s for the line to go quiet`;
  if (/no response yet/.test(p)) return "No reply yet";
  if (/session confirmed/.test(p)) return "The ABS unit answered";
  return p;
}
const clock = (s) => `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;

function renderAbs(st) {
  const box = $("#abs-out"), raw = $("#abs-raw"), rawWrap = $("#abs-raw-wrap");
  $("#abs-run").disabled = st.running;
  $("#abs-run").textContent = st.running ? "Checking…" : st.result || st.error ? "Run again" : "Run check";
  rawWrap.hidden = true;
  const r = st.result;
  if (!st.running && !st.error && !r) { box.hidden = true; return; }
  const [cls, word] = absLamp(st);
  let body = "";
  if (st.running) {
    const last = st.progress.length ? humanProgress(st.progress[st.progress.length - 1]) : "Starting";
    body = `<p class="lead">${esc(last)}</p>` +
      (st.elapsed !== null && st.elapsed !== undefined ? `<p class="fine">${clock(st.elapsed)} so far. Three tries take about 1:30.</p>` : "");
  } else if (st.error) {
    body = `<p class="lead">${esc(st.error)}</p><p class="fine">Nothing was changed.</p>`;
    if (st.log) { rawWrap.hidden = false; raw.textContent = st.log; }
  } else if (r.blocked && r.blocked.length) {
    body = '<p class="lead">The check tried to send something that isn\'t a read, and it was blocked before ' +
      "reaching the cable. Nothing was changed.</p>" + `<p class="fine">Please report this on the project's GitHub page: ${esc(r.blocked.join(", "))}</p>`;
  } else if (!r.answered) {
    body = '<p class="lead">The ABS unit didn\'t answer. Nothing was changed.</p><ul>' +
      "<li>It stops answering once the vehicle has moved. Turn the key off, then on, and run it again before driving.</li>" +
      "<li>Still nothing? Try once more with the engine idling, or check the ABS unit's earth: a bad earth stops it talking too.</li>" +
      "<li>If it never answers, this unit may use a different address, and it needs pscan or a Nanocom.</li></ul>";
    if (r.error) { rawWrap.hidden = false; raw.textContent = r.error; }
  } else {
    const kinds = new Set([r.current, r.logged].flatMap((b) => (b && b.faults ? b.faults.map((f) => f.kind) : [])));
    const hints = ["pump", "shuttle", "engine", "earth", "supply"].filter((k) => kinds.has(k))
      .map((k) => `<p class="hint">${esc(ABS_HINTS[k])}</p>`).join("");
    body = `<h3>Current faults</h3>${faultList(r.current)}<h3>Stored faults</h3>${faultList(r.logged)}` + hints +
      '<p class="fine">Codes are in Nanocom\'s format, so you can search forums for them. Names come from the Wabco ' +
      "list for the Discovery 2, which matches the codes Defender owners report." +
      (r.versions ? ` Unit: ${esc(r.versions.join(", "))}.` : "") + " Turn the key off and on again before driving.</p>";
    rawWrap.hidden = false;
    raw.textContent = `current ${r.current && r.current.raw || "-"}\nstored  ${r.logged && r.logged.raw || "-"}\n` +
      Object.entries(r.switch_blocks || {}).map(([k, v]) => `${k}: ${v}`).join("\n");
  }
  box.hidden = false;
  box.innerHTML = `<span class="lamp ${cls}">${esc(word)}</span><div class="body">${body}</div>`;
}

async function openAbs() {
  stopPolling(); show("abs");
  try { renderAbs(await api("/api/abscheck")); } catch (e) {}
}

async function runAbs() {
  stopPolling();
  setActive(null); clearView();
  try { renderAbs(await api("/api/abscheck", "POST")); }
  catch (e) { return message("Couldn't start the ABS check", e.message, e.log, openAbs); }
  poll = setInterval(async () => {
    let st;
    try { st = await api("/api/abscheck"); } catch (e) { return; }
    renderAbs(st);
    if (!st.running) stopPolling();
  }, 1000);
}

/* ---- ABS tools: clear codes, pump run, live view ---- */
const ABS_JOBS = {
  clear: {
    title: "Clear ABS codes", go: "Clear codes", danger: false,
    points: [
      "Ignition on, engine off, vehicle standing still.",
      "It wipes the ABS unit's fault memory, current and stored. It can't fix anything: a fault that's " +
        "still there comes back, sometimes only once you drive off.",
      "It reads the codes before and after, so you can see what went.",
    ],
    fine: "Uses the clear command proven on both a Discovery 2's and a Defender's Wabco unit. Up to a minute " +
      "while the ABS unit wakes up.",
  },
  pump: {
    title: "Run the ABS pump", go: "Run pump", danger: true,
    points: [
      "Parked on level ground, handbrake on, engine off, ignition on.",
      "Keep your foot off the brake pedal.",
      "It asks the ABS unit to run its pump once, for about two seconds. Listen under the bonnet.",
      "If the pump is still running 10 seconds after this says it's done, turn the key off.",
    ],
    fine: "The command was captured from the factory tool on a Discovery 2's Wabco unit. It isn't confirmed on a " +
      "Defender's unit yet, which may refuse it: that changes nothing. It's only sent if the wheel speeds show " +
      "the vehicle standing still.",
  },
};
let absJob = null;   // "clear" or "pump" while its screen is open

function blockOf(res, when, which) {
  const b = res && res[when];
  if (!b) return null;
  if (b[which] === null || b[which] === undefined) return { error: b[which + "_error"] || "no answer" };
  return { faults: b[which + "_faults"] || [] };
}
function codes(block) { return new Set(block && block.faults ? block.faults.map((f) => f.code) : []); }

function openAbsJob(job) {
  stopPolling();
  absJob = job;
  const j = ABS_JOBS[job];
  show("abstool");
  $("#abstool-title").textContent = j.title;
  const go = $("#abstool-go");
  go.hidden = false; go.disabled = false; go.textContent = j.go;
  go.className = "btn " + (j.danger ? "danger solid" : "primary");
  $("#abstool-raw-wrap").hidden = true;
  $("#abstool-body").innerHTML = `<div class="confirm${j.danger ? " danger" : ""}">` +
    `<span class="lamp">Not run</span><div><ol>${j.points.map((p) => `<li>${esc(p)}</li>`).join("")}</ol>` +
    `<p class="fine">${esc(j.fine)}</p></div></div>`;
}

function renderAbsJob(st) {
  const j = ABS_JOBS[absJob], go = $("#abstool-go"), raw = $("#abstool-raw"), rawWrap = $("#abstool-raw-wrap");
  go.disabled = st.running;
  go.textContent = st.running ? "Working…" : j.go;
  go.hidden = !st.running && !!st.result && !st.error;   // done: Back is the way out
  rawWrap.hidden = true;
  let cls = "check busy", word = "Working", body;
  const r = st.result;
  if (st.running) {
    const last = st.progress.length ? humanProgress(st.progress[st.progress.length - 1]) : "Waking the ABS unit";
    body = `<p class="lead">${esc(last)}</p>` + (st.elapsed !== null && st.elapsed !== undefined
      ? `<p class="fine">${clock(st.elapsed)} so far. The ABS unit can take up to a minute to answer.</p>` : "");
  } else if (st.error || !r) {
    cls = "check"; word = "No answer";
    body = `<p class="lead">${esc(st.error || "It stopped before it finished.")}</p>` +
      `<p class="fine">${r && r.blocked ? "A request was blocked before it reached the cable. " : ""}` +
      "Nothing was changed. Turn the key off and on, wait a moment, and try again.</p>";
    if (st.log) { rawWrap.hidden = false; raw.textContent = st.log; }
  } else {
    const before = blockOf(r, "before", "current"), after = blockOf(r, "after", "current");
    const beforeLog = blockOf(r, "before", "logged"), afterLog = blockOf(r, "after", "logged");
    const lists = `<h3>Current faults before</h3>${faultList(before)}<h3>Current faults after</h3>${faultList(after)}`;
    if (r.noreply) {
      cls = "check"; word = "No reply";
      body = absJob === "clear"
        ? '<p class="lead">The ABS unit didn\'t reply to the clear, so it may or may not have cleared.</p>' +
          '<p class="fine">Run the ABS check to see.</p>' + lists
        : '<p class="lead">The ABS unit didn\'t reply to the pump command, so it may or may not have run.</p><ul>' +
          "<li>Listen: if the pump is still running 10 seconds after this, turn the key off.</li>" +
          "<li>Run the ABS check before trying again.</li></ul>" + lists;
    } else if (absJob === "clear") {
      if (r.done) {
        const stayed = [...codes(after)];
        cls = stayed.length ? "check" : "pass"; word = stayed.length ? "Came back" : "Cleared";
        body = `<p class="lead">${stayed.length ? "Cleared, but these came straight back, so their cause is still there."
          : "The ABS unit cleared its fault memory."}</p>` + lists +
          `<h3>Stored faults after</h3>${faultList(afterLog)}` +
          '<p class="fine">Turn the key off and on before driving. Some faults, like the pump ones, only come back ' +
          "once you drive off: run the check again after a short drive.</p>";
      } else {
        cls = "check"; word = "Refused";
        body = `<p class="lead">The ABS unit refused the clear.</p><p class="fine">${esc(r.refused || "")}. Nothing was changed.</p>` + lists;
      }
    } else if (r.refused === "standstill") {
      cls = "check"; word = "Not run";
      body = '<p class="lead">The wheel speeds didn\'t show the vehicle standing still, so the pump wasn\'t run.</p>' +
        '<p class="fine">Park, handbrake on, and try again. Nothing was changed.</p>';
    } else if (r.done) {
      cls = "pass"; word = "Sent";
      body = '<p class="lead">The ABS unit accepted the pump run. Did you hear the pump?</p><ul>' +
        "<li><b>Heard it:</b> the pump motor, its relay and fuse work. Clear the codes and drive off gently: if 01-05 " +
        "comes back, the pump is sticking under load.</li>" +
        "<li><b>Didn't hear it:</b> check the ABS pump fuse and relay. If they're fine, the motor is seized or its wiring is broken.</li>" +
        "<li><b>Still running after 10 seconds:</b> turn the key off.</li></ul>" + lists;
    } else {
      cls = "check"; word = "Refused";
      body = `<p class="lead">The ABS unit refused the pump run, so nothing was run.</p><p class="fine">${esc(r.refused || "")}. ` +
        "This unit may use a different command for the pump. A Nanocom or a garage tool can run it.</p>" + lists;
    }
    rawWrap.hidden = false;
    raw.textContent = [["current before", r.before && r.before.current], ["stored before", r.before && r.before.logged],
      ["current after", r.after && r.after.current], ["stored after", r.after && r.after.logged],
      ["21 43 speeds", r.speeds], ["answer", r.answer], ["refused", r.refused]]
      .filter(([, v]) => v).map(([k, v]) => `${k}: ${v}`).join("\n");
  }
  $("#abstool-body").innerHTML = `<div class="verdict"><span class="lamp ${cls}">${esc(word)}</span><div class="body">${body}</div></div>`;
}

async function runAbsJob() {
  stopPolling();
  setActive(null); clearView();
  let st;
  try { st = await api(`/api/abstools/${absJob}`, "POST"); }
  catch (e) { return message(`Couldn't start: ${ABS_JOBS[absJob].title}`, e.message, e.log, openAbs); }
  renderAbsJob(st);
  poll = setInterval(async () => {
    try { st = await api("/api/abstools"); } catch (e) { return; }
    renderAbsJob(st);
    if (!st.running) stopPolling();
  }, 1000);
}

// Live view: one open session, read-only, for wiggle tests and the wheel sensors.
const WHEEL_GRID = ["front left", "front right", "rear left", "rear right"];
function renderLive(st) {
  const live = st.mode === "watch" ? st.live : null, go = $("#abslive-go");
  go.textContent = st.running ? "Stop" : "Start";
  let status;
  if (st.running && !live) {
    const last = st.progress.length ? humanProgress(st.progress[st.progress.length - 1]) : "Waking the ABS unit";
    status = `${last}. ${st.elapsed ? clock(st.elapsed) + " so far, " : ""}up to a minute.`;
  } else if (st.running) {
    status = "Reading about every 1.5 s. Wiggle a plug or press the brake pedal and watch what changes.";
  } else {
    status = st.error ? `Stopped: ${st.error}` : "Stopped. Press Start to read again.";
  }
  $("#abslive-status").textContent = status;
  const ch = live && live.changes.length
    ? '<ul class="changes">' + live.changes.slice().reverse().map((c) =>
        `<li><span class="at">${esc(c.at)}</span><span class="${c.came ? "came" : "went"}">${c.came ? "came" : "went"}</span>` +
        `<span><b>${esc(c.code)}</b> ${esc(c.text)}</span></li>`).join("") + "</ul>"
    : '<p class="note">None yet. A fault that comes or goes while you wiggle a plug shows here.</p>';
  $("#abslive-faults").innerHTML = "<h3>Current faults</h3>" +
    (live && live.current ? faultList({ faults: live.current }) : '<p class="note">Waiting for the first reading.</p>') +
    '<h3 style="margin-top:12px">Changes</h3>' + ch;
  const sensors = live && live.sensors;
  const speeds = (live && live.speeds) || [];
  $("#abslive-wheels").innerHTML = "<h3>Wheel speed sensors</h3>" + (sensors
    ? '<div class="wheels">' + WHEEL_GRID.map((w) => {
        const s = sensors.find((x) => x.wheel === w), v = speeds.find((x) => x.wheel === w);
        return `<div class="wheel${s && !s.ok ? " warn" : ""}${v && v.turning ? " turning" : ""}"><small>${esc(w)}</small>` +
          `<b>${s ? s.volts.toFixed(2) + " V" : "-"}</b><span class="spin"><span>${v ? (v.turning ? "turning" : "still") : ""}</span>` +
          `<span class="turned">${v && v.turned ? "has turned" : ""}</span></span></div>`;
      }).join("") + "</div>" +
      '<p class="note" style="font-size:13px;margin-top:6px">2.0 to 2.4 V at rest is normal. Turn each wheel and check ' +
      "it gets marked. The wheel order is from Discovery 2 notes.</p>"
    : '<p class="note">Waiting.</p>');
  const sw = live ? live.switches.map((x) =>
    `<div class="kv"><span>Switches ${esc(x.lid)}${x.flipped.length ? `, changed: ${esc(x.flipped.join(", "))}` : ""}</span>` +
    `<b class="bitsraw">${esc(x.raw)}</b></div>`).join("") : "";
  $("#abslive-misc").innerHTML = (live
    ? `<div class="kv"><span>Battery, as the ABS unit sees it</span><b>${live.supply != null ? live.supply.toFixed(1) + " V" : "-"}</b></div>` +
      sw + '<p class="note" style="font-size:13px;margin-top:4px">A bit that changes when you press the brake pedal ' +
      "is probably the shuttle valve switch.</p>"
    : '<p class="note">Waiting.</p>');
}
async function startLive() {
  stopPolling();
  try { renderLive(await api("/api/abstools/watch", "POST")); liveOn = true; }
  catch (e) { return message("Couldn't start the live view", e.message, e.log, openAbs); }
  poll = setInterval(async () => {
    let st;
    try { st = await api("/api/abstools"); } catch (e) { return; }
    if (st.mode === "watch") renderLive(st);
    if (!st.running) { liveOn = false; stopPolling(); }
  }, 1000);
}
async function openAbsLive() {
  setActive(null); clearView();
  show("abslive");
  $("#abslive-faults").innerHTML = $("#abslive-wheels").innerHTML = $("#abslive-misc").innerHTML = "";
  await startLive();
}
async function toggleLive() {
  if (liveOn) {
    liveOn = false;
    try { await api("/api/abstools/stop", "POST"); } catch (e) {}
  } else {
    await startLive();
  }
}

/* ---- ECU info ---- */
// Identification as Nanocom shows it (decode from Ekaitza_Itzali's Td5 tool). Read once, kept on the Pi.
function ecuLamp(st) {
  if (!st) return ["", "Not read"];
  if (st.running) return ["check busy", "Reading"];
  const s = st.saved;
  if (s) return ["", (s.info && s.info.family) || "Read"];
  return st.error ? ["check", "No answer"] : ["", "Not read"];
}
const FAMILY = {
  NNN: "NNN is the later Td5 ECU, the one most Td5 remaps and tune files are for.",
  MSB: "MSB is the early Td5 ECU. Most Td5 remaps and tune files are for the later NNN, not this one.",
};
const FAMILY_FROM = {
  "part number": "Going by its part number.",
  "VIN answer": "Going by how it answered the VIN read, which is how Ekaitza tells them apart.",
};
// Land Rover's own Td5 tune names are an s, four letters and three digits (sutzp005, suhdr009,
// svtnp006, sttlp009 ...). These ones owners have reported as stock maps on AULRO and Defender2.
const LR_TUNE = /^s[a-z]{4}\d{3}$/i;
const SEEN_STOCK = new Set(["sutzp004", "sutzp005", "suhdr009", "svtnp006", "svdhg003", "svdxe008", "sttlp009", "sthle022"]);
function remapHint(i) {
  const names = [i.config_tune, i.fuel_tune].filter(Boolean);
  if (!names.length) return "";
  let p;
  const odd = names.filter((n) => !LR_TUNE.test(n));
  if (odd.length) {
    p = `${odd.map(esc).join(" and ")} ${odd.length > 1 ? "don't" : "doesn't"} look like a Land Rover name ` +
      "(theirs are an s, four letters and three digits, like sutzp005), so it has very likely been remapped.";
  } else {
    p = (names.every((n) => SEEN_STOCK.has(n.toLowerCase())) ? "Both are names owners have reported as stock Land Rover maps. "
      : "Both look like Land Rover's own names. ") + "That suggests a standard map, but a tuner can keep a stock name.";
  }
  if (i.family === "MSB") p += " An MSB's chip can't be rewritten through the diagnostic socket, so a remap means a " +
    "swapped chip: the sure check is opening the ECU to see if the chip sits in a socket. A tuning box on the wiring wouldn't show here either.";
  else if (i.family === "NNN") p += " An NNN can be flashed through the socket, so the sure check is reading the whole map " +
    "with a Nanocom and comparing it with a stock one. A tuning box on the wiring wouldn't show here either.";
  return `<p class="hint">${p}</p>`;
}
function ecuRows(i) {
  const missing = '<span class="muted">Not reported</span>';
  const row = (k, v, fallback) => `<dt>${k}</dt><dd>${v ? esc(v) : fallback || missing}</dd>`;
  return row("Map (config tune)", i.config_tune) + row("Fuel tune", i.fuel_tune) +
    row("Homologation", i.homologation) +
    row("Part number", i.part_number, '<span class="muted">Not reported: check the label on the ECU</span>') +
    (i.vin ? row("VIN in the ECU", i.vin) : "");
}
function renderEcu(st) {
  const box = $("#ecu-out"), raw = $("#ecu-raw"), rawWrap = $("#ecu-raw-wrap");
  const s = st.saved;
  $("#ecu-run").disabled = st.running;
  $("#ecu-run").textContent = st.running ? "Reading…" : s || st.error ? "Read again" : "Read";
  rawWrap.hidden = true;
  if (!st.running && !st.error && !s) { box.hidden = true; return; }
  const [cls, word] = st.error && !st.running ? ["check", "No answer"] : ecuLamp(st);
  let body = "";
  if (st.running) {
    body = '<p class="lead">Talking to the engine ECU</p><p class="fine">Two or three reads, then it lets go of the ' +
      "cable. If openhood was running it has stopped, as one thing uses the cable at a time: press Gauges to start it again.</p>";
  } else {
    if (st.error) {
      body += `<p class="lead">${esc(st.error)}</p><p class="fine">Nothing was changed.` +
        (s ? " Below is the last answer it kept." : "") + "</p>";
      if (st.log) { rawWrap.hidden = false; raw.textContent = st.log; }
    }
    if (s) {
      const fam = s.info && s.info.family;
      body += `<dl class="ecu-list">${ecuRows(s.info || {})}</dl>` + remapHint(s.info || {}) +
        `<p class="fine">${fam ? esc(FAMILY[fam]) + " " + esc(FAMILY_FROM[s.info.family_from] || "") + " " : ""}` +
        `Read ${esc(s.read_at)} with ${esc(s.via)}.</p>`;
      if (!st.error) {
        rawWrap.hidden = false;
        raw.textContent = Object.entries(s.raw || {}).map(([k, v]) => `${k}: ${v}`).join("\n");
      }
    }
  }
  box.hidden = false;
  box.innerHTML = `<span class="lamp ${cls}">${esc(word)}</span><div class="body">${body}</div>`;
}
async function openEcu() {
  stopPolling(); show("ecu");
  try { renderEcu(await api("/api/ecuinfo")); } catch (e) {}
}
async function runEcu() {
  stopPolling();
  setActive(null); clearView();
  try { renderEcu(await api("/api/ecuinfo", "POST")); }
  catch (e) { return message("Couldn't read the ECU info", e.message, e.log, openEcu); }
  poll = setInterval(async () => {
    let st;
    try { st = await api("/api/ecuinfo"); } catch (e) { return; }
    renderEcu(st);
    if (!st.running) stopPolling();
  }, 1000);
}

/* ---- gauges ---- */
// openhood reads the engine ECU (read-only) and streams its values. The launcher relays them,
// drops impossible readings, and adds pedal tracks 2 and 3 from openhood's raw log.
// Ranges and warning points are openhood's own for the Td5 (rpm 4,200, boost 1.42 bar, 105 °C).
const SWEEP = [-120, 120];  // degrees from 12 o'clock
const TACH = { max: 5000, red: 4200 };
const ARCS = {
  boost: { id: "#g-boost", label: "Boost", unit: "bar", min: 0, max: 1.6, hot: 1.42, dec: 2, peak: "boostPeak" },
  coolant: { id: "#g-coolant", label: "Coolant", unit: "°C", min: 40, max: 120, hot: 105, dec: 0 },
};
const TILES = {
  speed: { conv: (v) => v * 0.621371, dec: 0 },
  // Running, a charging vehicle reads about 13.5 to 14.4 V; under 13 V with the engine going points at
  // the alternator or its wiring (and low voltage upsets the ABS unit and the injector balance).
  battery: { dec: 1, warn: (v, vals) => v < 12 || notCharging(v, vals),
             label: (v, vals) => (notCharging(v, vals) ? "Not charging?" : "Battery") },
  airTemp: { dec: 0, warn: (v) => v > 60 },
  fuelTemp: { dec: 0, warn: (v) => v > 80 },
};
const notCharging = (v, vals) => num(vals.rpm) && vals.rpm > 500 && v < 13;
const NS = "http://www.w3.org/2000/svg";
const pt = (cx, cy, r, deg) => { const a = (deg - 90) * Math.PI / 180; return [cx + r * Math.cos(a), cy + r * Math.sin(a)]; };
const angle = (f) => SWEEP[0] + Math.min(Math.max(f, 0), 1) * (SWEEP[1] - SWEEP[0]);
function arc(cx, cy, r, a0, a1) {
  const [x0, y0] = pt(cx, cy, r, a0), [x1, y1] = pt(cx, cy, r, a1);
  return `M${x0.toFixed(1)} ${y0.toFixed(1)} A${r} ${r} 0 ${a1 - a0 > 180 ? 1 : 0} 1 ${x1.toFixed(1)} ${y1.toFixed(1)}`;
}
function svgEl(tag, attrs, parent, text) {
  const el = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  if (text !== undefined) el.textContent = text;
  parent.appendChild(el);
  return el;
}
const num = (v) => typeof v === "number" && isFinite(v);
const signed = (v) => `${v > 0 ? "+" : ""}${Math.round(v)}`;

// Kept while the launcher page is open: peaks, and distance and fuel for the average.
const sess = { rpmPeak: null, boostPeak: null, miles: 0, litres: 0, lastT: null, fuelStuckSince: null };
function resetSession() { Object.assign(sess, { rpmPeak: null, boostPeak: null, miles: 0, litres: 0, lastT: null }); }

// Balance chart geometry: zero line at y 92, 6.5 px per count, ±12 shown.
const BAL = { mid: 92, px: 6.5, lim: 12, x0: 50, col: 76 };

let gaugesBuilt = false;
function buildGauges() {
  if (gaugesBuilt) return;
  gaugesBuilt = true;
  const t = $("#tach");
  svgEl("circle", { cx: 200, cy: 200, r: 192, class: "dial-face" }, t);
  svgEl("path", { d: arc(200, 200, 176, angle(TACH.red / TACH.max), SWEEP[1]), class: "dial-red", "stroke-width": 14 }, t);
  for (let v = 0; v <= TACH.max; v += 250) {
    const a = angle(v / TACH.max), major = v % 1000 === 0, half = v % 500 === 0;
    const [x0, y0] = pt(200, 200, 182, a), [x1, y1] = pt(200, 200, major ? 150 : half ? 160 : 168, a);
    svgEl("line", { x1: x0, y1: y0, x2: x1, y2: y1, class: "dial-tick", "stroke-width": major ? 6 : half ? 4 : 2.5 }, t);
    if (major) { const [nx, ny] = pt(200, 200, 124, a); svgEl("text", { x: nx, y: ny, class: "dial-num", "font-size": 36 }, t, v / 1000); }
  }
  // Straight below the hub is the one place the needle never sweeps, so the scale note sits there.
  svgEl("text", { x: 200, y: 254, class: "dial-unit", "font-size": 15 }, t, "× 1000");
  t.tachVal = svgEl("text", { x: 200, y: 334, class: "dial-val", "font-size": 50 }, t, "-");
  svgEl("text", { x: 200, y: 362, class: "dial-unit", "font-size": 16 }, t, "rpm");
  t.peak = svgEl("path", { d: "M200 30 L190 9 L210 9 Z", class: "peak" }, t);  // peak marker on the rim
  t.peak.style.transformOrigin = "200px 200px";
  const needle = svgEl("g", { class: "needle" }, t);
  svgEl("path", { d: "M195 226 L205 226 L201.6 40 L198.4 40 Z", fill: "#2d3e33" }, needle);
  svgEl("circle", { cx: 200, cy: 200, r: 15, fill: "#2d3e33" }, t);
  svgEl("circle", { cx: 200, cy: 200, r: 5, fill: "#ffffff" }, t);
  t.needle = needle;
  needle.style.transform = `rotate(${SWEEP[0]}deg)`;
  for (const g of Object.values(ARCS)) {
    const s = $(g.id), f = (v) => (v - g.min) / (g.max - g.min);
    svgEl("path", { d: arc(100, 96, 74, SWEEP[0], SWEEP[1]), class: "dial-track", "stroke-width": 16 }, s);
    svgEl("path", { d: arc(100, 96, 90, angle(f(g.hot)), SWEEP[1]), class: "dial-red", "stroke-width": 5 }, s);
    s.fill = svgEl("path", { d: arc(100, 96, 74, SWEEP[0], SWEEP[1]), class: "dial-fill", "stroke-width": 16,
                             pathLength: 100, "stroke-dasharray": "0 100" }, s);
    if (g.peak) {
      s.peak = svgEl("line", { x1: 100, y1: 4, x2: 100, y2: 26, class: "peak-line" }, s);
      s.peak.style.transformOrigin = "100px 96px";
    }
    s.val = svgEl("text", { x: 100, y: 104, class: "dial-val", "font-size": 38 }, s, "-");
    svgEl("text", { x: 100, y: 128, class: "dial-unit", "font-size": 14 }, s, g.unit);
    const [ax, ay] = pt(100, 96, 74, SWEEP[0]), [bx, by] = pt(100, 96, 74, SWEEP[1]);
    svgEl("text", { x: ax, y: ay + 26, class: "dial-end", "font-size": 13 }, s, g.min);
    svgEl("text", { x: bx, y: by + 26, class: "dial-end", "font-size": 13 }, s, g.max);
    svgEl("text", { x: 100, y: 166, class: "dial-lbl", "font-size": 16 }, s, g.label);
    s.cfg = g; s.frac = f;
  }
  // Injector balance: a band for the normal ±4, bars growing up or down from zero.
  const b = $("#ec-balance"), y = (c) => BAL.mid - c * BAL.px, right = BAL.x0 + 5 * BAL.col;
  svgEl("rect", { x: BAL.x0, y: y(4), width: 5 * BAL.col, height: 8 * BAL.px, fill: "#e8ece7" }, b);
  for (const c of [BAL.lim, -BAL.lim]) {
    svgEl("line", { x1: BAL.x0, y1: y(c), x2: right, y2: y(c), stroke: "#b5beb4", "stroke-width": 1.5, "stroke-dasharray": "4 5" }, b);
  }
  svgEl("line", { x1: BAL.x0, y1: BAL.mid, x2: right, y2: BAL.mid, stroke: "#2d3e33", "stroke-width": 2 }, b);
  for (const [c, label] of [[BAL.lim, "+12"], [4, "+4"], [0, "0"], [-4, "-4"], [-BAL.lim, "-12"]]) {
    svgEl("text", { x: BAL.x0 - 8, y: y(c) + 5, "text-anchor": "end", "font-size": 13, fill: "#56615a" }, b, label);
  }
  b.bars = [];
  for (let i = 0; i < 5; i++) {
    const cx = BAL.x0 + BAL.col / 2 + i * BAL.col;
    const rect = svgEl("rect", { x: cx - 18, y: BAL.mid, width: 36, height: 0, rx: 4, fill: "#2d3e33" }, b);
    const val = svgEl("text", { x: cx, y: BAL.mid - 8, "text-anchor": "middle", "font-size": 16, "font-weight": 800, fill: "#2d3e33" }, b, "-");
    svgEl("text", { x: cx, y: 190, "text-anchor": "middle", "font-size": 14, "font-weight": 700, fill: "#56615a" }, b, `Cyl ${i + 1}`);
    b.bars.push({ rect, val });
  }
}

function litresPerHour(v) {
  // The ECU's injected fuel is mg per stroke for one cylinder; five cylinders each inject once
  // every two revolutions. Diesel is about 0.835 kg a litre. It's what the ECU asks for, not a
  // measured flow, so it's an estimate.
  if (!num(v.fuel) || !num(v.rpm)) return null;
  return v.fuel * 5 * (v.rpm / 2) * 60 / 1e6 / 0.835;
}
const mph = (v) => (num(v.speed) ? v.speed * 0.621371 : null);
const UK_GALLON = 4.54609;

function accumulate(v) {
  const now = performance.now() / 1000, lph = litresPerHour(v), m = mph(v);
  if (sess.lastT !== null && lph !== null && m !== null) {
    const dt = Math.min(now - sess.lastT, 2);
    sess.miles += m * dt / 3600;
    sess.litres += lph * dt / 3600;
  }
  sess.lastT = now;
  if (num(v.rpm)) sess.rpmPeak = Math.max(sess.rpmPeak ?? 0, v.rpm);
  if (num(v.boost)) sess.boostPeak = Math.max(sess.boostPeak ?? -1, v.boost);
  if (v.fuelTemp === 60) sess.fuelStuckSince ??= now;
  else if (num(v.fuelTemp)) sess.fuelStuckSince = null;
}

function setTile(id, value, opts = {}) {
  const el = $(id);
  el.querySelector(".v").textContent = value;
  if (opts.unit !== undefined) el.querySelector(".u").textContent = opts.unit;
  if (opts.small !== undefined) el.querySelector(".s").textContent = opts.small;
  el.classList.toggle("warn", !!opts.warn);
}

function setGaugeValues(vals) {
  const t = $("#tach"), rpm = vals.rpm;
  t.needle.style.transform = `rotate(${angle(num(rpm) ? rpm / TACH.max : 0)}deg)`;
  t.tachVal.textContent = num(rpm) ? Math.round(rpm).toLocaleString("en-GB") : "-";
  t.tachVal.classList.toggle("hot", num(rpm) && rpm >= TACH.red);
  t.peak.style.visibility = sess.rpmPeak ? "visible" : "hidden";
  if (sess.rpmPeak) t.peak.style.transform = `rotate(${angle(sess.rpmPeak / TACH.max)}deg)`;
  for (const [key, g] of Object.entries(ARCS)) {
    const s = $(g.id), v = vals[key], hot = num(v) && v >= g.hot;
    s.fill.setAttribute("stroke-dasharray", `${num(v) ? Math.min(Math.max(s.frac(v), 0), 1) * 100 : 0} 100`);
    s.fill.style.opacity = num(v) && s.frac(v) > 0 ? 1 : 0;  // no round-cap dots on an empty gauge
    s.fill.classList.toggle("hot", hot);
    s.val.textContent = num(v) ? v.toFixed(g.dec) : "-";
    s.val.classList.toggle("hot", hot);
    if (s.peak) {
      const p = sess[g.peak];
      s.peak.style.visibility = num(p) && s.frac(p) > 0 ? "visible" : "hidden";
      if (num(p)) s.peak.style.transform = `rotate(${angle(s.frac(p))}deg)`;
    }
  }
  for (const [key, c] of Object.entries(TILES)) {
    const v = vals[key];
    setTile(`#t-${key}`, num(v) ? (c.conv ? c.conv(v) : v).toFixed(c.dec) : "-", { warn: num(v) && !!c.warn && c.warn(v, vals) });
    if (c.label) $(`#t-${key} .k`).textContent = num(v) ? c.label(v, vals) : "Battery";
  }
  $("#p-brake").classList.toggle("on", vals.brake === 1);
  $("#p-clutch").classList.toggle("on", vals.clutch === 1);
  // fuel use: mpg on the move, litres an hour when standing
  const lph = litresPerHour(vals), m = mph(vals);
  const avg = sess.miles >= 0.5 && sess.litres > 0 ? sess.miles / (sess.litres / UK_GALLON) : null;
  let big = "-", unit = "", small = "";
  if (lph !== null && m !== null && m >= 5) {
    const mpg = lph > 0.05 ? m / (lph / UK_GALLON) : Infinity;
    big = mpg > 99 ? "99+" : mpg.toFixed(0); unit = "mpg"; small = `${lph.toFixed(1)} L/h`;
  } else if (lph !== null) { big = lph.toFixed(1); unit = "L/h"; }
  if (avg !== null) small += `${small ? ", " : ""}average ${avg.toFixed(0)} mpg`;
  setTile("#t-fueluse", big, { unit, small });
}

function renderCheck(v, dropped) {
  // injector balance
  const b = $("#ec-balance"), bal = [1, 2, 3, 4, 5].map((n) => v[`balance${n}`]);
  bal.forEach((val, i) => {
    const { rect, val: label } = b.bars[i];
    if (!num(val)) { rect.setAttribute("height", 0); label.textContent = "-"; label.setAttribute("y", BAL.mid - 8); return; }
    const c = Math.max(-BAL.lim, Math.min(BAL.lim, val)), h = Math.abs(c) * BAL.px;
    rect.setAttribute("y", c >= 0 ? BAL.mid - h : BAL.mid);
    rect.setAttribute("height", h);
    rect.setAttribute("fill", Math.abs(val) > 4 ? "#f0a020" : "#2d3e33");
    label.textContent = signed(val);
    label.setAttribute("y", c >= 0 ? BAL.mid - h - 7 : BAL.mid + h + 17);
  });
  const out = bal.map((val, i) => [val, i + 1]).filter(([val]) => num(val) && Math.abs(val) > 4).map(([, n]) => n);
  const not = [];
  if (num(v.coolant) && v.coolant < 80) not.push("the engine isn't warm yet");
  if (num(v.rpm) && v.rpm > 1000) not.push("it isn't idling");
  let note, warn = false;
  if (!bal.some(num)) note = "No balance readings yet. Read them warm and idling.";
  else if (not.length) note = `Best read warm at a steady idle. Right now ${not.join(" and ")}.`;
  else if (!out.length) note = "All five are within ±4, so the injectors are evenly matched.";
  else {
    warn = true;
    note = `Cylinder${out.length > 1 ? "s" : ""} ${out.join(", ")} ${out.length > 1 ? "are" : "is"} outside ±4. If ` +
      `${out.length > 1 ? "they stay" : "it stays"} there at a warm idle, that injector or its wiring is worth a look. ` +
      "A weak battery can upset these figures too.";
  }
  const bn = $("#ec-balance-note"); bn.textContent = note; bn.classList.toggle("warn", warn);

  // accelerator pedal: track 1 rises as the pedal goes down, track 2 mirrors it, track 3 follows track 2
  const t1 = v.pedal, t2 = v.pedal2, t3 = v.pedal3, sup = v.pedalSupply, msgs = [];
  const supBad = num(sup) && (sup < 4.9 || sup > 5.1);
  const mirrorBad = num(t1) && num(t2) && Math.abs(t1 + t2 - 5) > 0.5;
  // Early (EU2, MSB) Td5 ECUs don't use track 3 and report 0 (discovery2-diag's notes), so a
  // track 3 sitting at 0 isn't a fault and isn't checked.
  const t3unused = num(t3) && t3 < 0.1;
  const followBad = num(t2) && num(t3) && !t3unused && Math.abs(t3 - t2) > 0.3;
  if (supBad) msgs.push("The supply should stay between 4.9 and 5.1 V. Check the pedal's plug and wiring.");
  if (mirrorBad) msgs.push("Tracks 1 and 2 should mirror each other, adding up to about 5 V.");
  if (followBad) msgs.push("Track 3 should stay close to track 2.");
  const tracks = { pedal: [t1, 5, mirrorBad], pedal2: [t2, 5, mirrorBad], pedal3: [t3, 5, followBad], pedalSupply: [sup, 5.5, supBad] };
  for (const [key, [val, full, bad]] of Object.entries(tracks)) {
    const el = $(`#tr-${key}`);
    el.querySelector("i").style.width = num(val) ? `${Math.min(val / full, 1) * 100}%` : "0";
    el.querySelector(".v").textContent = num(val) ? `${val.toFixed(2)} V` : "-";
    el.classList.toggle("warn", !!bad);
  }
  const pn = $("#ec-pedal-note");
  pn.classList.toggle("warn", msgs.length > 0);
  pn.textContent = msgs.length ? msgs.join(" ")
    : !num(t1) ? "No pedal readings yet. Ignition on is enough; the engine doesn't need to run."
    : !num(t2) || !num(t3) ? "Tracks 2 and 3 weren't in this engine ECU's reply, so only track 1 and the supply are shown."
    : t3unused ? "Tracks 1 and 2 agree. Track 3 reads 0, which is normal on early (EU2) Td5 engine ECUs, so it isn't checked. Press the pedal slowly to the floor and back: tracks 1 and 2 should move smoothly, with no jumps."
    : "The tracks agree. Press the pedal slowly to the floor and back: each one should move smoothly, with no jumps.";

  // tiles
  setTile("#e-idle", num(v.idleError) ? signed(v.idleError) : "-");
  const ft = v.fuelTemp, ct = v.coolant, now = performance.now() / 1000;
  let fc = "-", fcSmall = "Once warm, fuel runs about 10° below the coolant.", fcWarn = false;
  if (num(ft) && num(ct)) {
    fc = `${ft.toFixed(0)}° fuel, ${ct.toFixed(0)}° coolant`;
    if (sess.fuelStuckSince !== null && now - sess.fuelStuckSince >= 60) {
      fcWarn = true;
      fcSmall = "Fuel has sat at exactly 60° for a minute. That's the engine ECU's stand-in value when the sensor fails, so check the sensor and its plug.";
    } else if (ct < 75) fcSmall = "Check again once the engine is warm: fuel should then run about 10° below the coolant.";
    else if (ft > ct + 5) { fcWarn = true; fcSmall = "Fuel is hotter than the coolant, which is unusual. Check the fuel temperature sensor."; }
    else if (ct - ft > 25) fcSmall = `${(ct - ft).toFixed(0)}° below the coolant. Fuel warms more slowly; after a longer run it should settle about 10° below.`;
    else fcSmall = `${(ct - ft).toFixed(0)}° below the coolant. About 10° below is normal.`;
  }
  setTile("#e-fuelcool", fc, { small: fcSmall, warn: fcWarn });
  setTile("#e-peaks", sess.rpmPeak ? `${Math.round(sess.rpmPeak).toLocaleString("en-GB")} rpm` : "-",
          { small: num(sess.boostPeak) && sess.boostPeak > -1 ? `${sess.boostPeak.toFixed(2)} bar boost` : "" });
  setTile("#e-maf", num(v.maf) ? v.maf.toFixed(0) : "-",
          { small: num(v.mafVolts) ? `Sensor ${v.mafVolts.toFixed(2)} V (unconfirmed)` : "" });
  setTile("#e-fuel", num(v.fuel) ? v.fuel.toFixed(1) : "-");
  setTile("#e-map", num(v.mapKpa) ? v.mapKpa.toFixed(0) : "-",
          { small: num(v.ambientKpa) ? `Outside air ${v.ambientKpa.toFixed(0)} kPa` : "" });
  setTile("#e-wg", num(v.wastegate) ? v.wastegate.toFixed(0) : "-");
  setTile("#e-dropped", String(dropped || 0), { warn: dropped > 20 });
}

function gaugeState(text, cls) {
  const el = $("#g-state");
  el.className = "state" + (cls ? " " + cls : "");
  el.textContent = text;
}

let gPage = "drive";
function showGaugePage(p) {
  gPage = p;
  $("#g-drive").hidden = p !== "drive";
  $("#g-check").hidden = p !== "check";
  document.querySelectorAll("[data-gpage]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.gpage === p)));
}

let recWas = null, recBusy = false, markNames = [], markedAt = 0;
function closeRecPickers() { $("#rec-pick").hidden = true; $("#mark-pick").hidden = true; }
function savedMessage(r, g) {
  closeRecPickers();
  const h = lastHealth, ip = h && h.net.ips[0];
  const why = r.reason && r.reason !== "Stopped." ? `${r.reason} ` : "";
  const rows = `${r.file} has ${r.rows.toLocaleString("en-GB")} rows`;
  const what = r.diagnostic
    ? `${rows}, and ${r.diagnostic} has every message to and from the engine ECU, for testing. Both are in ${g.log_dir} on the Pi.`
    : `${rows}, in ${g.log_dir} on the Pi.`;
  const marks = r.marks ? ` It has ${r.marks} mark${r.marks === 1 ? "" : "s"}.` : "";
  message(r.diagnostic ? "Diagnostic data saved" : r.rows ? "Recording saved" : "Recording ended",
    `${why}${what}${marks} To copy ${r.diagnostic ? "them" : "it"} to a USB stick, open History, then Storage, ` +
    "then Copy to USB. Or run this on your Mac:",
    ip ? `scp ${h.user}@${ip}:${g.log_dir}/${r.file.replace(/\.csv$/, "")}* ~/Downloads/` : `It's in ${g.log_dir} on the Pi.`,
    openGauges);
}
function renderRec(g) {
  const b = $("#g-rec"), r = g.recording;
  markNames = g.mark_names || markNames;
  b.classList.toggle("on", !!r);
  b.classList.toggle("diag", !!(r && r.diagnostic));
  if (!r) b.textContent = "Record";
  else b.innerHTML = `<span>Stop ${clock(r.seconds)}</span>` + (r.diagnostic ? "<small>Diagnostic data</small>" : "");
  b.disabled = recBusy || (!r && g.tool !== "ready");
  const m = $("#g-mark");
  m.hidden = !r;
  if (r) m.textContent = Date.now() - markedAt < 2500 ? `Marked ${r.marks}` : r.marks ? `Mark (${r.marks})` : "Mark";
  if (r) $("#mp-last").textContent = r.last_mark
    ? `Last mark: ${r.last_mark.n}, ${r.last_mark.label}, at ${clock(r.last_mark.seconds)}.` : "";
  else $("#mark-pick").hidden = true;
  // it ended by itself (openhood stopped, disk limit): say so
  if (recWas && !r && g.last_recording && !recBusy) savedMessage(g.last_recording, g);
  recWas = r;
}
async function toggleRecording() {
  if (recBusy) return;
  if (!recWas) { $("#rec-pick").hidden = false; return; }   // first, what to record
  recBusy = true;
  try {
    const g = await api("/api/gauges/record/stop", "POST");
    recWas = g.recording;
    recBusy = false;
    refreshHealth();  // the header's Rec lamp follows straight away
    if (g.last_recording) return savedMessage(g.last_recording, g);
    renderRec(g);
  } catch (e) {
    recBusy = false;
    message("Couldn't stop the recording", e.message, e.log, openGauges);
  }
}
async function startRecording(diagnostic) {
  $("#rec-pick").hidden = true;
  if (recBusy || recWas) return;
  recBusy = true;
  try {
    const g = await api("/api/gauges/record/start", "POST", { diagnostic });
    recWas = g.recording;
    recBusy = false;
    refreshHealth();
    renderRec(g);
  } catch (e) {
    recBusy = false;
    message("Couldn't start recording", e.message, e.log, openGauges);
  }
}
function openMarkPick() {
  if (!recWas) return;
  $("#mp-keys").innerHTML = markNames.map((n, i) => `<button type="button" data-i="${i}">${esc(n)}</button>`).join("");
  $("#mark-pick").hidden = false;
}
async function addMark(label) {
  $("#mark-pick").hidden = true;
  try {
    markedAt = Date.now();
    renderRec(await api("/api/gauges/record/mark", "POST", { label }));
  } catch (e) {
    markedAt = 0;
    message("Couldn't add the mark", e.message, e.log, openGauges);
  }
}

function renderGauges(g) {
  $("#g-retry").hidden = g.tool !== "exited";
  const f = $("#g-faults");
  f.hidden = !g.faults;
  if (g.faults) f.textContent = `${g.faults} fault${g.faults > 1 ? "s" : ""}`;
  const live = g.tool === "ready" && g.status === "connected" && g.age !== null && g.age < 4;
  const v = live ? g.values : {};
  if (live) accumulate(v); else sess.lastT = null;
  setGaugeValues(v);
  renderCheck(v, g.dropped);
  renderRec(g);
  if (g.tool === "exited") return gaugeState("openhood stopped. Check the cable, then try again.", "bad");
  if (g.tool !== "ready") return gaugeState(g.note || "Starting openhood…", "");
  if (g.status === "failed" && /last session open/.test(g.error || ""))
    return gaugeState("The engine ECU still has its last session open. Waiting for it to close…", "amber");
  if (g.status === "failed") return gaugeState(`No answer from the engine ECU${g.error ? `: ${g.error.replace(/\.$/, "")}` : ""}. Is the ignition on? Still trying.`, "amber");
  if (g.status === "lost") return gaugeState("Lost the engine ECU. Reconnecting…", "amber");
  if (g.status !== "connected") return gaugeState("Connecting to the engine ECU. Ignition on?", "");
  if (!live) return gaugeState("Connected, waiting for readings…", "amber");
  gaugeState("Live from the engine ECU, read-only", "ok");
}

async function openGauges() {
  stopPolling(); busy = false;
  setActive(null); clearView();
  buildGauges();
  show("gauges");
  showGaugePage(gPage);
  setGaugeValues({});
  renderCheck({}, 0);
  gaugeState("Starting openhood…", "");
  $("#g-retry").hidden = true;
  try { await api("/api/start/openhood", "POST"); }
  catch (e) { gaugeState(e.message, "bad"); $("#g-retry").hidden = false; return; }
  const tick = async () => {
    let g;
    try { g = await api("/api/gauges"); } catch (e) { return; }
    if (!$("#gauges").hidden) renderGauges(g);
  };
  await tick();
  poll = setInterval(tick, 250);
}

/* ---- fault codes: engine ECU and ABS, read and clear ---- */
// Each card shows its codes, or asks before a clear. "chain": Read both waits for the engine, then reads the ABS.
const fc = { engine: "list", abs: "list", chain: false };
const ENGINE_CLEAR = {
  points: [
    "Ignition on. The engine can be off or idling.",
    "It wipes the engine ECU's fault memory. It can't fix anything: a fault that's still there comes back, " +
      "some only once you drive.",
    "It reads the codes before and after, so you can see what went.",
  ],
  fine: "The same clear discovery2-diag's Dashboard sends, which a Defender Td5's engine ECU accepted. Up to 30 seconds.",
};

// With no air con fitted, the engine ECU always reports the air con fan and clutch drives as open
// loads, so then (and only then) they don't light the lamp.
const counted = (items) => (items || []).filter((f) => !(f.kind === "aircon" && vehicle.aircon === false));
function engList(items, cls) {
  if (!items || !items.length) return "<p>None.</p>";
  return '<ul class="faults eng">' + items.map((f) => `<li class="${cls}"><span>${esc(f.text)}</span></li>`).join("") + "</ul>";
}
// The fault list in the cards: the air con loads and the bits with no name each get one grey line.
function engineCodes(b) {
  if (!b) return "<p>Not read.</p>";
  const cur = b.current || [], sto = b.stored || [];
  let h = `<h3>Current faults</h3>${engList(counted(cur), "")}<h3>Stored faults</h3>${engList(counted(sto), "stored")}`;
  const ac = [...new Set([...cur, ...sto].filter((f) => f.kind === "aircon").map((f) => f.text))];
  if (ac.length && vehicle.aircon === false) {
    const where = [cur.some((f) => f.kind === "aircon") && "current", sto.some((f) => f.kind === "aircon") && "stored"]
      .filter(Boolean).join(" and ");
    h += `<p class="fine">Also set, ${where}: ${esc(ac.join(", "))}. Normal with no air con fitted, ` +
      "and they always come back, so they don't count.</p>";
  } else if (ac.length && vehicle.aircon === null) {
    h += '<p class="fine">No air con fitted? Then the air con faults are normal and always come back. ' +
      "Choose Not fitted under Your vehicle, on Home, and they won't count.</p>";
  }
  if (b.unnamed && b.unnamed.length)
    h += `<p class="fine">Set bits with no name: ${esc(b.unnamed.map((f) => f.text).join("; "))}. ` +
      "Nanocom shows these as invalid codes.</p>";
  return h;
}
function engineLamp(st) {
  if (!st) return ["", "Not read"];
  if (st.running) return ["check busy", st.mode === "clear" ? "Clearing" : "Reading"];
  if (st.error) return ["check", "No answer"];
  const r = st.result;
  if (!r) return ["", "Not read"];
  if (r.stopped) return ["check", "Stopped"];
  const b = r.mode === "clear" ? r.after : r.faults;
  if (!b) return ["check", "Read again"];
  if (counted(b.current).length) return ["fail", "Current faults"];
  if (counted(b.stored).length) return ["check", "Stored faults"];
  return ["pass", "No faults"];
}
function askBody(title, j) {
  return `<p class="lead">${esc(title)}</p><ol>${j.points.map((p) => `<li>${esc(p)}</li>`).join("")}</ol>` +
    `<p class="fine">${esc(j.fine)}</p>`;
}
const CONNECT_STEPS = {
  "clearing any stale link": "Closing any old link first",
  "waiting for the bus to settle": "Waiting for the line to go quiet",
  "response received, unlocking": "It answered, logging in",
  "session established": "Connected, reading",
};
function working(st, who, usual) {
  const p = st.progress && st.progress.length ? st.progress[st.progress.length - 1] : null;
  const last = p ? CONNECT_STEPS[p] || humanProgress(p) : `Waking the ${who}`;
  return `<p class="lead">${esc(last.replace("the ABS unit", "the " + who).replace("The ABS unit", "The " + who))}</p>` +
    (st.elapsed !== null && st.elapsed !== undefined ? `<p class="fine">${clock(st.elapsed)} so far. ${esc(usual)}</p>` : "");
}

function engineBody(st) {
  if (fc.engine === "ask") return askBody("Clear the engine fault codes?", ENGINE_CLEAR);
  if (!st) return "";
  if (st.running) return working(st, "engine ECU", st.mode === "clear" ? "Up to 30 seconds." : "Usually under 30 seconds.");
  const r = st.result;
  if (st.error) return `<p class="lead">${esc(st.error)}</p><p class="fine">${r && r.blocked ? "A request was blocked " +
    "before it reached the cable. " : ""}Nothing was changed. Check the ignition is on and the cable is in, then try again.</p>`;
  if (!r) return '<p class="note">Not read yet.</p>';
  if (r.stopped) return '<p class="lead">Stopped before it finished.</p><p class="fine">Press Read to see where it got to.</p>';
  if (r.mode === "read") return engineCodes(r.faults);
  const before = r.before || {}, after = r.after;
  if (r.refused) return `<p class="lead">The engine ECU refused the clear. Nothing was changed.</p>` +
    `<p class="fine">${esc(r.refused)}</p>` + engineCodes(before);
  if (!after) return `<p class="lead">${r.done ? "Cleared, but the read after it didn't come back." :
    "No reply to the clear, so it may or may not have cleared."}</p><p class="fine">Press Read to see.</p>`;
  const still = new Set((after.stored || []).map((f) => f.text));
  const gone = counted(before.stored).filter((f) => !still.has(f.text));
  const back = counted(after.stored);
  const lead = r.noreply ? "No reply to the clear, but this is what's there now."
    : back.length ? "Cleared, but these came straight back, so their cause is still there."
    : "The engine ECU cleared its fault codes.";
  return `<p class="lead">${esc(lead)}</p><h3>Gone</h3>${engList(gone, "stored")}` + engineCodes(after);
}

function absLampOf(src, st) {
  if (src === "check") return absLamp(st, "Not read");
  if (st.running) return ["check busy", "Clearing"];
  if (st.error || !st.result) return ["check", "No answer"];
  const cur = blockOf(st.result, "after", "current"), log = blockOf(st.result, "after", "logged");
  if (!cur) return ["check", "Read again"];
  return faultCount(cur) ? ["fail", "Current faults"] : faultCount(log) ? ["check", "Stored faults"] : ["pass", "No faults"];
}
// The ABS card shows whichever finished last: a check, or a clear.
function absSource(chk, tools) {
  const clear = tools && tools.mode === "clear" ? tools : null;
  if (clear && clear.running) return ["clear", clear];
  if (chk && chk.running) return ["check", chk];
  if (clear && (clear.result || clear.error) && !(chk && chk.finished && chk.finished > (clear.finished || 0))) return ["clear", clear];
  return ["check", chk];
}
function absBody(src, st) {
  if (fc.abs === "ask") return askBody("Clear the ABS codes?", ABS_JOBS.clear);
  if (!st) return "";
  if (st.running) return working(st, "ABS unit", src === "clear" ? "It can take up to a minute to answer." : "Three tries take about 1:30.");
  const r = st.result;
  const more = '<p class="fine">Hints, the live view and the pump run are on the ABS check screen.</p>';
  if (src === "check") {
    if (st.error) return `<p class="lead">${esc(st.error)}</p><p class="fine">Nothing was changed.</p>`;
    if (!r) return '<p class="note">Not read yet.</p>';
    if (r.blocked && r.blocked.length) return '<p class="lead">A request that isn\'t a read was blocked before it reached the cable. Nothing was changed.</p>';
    if (!r.answered) return '<p class="lead">The ABS unit didn\'t answer. Nothing was changed.</p><p class="fine">It stops ' +
      "answering once the vehicle has moved: turn the key off, then on, and try again.</p>";
    return `<h3>Current faults</h3>${faultList(r.current)}<h3>Stored faults</h3>${faultList(r.logged)}` + more;
  }
  if (st.error || !r) return `<p class="lead">${esc(st.error || "It stopped before it finished.")}</p><p class="fine">Nothing was changed.</p>`;
  const after = blockOf(r, "after", "current"), afterLog = blockOf(r, "after", "logged");
  const lists = `<h3>Current faults now</h3>${faultList(after)}<h3>Stored faults now</h3>${faultList(afterLog)}`;
  if (r.noreply) return '<p class="lead">The ABS unit didn\'t reply to the clear, so it may or may not have cleared.</p>' + lists;
  if (!r.done) return `<p class="lead">The ABS unit refused the clear. Nothing was changed.</p><p class="fine">${esc(r.refused || "")}</p>` + lists;
  const back = [...codes(after)];
  return `<p class="lead">${back.length ? "Cleared, but these came straight back, so their cause is still there."
    : "The ABS unit cleared its fault memory."}</p>` + lists +
    '<p class="fine">Turn the key off and on before driving. Some faults, like the pump ones, only come back once you drive off.</p>';
}

function fcButtons(card, busy) {
  if (fc[card] === "ask")
    return `<button type="button" class="btn primary" data-fc="${card}-clear"${busy ? " disabled" : ""}>Clear codes</button>` +
      `<button type="button" class="btn" data-fc="${card}-cancel">Cancel</button>`;
  return `<button type="button" class="btn" data-fc="${card}-read"${busy ? " disabled" : ""}>Read</button>` +
    `<button type="button" class="btn" data-fc="${card}-ask"${busy ? " disabled" : ""}>Clear codes</button>`;
}
function faultsLamp(eng, chk, tools) {
  const [src, st] = absSource(chk, tools);
  const lamps = [engineLamp(eng), st ? absLampOf(src, st) : ["", "Not read"]];
  if (lamps.some(([c]) => c.includes("busy"))) return ["check busy", "Reading"];
  const rank = (c) => ({ fail: 3, check: 2, pass: 1 }[c] || 0);
  return lamps.reduce((a, b) => (rank(b[0]) > rank(a[0]) ? b : a));
}

let fcBusy = false;
async function fcTick() {
  let eng = null, chk = null, tools = null;
  try { [eng, chk, tools] = await Promise.all(["/api/enginefaults", "/api/abscheck", "/api/abstools"].map((p) => api(p))); }
  catch (e) { return; }
  fcBusy = !!(eng.running || chk.running || tools.running);
  if (fc.chain && !eng.running) {
    fc.chain = false;
    if (!eng.error) return fcStart("/api/abscheck");
  }
  const [src, abs] = absSource(chk, tools);
  setLamp($("#fc-engine-lamp"), engineLamp(eng), "sm");
  setLamp($("#fc-abs-lamp"), absLampOf(src, abs), "sm");
  $("#fc-engine-body").classList.toggle("ask", fc.engine === "ask");
  $("#fc-abs-body").classList.toggle("ask", fc.abs === "ask");
  $("#fc-engine-body").innerHTML = engineBody(eng);
  $("#fc-abs-body").innerHTML = absBody(src, abs);
  $("#fc-engine-actions").innerHTML = fcButtons("engine", fcBusy);
  $("#fc-abs-actions").innerHTML = fcButtons("abs", fcBusy);
  reportButton("#fc-report", fcBusy || fc.chain ? null : latestSaved(eng, chk, tools));
  const both = $("#fc-both");
  both.disabled = fcBusy || fc.chain;
  both.textContent = fcBusy || fc.chain ? "Reading…" : "Read both";
}
async function fcStart(path) {
  setActive(null); clearView();
  try { await api(path, "POST"); }
  catch (e) { fc.chain = false; return message("Couldn't start", e.message, e.log, openFaults); }
  await fcTick();
}
async function openFaults() {
  stopPolling();
  fc.engine = fc.abs = "list"; fc.chain = false;
  show("faults");
  await fcTick();
  poll = setInterval(fcTick, 1000);
}
$("#faults").addEventListener("click", (ev) => {
  const b = ev.target.closest("[data-fc]");
  if (!b || b.disabled) return;
  const [card, act] = b.dataset.fc.split("-");
  if (act === "ask" || act === "cancel") { fc[card] = act === "ask" ? "ask" : "list"; return fcTick(); }
  fc[card] = "list";
  if (card === "engine") return fcStart(`/api/enginefaults/${act}`);
  return fcStart(act === "read" ? "/api/abscheck" : "/api/abstools/clear");
});
$("#fc-both").addEventListener("click", () => { fc.engine = fc.abs = "list"; fc.chain = true; fcStart("/api/enginefaults/read"); });

/* ---- Home lamps for the newer items ---- */
function benchLamp(st) {
  if (!st) return ["", "Not run"];
  if (st.running && !st.ready) return ["check busy", "Connecting"];
  if (st.busy) return ["check busy", "Running"];
  if (st.ready) return ["pass", "Connected"];
  return ["", st.results && st.results.length ? "Done" : "Not run"];
}
// Home: leaving a bench's screen disconnects it, so Home shows what was done, not the connection.
function benchHomeLamp(st) {
  if (st && st.busy) return ["check busy", "Running"];
  return ["", st && st.results && st.results.length ? "Done" : "Not run"];
}
function pumpLamp(t) {
  if (!t || t.mode !== "pump") return ["", "Not run"];
  if (t.running) return ["check busy", "Running"];
  const r = t.result;
  if (!r || t.error) return t.error ? ["check", "No answer"] : ["", "Not run"];
  if (r.done) return ["pass", "Sent"];
  if (r.refused === "standstill") return ["check", "Not run"];
  return ["check", r.noreply ? "No reply" : "Refused"];
}
function toolTabs(running) {
  if (running !== "openhood") ohPage = false;
  document.querySelectorAll("header [data-tool]").forEach((b) => {
    b.hidden = b.dataset.tool !== running || (running === "openhood" && !ohPage);
  });
}

/* ---- quick check: both fault reads, the battery and the coolant, then one summary ---- */
// The battery verdicts: about 12.4 V or more at rest is a charged battery, and 13.2 to 14.8 V
// with the engine running means the alternator is charging.
function batteryVerdict(v) {
  if (!v || v.volts === null || v.volts === undefined) return ["", "Not read", "No battery reading from the engine ECU."];
  const x = v.volts.toFixed(1);
  if ((v.rpm || 0) > 400) {
    if (v.volts < 13.2) return ["fail", "Not charging", `${x} V with the engine running: the alternator isn't charging. Check its belt, wiring and fuse.`];
    if (v.volts > 14.8) return ["fail", "Too high", `${x} V with the engine running: it's over-charging. The alternator's regulator is the usual cause.`];
    return ["pass", "Charging", `${x} V with the engine running.`];
  }
  if (v.volts < 12.0) return ["fail", "Flat", `${x} V with the engine off: the battery is flat or failing.`];
  if (v.volts < 12.4) return ["check", "Low", `${x} V with the engine off: give the battery a charge.`];
  return ["pass", "Good", `${x} V with the engine off.`];
}
const qc = { chain: null };
function qcRow(title, lamp, text, fine, btn) {
  return `<div class="qc-row"><h2>${esc(title)}</h2><span class="lamp ${lamp[0]}">${esc(lamp[1])}</span>` +
    `<div><p>${esc(text)}</p>${fine ? `<p class="fine">${esc(fine)}</p>` : ""}</div>` +
    (btn ? `<button type="button" class="btn" data-qc="${btn[0]}">${esc(btn[1])}</button>` : "<span></span>") + "</div>";
}
function faultSummary(cur, sto) {
  const n = (x) => (x === 1 ? "1 fault" : `${x} faults`);
  return cur || sto ? `${cur ? n(cur) + " there now" : "None there now"}, ${sto ? n(sto) + " stored" : "none stored"}.` : "No faults.";
}
function renderQuick(eng, chk, ecu) {
  const busy = !!(qc.chain || (eng && eng.running) || (chk && chk.running));
  const run = $("#qc-run");
  run.disabled = busy;
  run.textContent = busy ? "Reading…" : eng && eng.result ? "Run again" : "Run it";
  reportButton("#qc-report", busy ? null : latestSaved(eng, chk));
  const er = eng && eng.result, block = er && (er.mode === "clear" ? er.after : er.faults);
  const v = er && er.mode === "read" ? er.vitals : null;
  let engText = "Not read yet.", engFine = "";
  if (eng && eng.running) engText = "Reading the engine ECU…";
  else if (eng && eng.error) engText = eng.error;
  else if (block) {
    engText = faultSummary(counted(block.current).length, counted(block.stored).length);
    engFine = counted([...(block.current || []), ...(block.stored || [])]).map((f) => f.text).slice(0, 4).join("; ");
  }
  const ar = chk && chk.result;
  let absText = "Not read yet.", absFine = "", absL = absLamp(chk, "Not read");
  if (qc.chain === "engine") absText = "Waiting for the engine ECU.";
  else if (chk && chk.running) absText = "Waking the ABS unit. It can take a minute or more.";
  else if (chk && chk.error) absText = chk.error;
  else if (ar && !ar.answered) absText = "The ABS unit didn't answer. Turn the key off and on, then run it again.";
  else if (ar) {
    absText = faultSummary(faultCount(ar.current), faultCount(ar.logged));
    absFine = [...((ar.current && ar.current.faults) || []), ...((ar.logged && ar.logged.faults) || [])]
      .map((f) => `${f.code} ${f.text}`).filter((x, i, a) => a.indexOf(x) === i).slice(0, 3).join("; ");
  }
  const bat = v ? batteryVerdict(v) : eng && eng.running ? ["check busy", "Reading", "Reading…"] : ["", "Not read", "Read with the engine faults."];
  let cool = ["", "Not read"], coolText = "Read with the engine faults.";
  if (v && v.coolant !== null && v.coolant !== undefined) {
    cool = v.coolant >= 110 ? ["fail", "Hot"] : ["pass", "Normal"];
    coolText = `${Math.round(v.coolant)}°C, ${(v.rpm || 0) > 0 ? `engine at ${v.rpm} rpm` : "engine stopped"}.`;
  }
  const s = ecu && ecu.saved && ecu.saved.info;
  const ecuText = s ? [s.config_tune, s.fuel_tune].filter(Boolean).join(", ") || "Read" : "Not read yet.";
  $("#qc-list").innerHTML =
    qcRow("Engine faults", eng && eng.running ? ["check busy", "Reading"] : engineLamp(eng), engText, engFine, ["faults", "Details"]) +
    qcRow("ABS faults", chk && chk.running ? ["check busy", "Reading"] : absL, absText, absFine, ["abs", "Details"]) +
    qcRow("Battery", bat, bat[2], v ? "As the engine ECU reads it, with the key on." : "", null) +
    qcRow("Coolant", cool, coolText, "", null) +
    qcRow("ECU", ecuLamp(ecu), ecuText, s && s.family ? FAMILY[s.family] || "" : "", ["ecu", "Details"]);
}
async function qcTick() {
  let eng, chk, ecu;
  try { [eng, chk, ecu] = await Promise.all(["/api/enginefaults", "/api/abscheck", "/api/ecuinfo"].map((p) => api(p))); }
  catch (e) { return; }
  if (qc.chain === "engine" && !eng.running) {
    qc.chain = null;
    try { await api("/api/abscheck", "POST"); qc.chain = "abs"; chk = await api("/api/abscheck"); }
    catch (e) { /* shown in the ABS row */ }
  } else if (qc.chain === "abs" && !chk.running) {
    qc.chain = null;
  }
  renderQuick(eng, chk, ecu);
}
async function openQuick() {
  stopPolling();
  show("quick");
  await qcTick();
  poll = setInterval(qcTick, 1000);
}
async function runQuick() {
  setActive(null); clearView();
  try { await api("/api/enginefaults/read", "POST"); qc.chain = "engine"; }
  catch (e) { return message("Couldn't start the Quick check", e.message, e.log, openQuick); }
  await qcTick();
}

/* ---- benches: output tests on the engine ECU, and the ABS bleed ---- */
/* ---- History: every fault read and clear, saved as reports ---- */
// The Pi saves them by itself; this screen lists them, shows one, and makes PDFs and USB copies.
const hist = { id: null, list: [], vehicle: { reg: "" }, ask: false, busy: false };
function latestSaved(...states) {
  const ids = states.map((s) => s && s.saved).filter(Boolean).sort();
  return ids.length ? ids[ids.length - 1] : null;
}
function reportButton(sel, id) {
  const b = $(sel);
  b.hidden = !id;
  b.dataset.id = id || "";
}
function fmtWhen(t) {
  const d = new Date(t * 1000);
  return d.toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short", year: "numeric" }) +
    ", " + d.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
}
function unitText(name, u) {
  if (!u) return "";
  if (!u.current && !u.stored) return `${name}: no faults`;
  return `${name}: ` + [u.current && `${u.current} now`, u.stored && `${u.stored} stored`].filter(Boolean).join(", ");
}
function histDot(r) {
  const us = [r.engine, r.abs].filter(Boolean);
  if (us.some((u) => u.current)) return "fail";
  if (us.some((u) => u.stored)) return "check";
  return us.length ? "pass" : "";
}
function histItem(r) {
  const who = [r.reg, r.mileage !== null && r.mileage !== undefined && `${r.mileage.toLocaleString("en-GB")} miles`]
    .filter(Boolean).join(", ") || "No reg";
  const what = [unitText("Engine", r.engine), unitText("ABS", r.abs)].filter(Boolean).join(". ") +
    (r.jobs.some((k) => k.endsWith("_clear")) ? ". Cleared" : "");
  return `<li><button type="button" class="hist-item" data-hist="${esc(r.id)}" aria-current="${r.id === hist.id}">` +
    `<span class="dot ${histDot(r)}"></span><span><b>${esc(fmtWhen(r.started))}</b><span>${esc(who)}</span>` +
    `<span>${esc(what)}</span>${r.clock_ok ? "" : '<span class="warn">Time not confirmed</span>'}</span></button></li>`;
}
const currentReport = () => hist.list.find((r) => r.id === hist.id) || null;
function renderHistory() {
  if (!currentReport()) hist.id = hist.list.length ? hist.list[0].id : null;
  const reg = hist.vehicle.reg, plate = $("#hist-plate");
  plate.className = "plate" + (reg ? "" : " none");
  plate.textContent = reg || "None";
  $("#hist-list").innerHTML = hist.list.length ? hist.list.map(histItem).join("")
    : '<li class="note">Nothing saved yet.</li>';
  renderReport();
}
function renderReport() {
  const r = currentReport(), frame = $("#hist-frame");
  const src = r ? `/api/history/${r.id}/report?v=${encodeURIComponent([r.updated, r.reg, r.mileage].join("-"))}` : "";
  if (frame.dataset.src !== src) {
    frame.dataset.src = src;
    if (src) frame.src = src; else frame.removeAttribute("src");
  }
  frame.hidden = !r;
  $("#hist-empty").hidden = !!r;
  const off = hist.busy ? " disabled" : "";
  $("#hist-acts").innerHTML = !r ? "" : hist.ask
    ? '<button type="button" class="btn danger solid" data-ha="delete">Yes, delete this report</button>' +
      '<button type="button" class="btn" data-ha="cancel">Cancel</button>'
    : `<button type="button" class="btn" data-ha="reg"${off}>Reg</button>` +
      `<button type="button" class="btn" data-ha="mileage"${off}>Mileage</button>` +
      `<button type="button" class="btn" data-ha="pdf"${off}>Save PDF</button>` +
      `<button type="button" class="btn" data-ha="usb"${off}>Copy to USB</button>` +
      `<button type="button" class="btn danger" data-ha="ask"${off}>Delete</button>`;
}
async function loadHistory() {
  try {
    const d = await api("/api/history");
    hist.list = d.reports; hist.vehicle = d.vehicle;
  } catch (e) { $("#hist-msg").textContent = e.message; }
  renderHistory();
}
async function openHistory(id) {
  stopPolling();
  if (typeof id === "string" && id) hist.id = id;
  hist.ask = false;
  $("#hist-msg").textContent = "";
  show("history");
  await loadHistory();
}
async function histCall(path, working, body) {
  const msg = $("#hist-msg");
  hist.busy = true; msg.textContent = working; renderReport();
  try { return await api(path, "POST", body); }
  catch (e) { msg.textContent = e.message; return null; }
  finally { hist.busy = false; renderReport(); }
}
$("#hist-list").addEventListener("click", (ev) => {
  const b = ev.target.closest("[data-hist]");
  if (!b || hist.busy) return;
  hist.id = b.dataset.hist; hist.ask = false;
  $("#hist-msg").textContent = "";
  renderHistory();
});
$("#hist-acts").addEventListener("click", async (ev) => {
  const b = ev.target.closest("[data-ha]"), r = currentReport();
  if (!b || b.disabled || !r) return;
  const act = b.dataset.ha, msg = $("#hist-msg");
  if (act === "ask" || act === "cancel") { hist.ask = act === "ask"; return renderReport(); }
  if (act === "delete") {
    hist.ask = false;
    if (await histCall(`/api/history/${r.id}/delete`, "Deleting…")) { msg.textContent = "Deleted."; hist.id = null; }
    return loadHistory();
  }
  if (act === "reg" || act === "mileage") {
    const v = await keypad(act === "reg"
      ? { title: "Reg on this report", value: r.reg || "", mode: "reg" }
      : { title: "Mileage", value: r.mileage === null || r.mileage === undefined ? "" : String(r.mileage), mode: "num",
          note: "In miles, from the odometer." });
    if (v === null) return;
    if (await histCall(`/api/history/${r.id}/edit`, "Saving…", { [act]: v })) msg.textContent = "";
    return loadHistory();
  }
  const res = await histCall(`/api/history/${r.id}/${act}`, act === "pdf" ? "Making the PDF…"
    : "Making the PDF and copying it to the USB stick…");
  if (res) { msg.textContent = res.message; loadHistory(); }
});
$("#hist-reg-btn").addEventListener("click", async () => {
  const v = await keypad({ title: "Your reg", value: hist.vehicle.reg || "", mode: "reg",
                           note: "Goes on every new report, and on any saved report that has no reg yet." });
  if (v === null) return;
  try { await api("/api/vehicle", "POST", { reg: v }); $("#hist-msg").textContent = ""; }
  catch (e) { $("#hist-msg").textContent = e.message; }
  loadHistory();
});
$("#open-history").addEventListener("click", () => openHistory());
$("#qc-report").addEventListener("click", (ev) => openHistory(ev.currentTarget.dataset.id));
$("#fc-report").addEventListener("click", (ev) => openHistory(ev.currentTarget.dataset.id));

/* ---- Your vehicle: model, air con, rev counter and reg ---- */
function setVehicle(v) {
  if (!v) return;
  vehicle = v;
  const set = !!vehicle.model;
  $("#open-vehicle").classList.toggle("unset", !set);
  $("#veh-name").textContent = !set ? "Not set yet" :
    modelName() + (vehicle.aircon === true ? ", air con" : vehicle.aircon === false ? ", no air con" : "") +
    (vehicle.revcounter === false ? ", no rev counter" : "");
}
function renderVehiclePanel() {
  document.querySelectorAll("[data-model]").forEach((b) =>
    b.setAttribute("aria-pressed", String(b.dataset.model === vehicle.model)));
  for (const k of ["aircon", "revcounter"])
    document.querySelectorAll(`[data-${k}]`).forEach((b) =>
      b.setAttribute("aria-pressed", String(String(vehicle[k]) === b.dataset[k])));
  const plate = $("#veh-plate");
  plate.className = "plate" + (vehicle.reg ? "" : " none");
  plate.textContent = vehicle.reg || "None";
}
function openVehicle() {
  stopPolling();
  $("#veh-msg").textContent = "";
  renderVehiclePanel();
  show("vehicle");
}
async function saveVehicle(change) {
  const msg = $("#veh-msg");
  try {
    setVehicle(await api("/api/vehicle", "POST", change));
    msg.textContent = "Saved.";
    msg.classList.add("saved");
  } catch (e) {
    msg.textContent = e.message;
    msg.classList.remove("saved");
  }
  renderVehiclePanel();
}
$("#open-vehicle").addEventListener("click", openVehicle);
$("#vehicle .veh-rows").addEventListener("click", (ev) => {
  const m = ev.target.closest("[data-model]"), a = ev.target.closest("[data-aircon]"),
        r = ev.target.closest("[data-revcounter]");
  if (m) saveVehicle({ model: m.dataset.model });
  else if (a) saveVehicle({ aircon: a.dataset.aircon === "true" });
  else if (r) saveVehicle({ revcounter: r.dataset.revcounter === "true" });
});
$("#veh-reg-btn").addEventListener("click", async () => {
  const v = await keypad({ title: "Your reg", value: vehicle.reg || "", mode: "reg",
                           note: "Goes on every new report, and on any saved report that has no reg yet." });
  if (v !== null) saveVehicle({ reg: v });
});

/* ---- Storage: what the logs take up, and clearing them ---- */
const store = { ask: null, busy: false, data: null };
const STORE_ROWS = [
  ["history", "Fault history", (g) => `${g.count} report${g.count === 1 ? "" : "s"}, with any PDFs made of them.`, "Delete all"],
  ["drives", "Recorded drives", (g) => `${g.count} drive${g.count === 1 ? "" : "s"} recorded from the gauges` +
    (g.diagnostic ? `, ${g.diagnostic} with diagnostic data for testing.` : "."), "Delete all"],
  ["logs", "Tool logs", () => "What openhood and the Dashboard printed. One over 5 MB starts afresh by itself.", "Clear"],
  ["d2logs", "Dashboard raw logs", () => "Every message the Dashboard sent and got, kept by discovery2-diag.", "Clear"],
];
function size(n) {
  if (n < 1024) return `${n} B`;
  if (n < 1024 ** 2) return `${Math.round(n / 1024)} KB`;
  if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(1)} MB`;
  return `${(n / 1024 ** 3).toFixed(1)} GB`;
}
function renderStorage() {
  const s = store.data;
  if (!s) return;
  $("#st-disk").textContent = s.disk ? `${size(s.disk.free)} free of ${size(s.disk.total)} on the SD card.` : "";
  const off = store.busy ? " disabled" : "";
  $("#st-list").innerHTML = STORE_ROWS.map(([key, title, desc, verb]) => {
    const g = s[key];
    let fine = desc(g);
    if (key === "drives" && s.recording) fine += " The one being recorded now is kept.";
    if (key === "d2logs" && s.d2_running) fine += " Stop the Dashboard before clearing these.";
    const acts = store.ask === key
      ? `<button type="button" class="btn danger solid" data-st="${key}-clear">Yes, ${verb.toLowerCase()}</button>` +
        '<button type="button" class="btn" data-st="x-cancel">Cancel</button>'
      : (key === "drives" ? `<button type="button" class="btn" data-st="drives-usb"${g.count ? off : " disabled"}>Copy to USB</button>` : "") +
        `<button type="button" class="btn danger" data-st="${key}-ask"${!g.bytes || (key === "d2logs" && s.d2_running) ? " disabled" : off}>${verb}</button>`;
    return `<div class="st-row"><div><h2>${title}</h2><p>${esc(fine)}</p></div><span class="size">${size(g.bytes)}</span>` +
      `<div class="acts">${acts}</div></div>`;
  }).join("");
}
async function loadStorage() {
  try { store.data = await api("/api/storage"); } catch (e) { $("#st-msg").textContent = e.message; }
  renderStorage();
}
async function openStorage() {
  stopPolling();
  store.ask = null;
  $("#st-msg").textContent = "";
  show("storage");
  await loadStorage();
}
$("#open-storage").addEventListener("click", openStorage);
$("#st-list").addEventListener("click", async (ev) => {
  const b = ev.target.closest("[data-st]");
  if (!b || b.disabled) return;
  const [key, act] = b.dataset.st.split("-"), msg = $("#st-msg");
  if (act === "ask" || act === "cancel") { store.ask = act === "ask" ? key : null; return renderStorage(); }
  store.ask = null; store.busy = true;
  msg.textContent = act === "usb" ? "Copying the drives to the USB stick…" : "Deleting…";
  renderStorage();
  try {
    if (act === "usb") msg.textContent = (await api("/api/storage/drives/usb", "POST")).message;
    else { store.data = await api(`/api/storage/${key}/clear`, "POST"); msg.textContent = key.endsWith("logs") ? "Cleared." : "Deleted."; }
  } catch (e) { msg.textContent = e.message; }
  store.busy = false;
  await loadStorage();
});

/* ---- On-screen keypad, for the reg and the mileage ---- */
let kp = null;
const KP_REG = [..."1234567890QWERTYUIOPASDFGHJKL", "del", ..."ZXCVBNM", "space"];
const KP_NUM = [..."1234567890", "del"];
function keypad({ title, value, mode, note }) {
  return new Promise((resolve) => {
    kp = { value: value || "", mode, max: mode === "reg" ? 10 : 7, resolve };
    $("#kp-title").textContent = title;
    $("#kp-note").textContent = note || "";
    const box = $("#kp-keys");
    box.className = "kp-keys" + (mode === "num" ? " num" : "");
    box.innerHTML = (mode === "reg" ? KP_REG : KP_NUM).map((k) => {
      const cls = k === "space" || (mode === "num" && k === "0") ? "wide" : k === "del" ? "del" : "";
      return `<button type="button" data-k="${k}"${cls ? ` class="${cls}"` : ""}>${k === "del" ? "Delete" : k === "space" ? "Space" : k}</button>`;
    }).join("");
    kpShow();
    $("#keypad").hidden = false;
  });
}
function kpShow() {
  const v = $("#kp-value");
  v.textContent = kp.value || " ";
  v.className = "kp-value" + (kp.mode === "reg" ? " reg" : "");
}
function kpKey(k) {
  if (!kp) return;
  if (k === "del") kp.value = kp.value.slice(0, -1);
  else if (k === "space") { if (kp.value && !kp.value.endsWith(" ") && kp.value.length < kp.max) kp.value += " "; }
  else if (kp.value.length < kp.max) kp.value += k;
  kpShow();
}
function kpClose(result) {
  if (!kp) return;
  const done = kp.resolve;
  kp = null;
  $("#keypad").hidden = true;
  done(result);
}
$("#kp-keys").addEventListener("click", (ev) => { const b = ev.target.closest("[data-k]"); if (b) kpKey(b.dataset.k); });
$("#kp-cancel").addEventListener("click", () => kpClose(null));
$("#kp-clear").addEventListener("click", () => { if (kp) { kp.value = ""; kpShow(); } });
$("#kp-done").addEventListener("click", () => kpClose(kp ? kp.value.trim() : null));
document.addEventListener("keydown", (ev) => {   // a USB keyboard works too
  if (ev.key === "Escape" && !kp) return closeRecPickers();
  if (!kp) return;
  const k = ev.key.length === 1 ? ev.key.toUpperCase() : ev.key;
  if (k === "Escape") kpClose(null);
  else if (k === "Enter") kpClose(kp.value.trim());
  else if (k === "Backspace") kpKey("del");
  else if (k === " " && kp.mode === "reg") kpKey("space");
  else if (/^[0-9]$/.test(k) || (kp.mode === "reg" && /^[A-Z]$/.test(k))) kpKey(k);
  else return;
  ev.preventDefault();
});

const OUTPUT_TESTS = [
  { cmd: "fuel_pump", name: "Fuel pump", look: "Listen at the fuel tank: the pump should run for a few seconds, and the battery dips a little. Silence points to the fuel pump relay, its fuse, the wiring or the pump." },
  { cmd: "glow_plugs", name: "Glow plugs", look: "The battery should dip while the glow plugs draw current. Little or no dip points to the glow plug relay, its fuse, or the plugs themselves." },
  { cmd: "mil_lamp", name: "Warning lamp", look: "The engine warning lamp on the dash should light." },
  { cmd: "rev_counter", name: "Rev counter", look: "The rev counter needle should sweep." },
  { cmd: "temp_gauge", name: "Temp gauge", look: "The temperature gauge needle should move." },
];
const INJ_LOOK = "Listen at the cylinder head, or put a long screwdriver to the injector: it should click once. " +
  "No click on one cylinder: check its wiring and the red plug on the ECU for oil, then swap the injector with a neighbour and see if the fault follows it.";
const BENCH_INTRO = {
  engine: "<p class=\"lead\">These switch real things on.</p><p>Each test runs once, for a few seconds, and only " +
    "if the engine ECU reads the engine as stopped. Nothing is changed in the ECU's memory.</p><p class=\"fine\">" +
    "The commands were captured from the factory tool on a Discovery 2 Td5. They aren't confirmed on a Defender " +
    "yet: if the ECU refuses one, nothing happens.</p>",
  abs: "",
};
const bench = { key: null, picked: null, powerAt: null };
function benchTitle(st, who) {
  if (!st) return "";
  if (st.running && !st.ready) {
    const p = st.progress && st.progress.length ? st.progress[st.progress.length - 1] : null;
    return (p ? CONNECT_STEPS[p] || humanProgress(p).replace("the ABS unit", who).replace("The ABS unit", who) : `Waking the ${who}`) +
      (st.elapsed !== null && st.elapsed !== undefined ? ` (${clock(st.elapsed)})` : "");
  }
  return "";
}
function lastOf(st, cmd) {
  const rs = (st && st.results) || [];
  for (let i = rs.length - 1; i >= 0; i--) if (rs[i].cmd === cmd) return rs[i];
  return null;
}
function outputLine(r) {
  if (!r) return ["", "Not run"];
  if (r.refused === "running") return ["no", "Not run: engine running"];
  if (r.refused === "no rpm") return ["no", "Not run: no rpm reading"];
  if (r.refused) return ["no", "The ECU refused it"];
  if (r.noreply) return ["no", "No reply: it may have run"];
  const v = r.volts || [], b = r.before && r.before.volts;
  if (v.length && b) return ["done", `Ran. Battery ${b.toFixed(1)} V, lowest ${Math.min(...v).toFixed(1)} V`];
  return ["done", "Ran"];
}
function renderOutputs(st) {
  const conn = $("#ot-conn");
  conn.textContent = st.running ? "Disconnect" : "Connect";
  conn.className = "btn " + (st.running ? "" : "primary");
  setLamp($("#ot-lamp"), st.running ? benchLamp(st) : ["", "Not connected"], "sm");
  const s = st.ready ? st.status || {} : null;
  $("#ot-read").innerHTML = s
    ? `<span><b>${s.rpm === null || s.rpm === undefined ? "-" : s.rpm}</b>rpm</span><span><b>${s.volts ? s.volts.toFixed(1) : "-"}</b>volts</span>`
    : `<span>${esc(benchTitle(st, "engine ECU") || "Connect to run the tests.")}</span>`;
  const can = st.ready && !st.busy;
  const btn = (cmd, name, small) => {
    const r = lastOf(st, cmd), [cls, line] = outputLine(r);
    const now = st.busy === cmd ? " running" : "";
    return `<button type="button" class="ot ${cls}${now}" data-ot="${cmd}"${can ? "" : " disabled"}>` +
      `<b>${esc(name)}</b>${small ? "" : `<span>${esc(st.busy === cmd ? "Running…" : line)}</span>`}` +
      (small ? `<span>${esc(st.busy === cmd ? "Clicking" : r ? (r.done ? "Clicked" : "Not run") : "")}</span>` : "") + "</button>";
  };
  $("#ot-tests").innerHTML = OUTPUT_TESTS.filter((t) => t.cmd !== "rev_counter" || vehicle.revcounter !== false)
    .map((t) => btn(t.cmd, t.name)).join("");
  $("#ot-inj").innerHTML = [1, 2, 3, 4, 5].map((n) => btn(`injector_${n}`, `Cyl ${n}`, true)).join("");
  const note = $("#ot-note");
  note.classList.toggle("warn", !!st.error);
  if (st.error) {
    note.innerHTML = `<p class="lead">${esc(st.error)}</p><p>Nothing was changed. Check the ignition is on and the cable is in, then connect again.</p>`;
    return;
  }
  const picked = st.busy || bench.picked;
  const r = picked && lastOf(st, picked);
  if (picked && (st.busy || r)) {
    const t = OUTPUT_TESTS.find((x) => x.cmd === picked);
    const name = t ? t.name : `Injector ${picked.slice(-1)}`;
    const why = r && r.refused === "running" ? "<p>The engine ECU read the engine as running, so nothing was sent. Stop the engine and leave the key on.</p>" : "";
    note.innerHTML = `<p class="lead">${esc(name)}${st.busy === picked ? ": running" : ""}</p>${why}<p>${esc(t ? t.look : INJ_LOOK)}</p>`;
  } else {
    note.innerHTML = BENCH_INTRO.engine;
  }
}

function bleedLine(r) {
  if (!r) return "";
  const what = r.cmd === "power_bleed" ? "Power bleed" : "Modulator bleed";
  if (r.refused === "standstill") return `${what}: not run, a wheel isn't reading still.`;
  if (r.refused) return `${what}: the ABS unit refused it. Nothing happened.`;
  if (r.cmd === "power_bleed") {
    if (r.stop && !r.stop.done) return "Power bleed: the stop wasn't confirmed. If the pump is still running, turn the key off.";
    if (r.noreply) return `Power bleed: no reply to the start, so it may have run. The stop was sent after ${r.ran} s.`;
    return `Power bleed: ran ${r.ran} s${r.stopped_by ? ", stopped early" : ""}, and the pump was stopped.`;
  }
  if (r.done) return "Modulator bleed: all four steps done.";
  return `Modulator bleed: stopped at step ${(r.steps || []).length} of 4, as the ABS unit ${(r.steps || []).some((x) => x.noreply) ? "didn't reply" : "refused it"}.`;
}
function renderBleed(st) {
  const conn = $("#bl-conn");
  conn.textContent = st.running ? "Disconnect" : "Connect";
  conn.className = "btn " + (st.running ? "" : "primary");
  setLamp($("#bl-lamp"), st.running ? benchLamp(st) : ["", "Not connected"], "sm");
  const s = st.ready ? st.status || {} : null;
  $("#bl-read").textContent = s ? (s.still ? "All four wheels read still." : s.speeds ? "A wheel isn't reading still: the bleeds won't run." : "No wheel speed reading.")
    : benchTitle(st, "ABS unit") || "Connect first. The ABS unit can take a minute or more to wake.";
  const can = st.ready && !st.busy;
  if (st.busy === "power_bleed") {
    bench.powerAt = bench.powerAt || Date.now();
    const left = Math.max(0, 10 - Math.floor((Date.now() - bench.powerAt) / 1000));
    $("#bl-power-note").textContent = `Pump running, ${left} s left. Close the nipple when it stops.`;
    $("#bl-power").innerHTML = '<button type="button" class="btn danger solid" data-bl="power_stop">Stop</button>';
  } else {
    bench.powerAt = null;
    $("#bl-power-note").textContent = "Runs the pump for up to 10 seconds. Stop ends it sooner.";
    $("#bl-power").innerHTML = `<button type="button" class="btn primary" data-bl="power_bleed"${can ? "" : " disabled"}>Power bleed</button>`;
  }
  $("#bl-mod-note").textContent = st.busy === "modulator_bleed" ? `Step ${st.step || 1} of 4…`
    : "Four valve steps, 2.3 seconds apart, about 7 seconds.";
  $("#bl-mod").innerHTML = `<button type="button" class="btn primary" data-bl="modulator_bleed"${can ? "" : " disabled"}>Modulator bleed</button>`;
  const note = $("#bl-note");
  const lines = (st.results || []).slice(-4).reverse().map((r) => `<p>${clock(r.t || 0)} ${esc(bleedLine(r))}</p>`).join("");
  note.classList.toggle("warn", !!st.error);
  note.innerHTML = st.error
    ? `<p class="lead">${esc(st.error)}</p><p>Turn the key off and on, wait a moment, and connect again.</p>`
    : lines || '<p class="fine">The power bleed and modulator bleed are the factory tool\'s commands, captured from a ' +
      "Discovery 2's Wabco unit. A Defender's unit is the same family, but they aren't confirmed on one yet: if the " +
      "unit refuses one, nothing happens. Each only runs with all four wheels reading still.</p>";
}
async function benchTick() {
  if (!bench.key) return;
  let st;
  try { st = await api(`/api/bench/${bench.key}`); } catch (e) { return; }
  (bench.key === "engine" ? renderOutputs : renderBleed)(st);
}
async function benchPost(path) {
  try { (bench.key === "engine" ? renderOutputs : renderBleed)(await api(`/api/bench/${bench.key}/${path}`, "POST")); }
  catch (e) {
    const note = $(bench.key === "engine" ? "#ot-note" : "#bl-note");
    note.classList.add("warn");
    note.innerHTML = `<p class="lead">${esc(e.message)}</p>`;
  }
}
async function openBench(key) {
  stopPolling();
  bench.key = key; bench.picked = null;
  show(key === "engine" ? "outputs" : "bleed");
  await benchTick();
  poll = setInterval(benchTick, 1000);
}
$("#ot-conn").addEventListener("click", () => benchPost($("#ot-conn").textContent === "Connect" ? "connect" : "disconnect"));
$("#bl-conn").addEventListener("click", () => benchPost($("#bl-conn").textContent === "Connect" ? "connect" : "disconnect"));
$("#outputs").addEventListener("click", (ev) => {
  const b = ev.target.closest("[data-ot]");
  if (!b || b.disabled) return;
  bench.picked = b.dataset.ot;
  benchPost(`run/${b.dataset.ot}`);
});
$("#bleed").addEventListener("click", (ev) => {
  const b = ev.target.closest("[data-bl]");
  if (!b || b.disabled) return;
  benchPost(`run/${b.dataset.bl}`);
});
$("#qc-run").addEventListener("click", runQuick);
$("#quick").addEventListener("click", (ev) => {
  const b = ev.target.closest("[data-qc]");
  if (!b) return;
  ({ faults: openFaults, abs: openAbs, ecu: () => $("#open-ecu").click() })[b.dataset.qc]();
});
$("#open-quick").addEventListener("click", openQuick);
$("#open-outputs").addEventListener("click", () => openBench("engine"));
$("#open-bleed").addEventListener("click", () => openBench("abs"));
$("#open-pump").addEventListener("click", () => openAbsJob("pump"));

function quickLamp(eng, chk) {
  const er = eng && eng.result;
  if (!er || er.mode !== "read" || !er.vitals) return ["", "Not run"];
  if (eng.running || (chk && chk.running)) return ["check busy", "Running"];
  const rank = (c) => ({ fail: 3, check: 2, pass: 1 }[c] || 0);
  const worst = [engineLamp(eng), absLamp(chk), batteryVerdict(er.vitals)].reduce((a, b) => (rank(b[0]) > rank(a[0]) ? b : a));
  return worst[0] === "pass" ? ["pass", "All good"] : [worst[0], worst[0] === "fail" ? "Faults" : "Check"];
}

/* ---- wiring ---- */
$("#gauges-nav").addEventListener("click", openGauges);
$("#open-gauges").addEventListener("click", openGauges);
$("#g-retry").addEventListener("click", openGauges);
$("#g-values").addEventListener("click", () => launch("openhood"));
$("#g-faults").addEventListener("click", () => launch("openhood"));
$("#g-rec").addEventListener("click", toggleRecording);
$("#rp-drive").addEventListener("click", () => startRecording(false));
$("#rp-diag").addEventListener("click", () => startRecording(true));
$("#rp-cancel").addEventListener("click", () => { $("#rec-pick").hidden = true; });
$("#g-mark").addEventListener("click", openMarkPick);
$("#mp-cancel").addEventListener("click", () => { $("#mark-pick").hidden = true; });
$("#mp-keys").addEventListener("click", (ev) => {
  const b = ev.target.closest("[data-i]");
  if (b) addMark(markNames[+b.dataset.i]);
});
$("#chip-rec").addEventListener("click", openGauges);
$("#peak-reset").addEventListener("click", () => { resetSession(); });
document.querySelectorAll("[data-gpage]").forEach((b) => b.addEventListener("click", () => showGaugePage(b.dataset.gpage)));
document.querySelectorAll("[data-tool]").forEach((b) => b.addEventListener("click", () => launch(b.dataset.tool)));
$("#home").addEventListener("click", goHome);
document.querySelectorAll(".back").forEach((b) => b.addEventListener("click", goBack));
$("#stop").addEventListener("click", async () => {
  try { await api("/api/stop", "POST"); } catch (e) {}
  setActive(null); clearView(); goHome();
});
$("#update").addEventListener("click", openUpdates);
$("#update-tools").addEventListener("click", runUpdate);
$("#up-check").addEventListener("click", () => upRun("check"));
$("#up-install").addEventListener("click", () => upRun("install"));
$("#up-back").addEventListener("click", () => upRun("rollback"));
$("#open-faults").addEventListener("click", openFaults);
$("#open-brake").addEventListener("click", openBrake);
$("#open-abs").addEventListener("click", openAbs);
$("#abs-run").addEventListener("click", runAbs);
$("#abs-live-btn").addEventListener("click", openAbsLive);
$("#abs-clear-btn").addEventListener("click", () => openAbsJob("clear"));
$("#abs-pump-btn").addEventListener("click", () => openAbsJob("pump"));
$("#abstool-go").addEventListener("click", runAbsJob);
$("#abstool-back").addEventListener("click", goBack);
$("#abslive-back").addEventListener("click", goBack);
$("#abslive-go").addEventListener("click", toggleLive);
$("#open-ecu").addEventListener("click", openEcu);
$("#ecu-run").addEventListener("click", runEcu);
$("#msg-back").addEventListener("click", () => (msgBack || goHome)());
$("#bt-reset").addEventListener("click", async () => {
  try { renderBrake(await api("/api/braketest/reset", "POST")); } catch (e) {}
});
const openNetwork = () => { stopPolling(); show("network"); renderNetwork(); };
$("#open-net").addEventListener("click", openNetwork);
$("#chip-net").addEventListener("click", openNetwork);
$("#chip-power").addEventListener("click", () => {
  const p = lastHealth && lastHealth.power;
  if (!p || !(p.now || p.earlier)) return;
  message(p.now ? "The Pi is short of power now" : "The Pi was short of power earlier",
          "Low voltage can drop the USB cable, which looks just like a K-line or ECU fault. " +
          "Use a 5 V supply rated at least 3 A (5 A for a Pi 5) with a short, thick cable. " +
          "This warning clears at the next restart.");
});
$("#hotspot-toggle").addEventListener("click", async () => {
  const on = !(lastHealth && lastHealth.net.hotspot);
  const b = $("#hotspot-toggle");
  b.textContent = on ? "Starting hotspot…" : "Stopping hotspot…";
  try { await api(on ? "/api/hotspot/on" : "/api/hotspot/off", "POST"); }
  catch (e) { return message("Couldn't change the hotspot", e.message); }
  await refreshHealth(); renderNetwork();
});
$("#bright").addEventListener("click", async () => {
  try {
    const r = await api("/api/brightness", "POST");
    $("#bright-val").textContent = `${r.brightness}%`;
  } catch (e) { message("Couldn't change the brightness", e.message); }
});

let armTimer = null;
$("#power").addEventListener("click", async () => {
  const b = $("#power"), lbl = b.querySelector(".lbl");
  if (!b.classList.contains("armed")) {
    b.classList.add("armed");
    lbl.textContent = "Tap again";
    armTimer = setTimeout(() => { b.classList.remove("armed"); lbl.textContent = "Power off"; }, 4000);
    return;
  }
  clearTimeout(armTimer);
  lbl.textContent = "Powering off…";
  try {
    await api("/api/poweroff", "POST");
    stopPolling(); clearView();
    message("Powering off", "Wait until the screen goes off before cutting the power.");
  } catch (e) {
    b.classList.remove("armed"); lbl.textContent = "Power off";
    message("Couldn't power off", e.message);
  }
});

refreshHealth();
setInterval(refreshHealth, 3000);
(async () => {
  try {
    const st = await api("/api/status");
    if (st.state === "ready") return openTool(st);
  } catch (e) {}
  goHome();
})();
</script>
</body>
</html>
"""

# Fira Sans (Regular, Medium, Bold, ExtraBold), subset to Latin as WOFF and embedded so the page
# looks the same on any Pi with no internet. Fira Sans is copyright (c) 2012-2015 The Mozilla
# Foundation and Telefonica S.A., licensed under the SIL Open Font License 1.1
# (https://openfontlicense.org). It was drawn for small phone screens, which suits a 7" display.
FIRA_WOFF = {
    400: (
        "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"
        "C2AOEBJQFGAW8BhgGSAZ4BqgG2AcoB+AIQAh0CKQI1AkECTQJjAn4CjwKwAs4C2gMEAxADHAMoAzQDdQOBA6MDxwP6BCAEXwRxBJAEnASoBLQE"
        "wATUBPIFDgUlBTEFSQWBBY0FmQWlBbEFvQXJBh8GTQZ3BroG6wcvB10HaQd1B4EHjQexCA8IMAg8CEkIVQhhCG0IeQiFCJwItAjOCP8JIQktCV"
        "AJXAloCXQJgAnACcwJ+AolClYKdAquCvkLGws6C0YLUgteC2oLfgucC7UL0wvfC+sMAgwpDF4MnQzFDPINGA0qDVUNkw2uDd4OFg4pDnoOrw7V"
        "DusPFg9TD24Pmw/SD+YQNhBrEH0QpBDcEPYRCBFAEUkRUhFbEWoRehGKEZoRuBHHEd0R8xIREk4SWhJzEoMSoRK/EvATBhNEE4ETjRObE6cTth"
        "PnE/MUIBRMFF4UcBR4FIAUiBSQFJgUoBTAFOAU6BTwFPgVABUNFRoVJxU0FUAVTBVYFWQVdhWIFbQVwRXbFeQV/RX9FisWaRarFtwXChcSF1YX"
        "hxerF88X5BfxGAsYGxgmGDoYThhaGIEYkBiYGOQY7Bj0GPwZDBkXGR8ZJxkzGTsZQxmPGekaPBpXGrYbCRtXG4MbkBukG7ccGhwiHEgcXhxsHH"
        "ocjByyHN4c6x0NHTMdQR1PHWEdhx2zHbwdxR3OHdcd4B3pHfId+x4EHg0AAQAAAAQz9/EsHWRfDzz1AAMD6AAAAADULiBSAAAAANRm4iP9DP6f"
        "BVAEUAAAAAcAAgAAAAAAAHicddPPSxRxGMfx9/MMa+tKiKjlbLYplruIW19XaVS2Fc1MSkulBMXYgiHwL+jQyfDeguEhCDp0CDpFRZf+A+kQnS"
        "LwEEZRQqYbXWIn5usU4uLhxef5fOc5DPNDH3JXakHPUXMQxwRlvYmvBs9axtcSTXoUfz/5jq938PQpvqStY5IONiUdbEmaBukhppP4so3vJCjo"
        "M3zrJd6BLuBbL/D0Br6242qMel1lvko3Nc4grrYS085IgpS2kT2IM01WZyjKOgMhnaWggwxoezW5SkLjuHqJoiSZkKTNZkkGXyQZfJMkJ6Ql+B"
        "1SKMop5p05iuG+Nc7AgWYoWrMU5B5FeY+r0xRlkVodY34/2SShb2mSz8TC+b9XuDpEQqdISJlhKdOvExT1NJ48p0N+4MoO9dpERn6R1GY8eYOr"
        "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"
    ),
    500: (
        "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"
        "jIoHhIBAbJkPRbKR0zHx1ijoMcBHQf7J0zakF4FKNEQWYjyNF81C+9cy0efAgdYhT0HNB9odnD9ECEntMoSLSI4oH/AuBfu38AeJxjYGRgYBRn"
        "NGcQZohjYGdgZEAGLAyMABJPANAAAAAAAAAAAAAAGQAlADEAPQBJAFUAYQCEALUA4AEhAUIBawGCAY4BmgGmAbIBxQHyAgkCFgIiAi4COgJGAl"
        "wCdQKGAqoCxwLTAv4DCgMWAyIDLgNwA3wDnAPAA/MEGARYBGoEiQSVBKEErQS5BM0E6wUGBR0FKQVBBXkFhQWRBZ0FqQW1BcEGFwZIBnIGsgbi"
        "ByQHUgdeB2oHdgeCB6QIAAghCC0IOghGCFIIXghqCHYIjQilCL0I7gkPCRsJQwlPCVsJZwlzCbMJvwnsChoKSQpnCqEK7QsRCzALPAtIC1QLYA"
        "t0C5ILqwvJC9UL4Qv4DB4MUAyPDLwM5w0NDR8NSA2EDZ8NzQ4GDhkOYg6WDrwO0g79DzgPUw+AD7kPzBAaEFEQYxCKEMIQ3BDuESYRLxE4EUER"
        "UBFgEXARgBGeEa0RwxHZEfcSNBJAElkSaRKHEqUS1hLsEyoTZxNzE4ETjROcE80T2RQJFDgUShRcFGQUbBR0FHwUhBSMFKoUyBTQFNgU4BToFP"
        "UVAhUPFRwVKBU0FUAVTBVeFXAVnBWpFcMVzBXlFeUWERZPFpAWwRbtFvUXORdqF44XshfHF9QX7hf+GAkYHRgxGD0YZRh0GHwY0RjZGOEY6Rj5"
        "GQQZDBkUGSAZKBkwGYUZ4BozGk4aqxr+G0obdhuDG5cbqhwIHBAcNhxMHFocaBx6HKAcyxzYHPgdHh0sHTodTB1yHZ0dph2vHbgdwR3KHdMd3B"
        "3lHe4d9wABAAAABDP3AcuQ1F8PPPUAAwPoAAAAANQuIFIAAAAA1GbiI/z9/p4FUASAAAAABwACAAAAAAAAeJx1001rE1EUxvH/ecbWIGps1ZZE"
        "W6uxqUmMXtQ2ReprLK3QUSNFKwpdSD+Dgm8bQXGVjSCu3OjOlRsXgujOT1CQqqAgKCIqRaW1MzLXKNLQxY9znjvnzgzMXN3lEnOgkXh+KcHB+L"
        "OmqGmQkneTmm7TpnZqi9kHarpKSfeoWd5bY/n4jeXjV5ZnhQ3GC8m9bI5asJodyZz3iNKSjlPzkv48NTn/7JWqM9JkTzwfDNOmXaD9ceR10Kkt"
        "5JYSjJPTOKG9ppTQaZwOUFJvMztLqzKkNUxoWYYs6+tyy8YvLRtPW5Z1lonfJtRBaH2MBicJk3lvlNKSxgm90zi7RWgzpDVBaBdo0SFGF7OfSK"
        "9ZabPxgs2hf57RrjFaNUWrzVKxWco6Sqh9lO05nTZP2iJalGezUqxVnrK9oF0VetVDTo6iHBU5NsmRlmOrnF/fKcf+Rp+3OrutTtnqFKxOTyMX"
        "/l/nTnwmeMzuhoI9YZVSTPCFPjtBka9ss2nWJ5kv9GiGPr7+oQ2k/dw0Hd59+nlPv59LMSFHRilWWZU2q5KzKs6qbG3KR9hoR8j8rUGGrFJk7T"
        "Z7EouzzlHWKcp/q002PKRgD8nxiQKffM0lZ8f/M45OddGmtWyWY8Rnx0Y5dsjFP1SMIy2jYpF3oFETxYRaGLTvZNRCJflWwRi9cpxomPivrzYk"
        "52BAjjC4zr7gF3v1kWHNM6ZuhoIix3SNAa1gp13nRkJ5/z4Hk/0QXYT4EEQzDZchegfRFYieQvTtz0zzdTtMt7edbntAl+8nm/Nv5p7b+AB4nG"
        "NgZGBgXv7vOwMD65Y/f/97sQYwMDKgAEZxALGKBwoAAAB4nGNgYTJn/MLAysDA1MUUwcDA4A2hGeMYjBhtGRiYuNmYQZIMLAwMDMwMSMA5xMWJ"
        "4QCDgpIQ8/J/3xkYmJczcjIwMDCC5JgEmTYzMDAoMDADAPtACrIAeJxNyFdvzXEAgOHn31M1S/WcHi0tPwe1tWq29h41YsXee++kLvRbIGaE2H"
        "vd4MZIiCsrLog65gewx8WR9KrPzZu8yEIMCTFRfbOjV0jKE5OjTKVamZAIRaEkpEJpKj+TQVCuyvEQD4WhuMGvVi99K30lvTddW/dEJIkKt6Ma"
        "DUVOueCMF7745qI77jrijZMeOOuyEy557520c77K0kxzuVpJKJDURrES7XUQpHTXUy+99VGmvwEGGqTSDUfd9M/VqECV0cYYZ4Ippppmujnmmm"
        "e+BRZZabU11lpvg6222W6H3a7547qPnjrtmZeee+2vH1HCTzUe+eShX1HSbx/sdyDK9dl3x6K4ffZ47JCDDjsvR0y2JhpprKkW4vK0lq+dQkXa"
        "aqmjUp101k0Xb3XVT7m+KgzWwzrDDTHUSMOMMMpY1SaaZLLZZphplvEWWmaxJVZYqs5yW2y0yWY7rbLLfff+A216XxgAeJx9zjFOQkEUheEPQY"
        "2NtbEwswAhisSGSiV2Nkos7Ag8YRLkmQcUshaW4gpclDFMRtTG7s/JPf892PekrtY4wJrMNcE6845D75nrOj4yN37d7Dr2mXnPSe1ITzQWLUQr"
        "hZFgZGBhIBgqvXpTpauJhaDtzLm2ZqZLp4K+iUJwp7QSTU2T4VZpaZadUWkmGKRk0ypMFZ5THg1T50HLlZZbUZWTTWOe/JuN0dKLe4WxZfpU6W"
        "ilRRe6bvT1XOtuHd+G5h/Do0Jlvt314/i39wUpoDq4AAB4nGNgZgCD/1sZjBiwAAAswgHqAAABAAH//wAPeJwlwbENgDAQBDDfF6myG6KIMgkE"
        "xmQgJApsQfcrTdnEbojpEKelXG7xeOUDUXsFjAAAAHic1VxpcBzlmX6mZ6bn0uga3ZdlA7ItW/IhjMHL7oYQ2NTGCVkqKcgmfzYsISEUSVwEao"
        "sQzh/82v1FQjbiXsyRQInTYCDZbAR448rUOsZbE2NbYYilcjwYDbNqFKmod+t7vq97eg6NRovXlXxdmp7p7q/7O97jeZ/vbSEAII7N+ARCn7p0"
        "5xfQc9U/7boOPdfsuvqb6LnuH264Hj0IAYAI1LWBb16963pEAVjqFyzYGEYMQBANaEMfjwF36H1oUO9jf0AMUcTRgzUYxlbswCfxt7gcf4+v6i"
        "uSR/S+caPe9/1A7wcP6/3wf+v9yLDej12u99tHzf43en/RlbCsz6s2W9dZuxHDICAZycm45LjtkYxMSFYykkadRbKAvlocfs/wM8sj6p5p7rP1"
        "3o/1fE+X8WWufQ2QJ0qvly9Vq6+urHknR3Kq/brl/Jyqr60yab5Put9X1l/3iebZvrri1FNT0pKRKcnp+sW+eL+y+pyah4qW2ZwvNVN5fnN0O9"
        "RsSl7yMglb1ZYc2rx5tL3aATTgLRzGUUzhd3gH0/gABczBwTwsxPAW3kIEh3EYURzFUYQwhXcQwjSmEcYH+AABzGEONhw4sDCPeQQRwM24Bd2I"
        "oBlNCAPoQhxJ33OXKq3c3H0AQUDrqCkdZh/zjiQAtKAfPRhAr7dfhT7+lZd2tPGvemn0fW/gZyf/OrnXJbpEXQspb0ytELU0dFvoGJqxxsxSUs"
        "2jmg0kZUIy/MzBRlLG1edyQ6M028iAmt/9POaTOMnIXpmUuyUraXlCJnn35UrpjCzbBl9rjGTLVMU9lp/l8nv9WmuetkVywGiTz+po6S+rtoLW"
        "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"
        "TxwE0G3yLh+sM/Pyj1iAhQ5f3lIYD+JBRMnuNDGHyWZ2Y4TsToK8TpK8TiO5nGZyOS14Bs8giOfwHEJ4AS8giD3YgxBexstowCt4BQ1kdGJkdO"
        "JkdGJkdOKmFRY20NoHaO0tWvsuWvsurjC00uanaPO7aPO7fDY/yBWD/hKGrbhi0ETL30zLb9Pyx2j5I8SB3cR+UbJ7GvsNEPv10C/EcBWuQg+9"
        "Q4w4sIc+opc+IkEE2EdP0UBPkaSnaKSnaKCn0Kg0Qk/RUeEpYsZTKGTYA8v6Z3LbT1p/QELF2zrrgGhacdtlK9E1tWCBq1M5SnOa91msj50yz1"
        "yUBTlSdryYAfRxmPMqel9ig4yec3VP5VXnuVKmNKifK5smd6vYEq5dO3KwGBnW2z6Nq5aL3Ctq5d2MT831VOMMzKpslRiSdRZKYuIF1DWm5q2D"
        "PdoX1uc/vBI3Ga2uFbXVGrp35xMuT8O+aH/1/5t3ub4C3bWbrYju2qnp7SUsutL0Pp+mx6jpfka9iZqeoqZ3UdPj1PQOanobNb2ZOt5JHe+ijn"
        "dSx7uo453U8RbqeA91vJs6HqWO91LHG6jjUbN6oHQ8bnh1peMR6niEOt5lmGql452w1Dt+5DJ3wfa/L1SS5aHYmXtkt5zvSgyK6NomulaYWr/5"
        "FCaqDhFVu+85+d9wsgx3b5GvD5CvD5KpD5KXD5Bzt8ieW2TPLbLnFix7nvz4pZHDXI9d9g2501dWErv8mZQVv2v0J19sZsw7sk9lEJm4ZlHeli"
        "nEZYbvidk10O+fVKn/LdSP9ZQVvtHzf36O95YsM6j2qXVZkyviqDfv6EsWdSaPWrGQOTnMTLuswQoKQU/Kr5Z7L6/2m2KnvUcqS0ihmUdgyw3K"
        "gyEux2Wcssc3kNgen7yZPMYTvjdzcyZ3elwmmE2ms8oUJ55mPH3gjPRmUvvyM/GkM/KUG3TG9hl4Ug2+7LSVAM5hLHU/32J7mB7zUTyGxxlRPV"
        "USU72Gn+Hn+Hf8Av+BX2LSi6+UNz2Gd80bbn/DyCbETJcwEkhQRuPEPRqRhcm7Nle84eaWWNnmvuFWT4kxayfm++1mK4R4Lsx2rCX6Wkv81U38"
        "tZb4ay3xVw/xl038tY74K0L8tZ74q5f4K0r8FSP+6iP+GiX+aiD+2kjktYqYa5Roa9SHs1LEWVuIs9qJszqIszqJs9qJs7qIsxqIPLcSeTYReZ"
        "5N5NlG5NlIFJYk/txM/NlK/DlI/DlG/DnGvIZhRr5xHzYKcqYDxEYBXxbDGmK6TURLQUa+ZzHy1fkLCWYuJAyKUnHuCOPcAca5I4xzB4gHNxEP"
        "jhIP6rd3hqqgLsWFrma2Qj9x3AbmLKi1jCspQTfy7UI/cvSvau1nZvuM+38KuEp20ne+bPVZ0gggyXfgb8XtuAN34i7cgx/gh/gR/hU/ppSo8b"
        "Y50mEfug9xdIM+dB/l6EY8xBngqFoViNPiWAXY9wD7HmDfA/8L9ipH9gAAAHicTdBLS5RxAIXx3/8dyUHzOubiLaEP4LIP4CJaCW5cSLtBZIjG"
        "WehURNCqq6afoTYOuJHKu928lVvB0qJlTNrFy2JgFobSMAt3h3PgPPAIqHPFdTVXr3X3ivvvDmXFmaGBm+JsOp8Tq4GTEwkEkUR/enhAW/ZGJi"
        "3O524NulxZQnVXSQlJ932vtkmRLh0eeuSxJ54aMeqZMeOmfPbFth1f/bRrzy+//fHXvgOHjhz7J1LrngcoKKizaUu9b35oUlQUKym5qKzs0hlq"
        "p5TnXpgxa868BYveeue9D9Z9DI2hKTSHltAqSJkw6aVXXpu25I1lK1at+WQjNIRUaAsXQnvFyP/3IK5SzjnvtkiPOyJ9FRvdp638Sh4="
    ),
    700: (
        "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"
        "gp6ejL1Cla/YDQiLsVKpG/oPj7s6O+/q7r576dK7eiqGiouHKsrJZ7mtJNGlNKiNaVV2qyO7rnl5RiOHhbY7li8/0dZ2YvnyO9oairfUVI8UF4"
        "9U12wpzkmMz49ZyOdsSC7mV/fkd7pgHjjgN7iJnkHUgwO4q2lUBImTFF/DeSNkWtZGT7a71TJqiCy6YXdFxe76+t2Vlbvrczuzsjpzc5a63Utz"
        "NusTq5tzNRWtB4+npDuT8MWKPfX1u8rLd9XX76kQDFx3QWGPx9NTWNDNfZa6cOuqVUjXYTIbAIMNbUbX4ynpLIniCjPzhmWSjzV7uBans5njmp"
        "16q8VgsFoNaLO9gePq0tLqOE+9vTvdbLbbzWZ6ImNEvB1FMHZarctZOYq4mbFf2sDcTKx+7plMeqqU3rj5ZsYu3IQ2zZwjnzRnwrE4iamlkU7a"
        "+0e9z925fvXJ55ha4ZcvvYQKCD6P+Bj6F34JHOR0rznUV6WnS2dTK0nx3Veoa7AMtAbV9axudHBrI1da3ir35NbXOsxJumsGhtq9BbV1cre3qa"
        "6hLSomrdCg1phcj3psNZ3ebmuWWquN05bmW4s0Gq+1uiu7y8qpEjRx2pL8eldarDFWZ1AujNQn6/Rxogh56CC6B78LEfB3lQqw0In3iecZPd3d"
        "vmz/yhD2W3glM9Nkysw0oYUZGawxM9PI6DOMxozwC5Bow9eI55l0kqfgsNEtPJ+W5vGkMemczcaRC5BwFm8UzzMlRDqMVmb7+7uOvzAlB5pIN/"
        "vKZ8sK/+JgSrb1NpFnq/F68TzjpfKw+TitzCZ8P/uGvhuyD+L1/uuu8y8DLLyCu8XzTL+0pnBKwvfr19bWFhXV1hapyfmahHg101/r89WSq0kX"
        "H68jF5lvLd4pnmfiyX4Cttq+OVH5sUGZECfXRjeoSuxaoypGviBOG92gLrHjnTHRCrXW6lkcG70gUq218cUE5yl8VDyPZ+j6jLwxhZytx0c3Ah"
        "LeE/4pnoc4UALIrj6lzB267DRybLsr/OTxGJWmKJ5nTv7H0jx5tTSFs3haPM88OyuFf72X+hnz7O7Gdrj6WWfeZ6nMs9vaGyUJfSmeZwLhEron"
        "58blREJf+vft87dSCf1ePM988B9K6INvkdA/xPPMbf+PEvrH1RISRUjBG5GXaCBCqBUkyDTykhWjBbMQ4Z+IhThgUIR06hSSsYgeZE6CDAT0Iu"
        "y5bFTk7CgmGjUwO0GG5qMN0jvfgGcfepDR01M+L8Ll9ECInqOogegQxQP/B3I8vYQAeJxjYGRgYBRnNGcQZohmYGdgZEAGLAyMABIQAM0AAAAA"
        "AAAAAAAAGQAlADEAPQBJAFUAYQCEALMA4AEjAUQBbQGEAZABnAGoAbQBxwH0AgsCGAIkAjACPAJIAmACeQKKArACywLXAwIDDgMaAyYDMgNzA3"
        "8DnwPCA/QEGgRYBGoEiQSVBKEErQS5BM0E6wUGBR0FKQVBBX0FiQWVBaEFrQW5BcUGHwZOBngGuAblBycHVQdhB20HeQeFB6gIBggnCDMIQAhM"
        "CFgIZAhwCHwIkwirCMMI9gkXCSMJTAlYCWQJcAl8CbkJxQnyCiAKTgpsCqkK9QsXCzULQQtNC1kLZQt5C5cLsAvNC9kL5Qv7DCEMUwyWDMMM7g"
        "0aDSwNVw2SDa4N2g4SDiUOcA6lDtEO5w8QD0kPZA+SD8sP3hAnEFsQbRCWEM4Q6BD6ETIROxFEEU0RXBFsEXwRjBGqEbkRzxHlEgMSQBJMEmcS"
        "dxKVErMS5BL6EzgTdROBE48TmxOqE9sT5xQXFEYUWBRqFHIUehSCFIoUkhSaFLgU1hTeFOYU7hT2FQIVDhUaFSYVMhU+FUoVVhVoFXoVphWzFc"
        "0V1hXvFe8WGxZZFpcWxxbzFvsXPBdtF5EXtRfKF9cX8RgBGAwYIBg0GEAYaxh7GIMY1BjcGOQY7Bj8GQcZDxkXGSMZKxkzGYUZ4xo0Gk8aqRr6"
        "G0YbchuAG5UbqBv9HAUcKxxBHE8cXRxvHJUcvxzMHOwdEh0gHS4dQB1mHZAdmR2iHasdtB29HcYdzx3YHeEd6gABAAAABDP39U9jel8PPPUAAw"
        "PoAAAAANQuIFIAAAAA1GbiI/zx/p4FUASnAAEABwACAAAAAAAAeJx108+LTXEYx/H38zlc92IGw8gc8+uMuff62XwT+TWOTubKLIYSmaGs1ERZ"
        "iEKyESubsRL/gSUWtiyUX4VSVpIsRNHUUH5M96vzdafkNotXn+c5z7N46pyjW1zkC2ifn5pNNOI/6QSZdpEE18h0k1a1kv3PPpLpKolukVk5KF"
        "jZv7ayf25lZDv9d10gk5FFbSS6QRbcI5nVKFlwlyTcMUhJnZR0jS1NtvupaD8l1fy0DvifQS9t6ieeTXSYWIdI7R29OY1S1m56tbqZHSdSlYIy"
        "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"
    ),
    800: (
        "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"
        "eBh4fgIMyU/6LPAcPv5dNrcAq9j74BO/weVkIE/B6OAgIjNKJPcRn1o9PZ6bzN1ozuFfv8KEt8CZc9euKRHVt3wfXfIf306Qqbl7RGf4Wy/WIf"
        "LhvatXXHIyfkWQD9Bd8GPPweZoh/gwh4B9oAQSRcQRJ6kHhiq10+KDJ5DEwvt9DoYRLkdRvY2BiVXjuzw1iby6WbtPEx2jjttPnG2twrWlVUZF"
        "RclKugUq2ePVsTO92ZX0k5vhz9BR2kZwRUpKOE/nKXeBkdFN/5/n66tx3sx2PYAgDTIU56k6nGr5MuCySCE7xkTYifqr2u29/2erhpN75htRSO"
        "+1aJGStXNmZkNAoCvZsTEsy5uejrICgzs1HIy8vNxa+XTJSV4FPORr+/0SnflzktFmdd3VXy1OB0NlBYXW1tnSRBAazAGJNe5ztqsoICctYQHS"
        "aypM9zoRt9giMAwx/k99JX6GpQ9vcHZX+/LHv5PZxCV2XZq6ns1UclCTKgESNcBhjep19NPX8QHAUYB2UZL8tS3SZJYIQrWI0eBAwfauTzzMvR"
        "1+ggYPjjLMLfJOlNphF/RPmbAKlkv/SW/A1yEf4ed1cS7q4O4y5h5c28/ahkQijBj9/ER/Hrm0AkK0iRkpjX8Rj4yOkd0OmntnosEbf6zxthvc"
        "ZQYY59fm9o6zun26GM5Rx3fW/ZkaqH7s9czaek780/8s6m4T989zuXV2X3FfnLZ2gqhJ752wZmJs5Qac12vQF9Hae7WujsHNh9R8u9Sx8Y0cZs"
        "1sQOvHHn/n/d3H9+2YJD9XkOp2fr0uGj4had6j9mVMwvFkiG5JXG8VU8BiaZq8G+rZ4QHAzO9qlTRkENDrYGsVxk8Wh3r7c4sDVBdbfdv+1kRe"
        "dw9WAgUOZ3ZPZW6k2s0WgwxNV4XVmpx/BYSqUrtz11fV51yqqqlcVz52a05+a1uXzlTmdNxtqkeL3NpEszxBnF7wl2p4E0fSBHMuGn6VlkQCpy"
        "/kShkg884adPNp/csP2OHXj0221axvjtl1r0Id64cCnZAUmXfoS+xU9COtE4660PG99wgC+046+wy+vj7bTrqUcvx2ctnzvQnFVczNlj3N6q6n"
        "mJ8b7eOf5ljpxAcYky3VNVU79eNysy2c/qVMbUM257RqXDv4zXqmM0eqVuTl5lps5rTa9KSUxYzNmVGm2Mfm5+XUbWrGhTpN6kVsxIiNcnKIGB"
        "POjE48w0iAETPTF7gxbfsDegmwqwtNQNVdtfnO7oON3dc3rBgvu6S9cWFq4tLV1TWLimNLk0waMxaZLsJam2DEMZ37Sot56Z1npy0aKTLS3k3t"
        "pWOFhZOVgo372GuKLoWW7fcmNpfOLy7vmrYBrY4Ne4FV+jFKbRM1o30KgOEicrvk7wRSj0HE/PubtZhdxX59ChHRUVO+rrd1ZW7qzPbs/MbM/O"
        "nu92z88eNMZXtGax1S0HjiSqdQ4Dvla2Y179jrKyHfXzdpSJCUJnQUGXIHQVFHQKV5MjN/b1IUNbkkplJFbIoX50GI/JJ0vUN5iaLyyb/EmT19"
        "PkcjV5vU0uk8ViMlosRtSfWu/x1Kak1Ho89am9DnOSI9lsJlvK0CsdQ5FMKq3YVZwKRZ5lUr9dydxD5px6p5DfauQvzp5lUsXDaO3EO+ROcyYc"
        "g8lps4jQeQC06tmfLOl+9FmmVrz0zDOokOBzSj/CDB4DF+QH9TaotmGp1T+rtr+J375qqNFfXlSr9ORU1Titxnj/0tKcFY6c/KoypdtXV1t/KD"
        "1ytiPXqFaaXI96k6sX+JfxqWqdTqktzUsuZHVZ9sya1MSEXptTpWNjdHMKatwFqmhTlN6onqmIS9QnKomv9qPd6Az+A0TA37RawOIcPCxdYRx0"
        "F/y6va2ksN/iJUGwWT0eK9IEfzAOt9XqDr8ASTq8VrrCeGhfJGx0a3a205md7WQ8WSkpWeQCJP4cr5CuMLVEToxewYvvZ/yVqf1uO9kjuvHdoj"
        "l/zWBq9/a0k3dteJl0hdb4gHi/QIYeKzi08nDB7XhZ2eHDZV2AxWdxq3SFWS2fWcPhKn/dzn5/vbXYmVZsrS/W6PUaTaxey6yel2ML2O0BW868"
        "jthYfVycPjaWzNqJ10tXGCPFF8xerkteqEE/a9bM0s5U66JatKXOWAt5UOmiWthSJ14fHaWYpdWn+MuDP7LKAInn8B3SFWY6XafZazaK/4Jy8R"
        "1DgMRXxc+lK6AkewOKm88yCweuO7Os6naGn0/eS6X6jXSFOfe/luq5m6Uq/hyPS1eYl+UemIIXpQ+dXzEv757ffv07IqmuwFdO5uU97fNlSX0m"
        "XWGeu0FSqw4V3I4/K7v99rJmKqnfSVeYT/4Pkvrk70rqqnSFOfV/ltTVmyVFMh68AhUTjUQI9dBs2ojHUTFZOZo5CRE/R5mgBAZFoDoKMeBv0E"
        "XmHChARP8G268bNWNyFDMLtTN7QIGmo03yN7fAM4wuMg56KujfgrNP0gMheu5A7USXKB74b0Z1vrB4nGNgZGBgFGc0ZxBmiGFgZ2BkQAYsDIwA"
        "EiUAzgAAAAAAAAAAAAAZACUAMQA9AEkAVQBhAIQAtgDjASYBRgFvAYUBkQGdAakBtQHIAfYCDQIaAiYCMgI+AkoCYgJ7AowCswLRAt0DBgMSAx"
        "4DKgM2A3cDgwOjA8UD+AQdBFgEagSJBJUEoQStBLkEzQTrBQUFHAUoBUAFfgWKBZYFogWuBboFxgYiBlEGewa7BuoHKwddB2kHdQeBB40HsQgN"
        "CC4IOghHCFMIXwhrCHcIgwiaCLIIygj6CRsJJwlQCVwJaAl0CYAJvgnKCfcKJgpTCnAKrQr4CxkLOAtEC1ALXAtoC3wLmguzC88L2wvnC/0MIw"
        "xTDJQMwQzsDRgNKg1VDZANrA3YDhIOJQ5xDqkO1Q7rDxQPTw9qD5YP0A/jEC8QZBB2EKAQ2BDyEQQRPBFFEU4RVxFmEXYRhhGWEbQRwxHZEfIS"
        "EBJNElkSchKCEqASvhLvEwUTQxOAE4wTmhOmE7UT5hPyFCIUURRjFHUUfRSFFI0UlRSdFKUUwxThFOkU8RT5FQEVDRUZFSUVMRU9FUkVVRVhFX"
        "MVhRWxFb4V2BXhFfoV+hYmFmQWpBbUFwAXCBdIF3gXnBfAF9UX4hf8GAwYFxgrGD8YSxh5GIkYkRjiGOoY8hj6GQoZFRkdGSUZMRk5GUEZkBnu"
        "Gj4aWRq0GwUbUxt/G40bohu1HA8cFxw9HFMcYRxvHIEcqhzVHOIdAh0oHTYdRB1WHX8dqh2zHbwdxR3OHdcd4B3pHfId+x4EAAEAAAAEM/dfIF"
        "M2Xw889QADA+gAAAAA1C4gUgAAAADUZuIj/Oj+nQVQBMIAAAAHAAIAAAAAAAB4nHXTO2gUYRTF8f8945KNiRETV5PdZHfVbNRkxRHH8W187II2"
        "CqIhKXyClQp2Ftopio3EIoViby+2EYQgNkFEG7UQRMVGMJgHouwn82UDkiXFj3Pu3GEYhm/0iBt8AZ1yP5YSDLmvukysI+S8+8R6TKtaiBezb8"
        "S6R05jxFbysJKbtJJ7YSVXs0NuSneIlSIOMnTqAbH3lNySzhB7Sb9CrAopbaBJdyk3GHQ/gtOkdNL91jk34/XRpj4ySwlGyGiIyD7RldAweVXp"
        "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"
    ),
}


FONT_NOTICE = ("/* Fira Sans, embedded below: copyright (c) 2012-2015 The Mozilla Foundation and Telefonica S.A., "
               "licensed under the SIL Open Font License 1.1 (https://openfontlicense.org). Full text: LICENSES/"
               "OFL-1.1-FiraSans.txt at https://github.com/freddiedavis/td5-launcher */")


def font_css():
    return FONT_NOTICE + "\n" + "\n".join(
        f'@font-face {{ font-family:"Fira Sans"; font-style:normal; font-weight:{w}; font-display:block; '
        f'src:url(data:font/woff;base64,{data}) format("woff"); }}' for w, data in FIRA_WOFF.items())


PAGE = PAGE_TEMPLATE.replace("/*FONTS*/", font_css())



def main():
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)

    def shutdown(*_):
        MGR.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    try:
        server.serve_forever()
    finally:
        MGR.stop()
        server.server_close()


if __name__ == "__main__":
    if sys.argv[1:2] in (["--check"], ["--update"], ["--rollback"]):
        sys.exit(cli_update({"--check": "check", "--update": "install", "--rollback": "rollback"}[sys.argv[1]]))
    main()
