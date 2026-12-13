"""Updating the launcher from GitHub: check, install, roll back, and what it refuses.

A bare repo in a temporary folder stands in for GitHub, and the launcher's REPO_DIR, BACKUP_DIR
and LAUNCHER_FILE point into a temporary home. Installs start a real trial copy of launcher.py
on a spare port, as on the Pi, so a few of these take some seconds.
"""
import http.client
import http.server
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fake_github import FakeGitHub

ROOT = Path(__file__).resolve().parent.parent
BASE = (ROOT / "launcher.py").read_bytes()
V1 = BASE + b"\n# version 1\n"
V2 = BASE + b"\n# version 2\n"
V3 = BASE + b"\n# version 3\n"
BY_HAND = BASE + b"\n# copied across by hand\n"


@pytest.fixture
def gh(tmp_path, launcher, monkeypatch):
    home = tmp_path / "home"
    app = home / "td5-launcher"
    app.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))          # the trial copies run in this home too
    monkeypatch.setattr(launcher, "REPO_DIR", app / "repo")
    monkeypatch.setattr(launcher, "BACKUP_DIR", app / "backups")
    monkeypatch.setattr(launcher, "LAUNCHER_FILE", app / "launcher.py")
    return FakeGitHub(tmp_path, app)


def run(launcher, what):
    """One check, install or roll back, start to finish: (ok, log, the SelfUpdate)."""
    su = launcher.SelfUpdate()
    ok = su._run(what, restart=False)
    return ok, "\n".join(su.lines), su


def three_versions(gh):
    """v1 installed from GitHub, then a README-only commit and v2 and v3 on main."""
    a = gh.commit("First version", V1, readme="one")
    gh.commit("README only", readme="two")
    b = gh.commit("Second version", V2)
    c = gh.commit("Third version: a longer subject line", V3)
    gh.set_up()
    gh.install(V1)
    return a, b, c


def test_not_set_up(launcher, gh):
    gh.install(V1)
    ok, log, su = run(launcher, "check")
    assert not ok
    assert "Not set up" in log and "td5-setup.sh" in log
    st = su.state()
    assert st["set_up"] is False and st["branch"] is None
    assert st["installed"]["known"] is False
    ok, log, _ = run(launcher, "install")
    assert not ok and gh.installed() == V1


def test_check_lists_the_launcher_changes(launcher, gh):
    a, b, c = three_versions(gh)
    ok, log, su = run(launcher, "check")
    assert ok
    res = su.result
    assert res["branch"] == "main" and res["target"] == c and not res["up_to_date"] and not res["older"]
    assert [x["short"] for x in res["commits"]] == [c[:7], b[:7]]     # not the README one, not v1
    assert res["subject"] == "Third version: a longer subject line"
    assert f"{c[:7]} from 04 Dec 2026 can be installed" in log
    st = su.state()
    assert st["set_up"] and st["branch"] == "main" and st["backups"] == 0
    assert st["installed"]["short"] == a[:7] and st["installed"]["subject"] == "First version"
    assert gh.installed() == V1                                         # a check changes nothing


def test_install_swaps_backs_up_and_is_then_up_to_date(launcher, gh):
    a, b, c = three_versions(gh)
    ok, log, su = run(launcher, "install")
    assert ok, log
    assert gh.installed() == V3
    assert "it served the page and its status" in log and "Installed" in log
    (name,) = gh.backups()
    assert name.endswith(f"-{a[:7]}.py")
    assert (gh.app / "backups" / name).read_bytes() == V1
    assert (gh.app / "launcher.py.bak").read_bytes() == V1
    assert not (gh.app / "launcher.py.new").exists()
    st = su.state()
    assert st["installed"]["short"] == c[:7] and st["last"] == "install"
    assert st["result"]["up_to_date"] and st["result"]["commits"] == []   # the screen says so
    assert gh.git("rev-parse", "HEAD", cwd=gh.app / "repo") == c      # the clone follows along
    ok, log, su = run(launcher, "check")
    assert ok and su.result["up_to_date"] and "Up to date" in log
    ok, log, _ = run(launcher, "install")
    assert not ok and gh.backups() == [name]                           # nothing to do, nothing done


def test_a_copy_put_there_by_hand(launcher, gh):
    a, b, c = three_versions(gh)
    gh.install(BY_HAND)
    ok, log, su = run(launcher, "check")
    assert ok and "copied across by hand" in log
    assert [x["short"] for x in su.result["commits"]] == [c[:7], b[:7], a[:7]]
    ok, log, _ = run(launcher, "install")
    assert ok, log
    (name,) = gh.backups()
    assert name.endswith("-by-hand.py") and (gh.app / "backups" / name).read_bytes() == BY_HAND


def test_a_version_that_does_not_compile_is_refused(launcher, gh):
    three_versions(gh)
    gh.commit("Broken", b"def broken(:\n    pass\n")
    ok, log, _ = run(launcher, "install")
    assert not ok
    assert "doesn't compile (line 1" in log and "Nothing was changed" in log
    assert gh.installed() == V1 and gh.backups() == [] and not (gh.app / "launcher.py.bak").exists()
    assert not (gh.app / "launcher.py.new").exists()


def test_a_version_that_stops_as_it_starts_is_refused(launcher, gh):
    three_versions(gh)
    gh.commit("Crashes", b"raise RuntimeError('boom at start')\n" + V3)
    ok, log, _ = run(launcher, "install")
    assert not ok
    assert "The trial copy failed: it stopped as it started: RuntimeError: boom at start" in log
    assert gh.installed() == V1 and gh.backups() == []
    assert not (gh.app / "launcher.py.new").exists()


def test_a_version_that_never_serves_is_refused(launcher, gh, monkeypatch):
    three_versions(gh)
    gh.commit("Hangs", b"import time\ntime.sleep(60)\n" + V3)
    real = launcher.trial_run
    monkeypatch.setattr(launcher, "trial_run", lambda path: real(path, wait=3))
    ok, log, _ = run(launcher, "install")
    assert not ok and "it didn't answer within 3 s" in log
    assert gh.installed() == V1 and gh.backups() == []


def test_roll_back_puts_the_last_one_back_and_again_undoes_it(launcher, gh):
    three_versions(gh)
    assert run(launcher, "install")[0]
    ok, log, su = run(launcher, "rollback")
    assert ok, log
    assert gh.installed() == V1 and len(gh.backups()) == 2
    assert su.result is None                        # GitHub's is newer again: check again to see
    ok, log, _ = run(launcher, "rollback")
    assert ok, log
    assert gh.installed() == V3                     # the newest backup is the one rolled back from


def test_roll_back_with_no_backup(launcher, gh):
    three_versions(gh)
    ok, log, _ = run(launcher, "rollback")
    assert not ok and "no backup" in log and gh.installed() == V1


def test_backups_are_trimmed(launcher, gh, monkeypatch):
    a, b, c = three_versions(gh)
    monkeypatch.setattr(launcher, "KEEP_BACKUPS", 2)
    old = gh.app / "backups"
    old.mkdir()
    for i in range(3):
        p = old / f"launcher-2026010{i}-120000-by-hand.py"
        p.write_bytes(BY_HAND)
        os.utime(p, ns=(i * 10**9, i * 10**9))
    assert run(launcher, "install")[0]
    kept = gh.backups()
    assert len(kept) == 2 and kept[0] == "launcher-20260102-120000-by-hand.py"   # the newest two
    assert kept[1].endswith(f"-{a[:7]}.py")


def test_an_older_branch_is_not_installed(launcher, gh):
    gh.commit("First version", V1)
    main = gh.commit("Second version", V2)
    newer = gh.commit("Third version, on a branch", V3, branch="feature")
    gh.set_up("main")
    gh.install(V3)                                  # installed from the branch, ahead of main
    ok, log, su = run(launcher, "check")
    assert ok and su.result["older"] and su.result["target"] == main
    assert "older than the launcher installed" in log
    ok, log, _ = run(launcher, "install")
    assert not ok and gh.installed() == V3 and gh.backups() == []
    assert su.state()["installed"]["short"] == newer[:7]


def test_following_a_branch_that_was_deleted(launcher, gh):
    gh.commit("First version", V1)
    gh.commit("On a branch", V2, branch="feature")
    gh.set_up("feature")
    gh.install(V1)
    gh.git("push", "-q", "origin", "--delete", "feature")
    ok, log, _ = run(launcher, "check")
    assert not ok and "GitHub has no branch feature" in log and "switch main" in log


def test_github_out_of_reach(launcher, gh):
    three_versions(gh)
    gh.git("remote", "set-url", "origin", str(gh.root / "nowhere.git"), cwd=gh.app / "repo")
    ok, log, _ = run(launcher, "install")
    assert not ok and "Couldn't reach GitHub" in log and gh.installed() == V1


def test_not_while_the_cable_is_in_use(launcher, gh):
    three_versions(gh)
    launcher.claim_cable("a test job")
    try:
        su = launcher.SelfUpdate()
        for what in ("install", "rollback"):
            with pytest.raises(launcher.LaunchError, match="busy with a test job"):
                su.start(what)
        su.start("check")                           # a check doesn't touch the cable or restart
        for _ in range(200):
            if not su.state()["busy"]:
                break
            time.sleep(0.1)
        assert su.ok
        with pytest.raises(launcher.LaunchError, match="Unknown"):
            su.start("anything")
    finally:
        launcher.free_cable()


def test_waits_for_the_cable_before_restarting(launcher, gh):
    su = launcher.SelfUpdate()
    launcher.claim_cable("the brake test")
    try:
        assert su._cable_quiet(limit=1.5) is False
        assert su.lines == ["Waiting for the brake test to finish before restarting."]
        threading.Timer(1.0, launcher.free_cable).start()
        assert su._cable_quiet(limit=10) is True
    finally:
        launcher.free_cable()


def test_restarts_itself_after_an_install(launcher, gh):
    three_versions(gh)
    su = launcher.SelfUpdate()
    su._runs_installed = lambda: True
    restarts = []
    su._restart = lambda: restarts.append(su.state())
    assert su._run("install")
    assert len(restarts) == 1 and restarts[0]["restarting"] and not restarts[0]["busy"]
    assert su.lines[-1] == "Restarting..."


def test_a_job_started_meanwhile_holds_off_the_restart(launcher, gh):
    """A job that took the cable while the update ran (from the screen while it updates by SSH,
    say) finishes before the restart, and if it doesn't, there's no restart."""
    three_versions(gh)
    su = launcher.SelfUpdate()
    su._runs_installed = lambda: True
    restarts = []
    su._restart = lambda: restarts.append(time.monotonic())
    launcher.claim_cable("the brake test")
    try:
        freed = []
        threading.Timer(4, lambda: (freed.append(time.monotonic()), launcher.free_cable())).start()
        assert su._run("install")
        assert "Waiting for the brake test to finish before restarting." in su.lines
        assert len(restarts) == 1 and restarts[0] >= freed[0]
        assert run(launcher, "rollback")[0]

        su = launcher.SelfUpdate()
        su._runs_installed = lambda: True
        su._restart = lambda: restarts.append(time.monotonic())
        real = su._cable_quiet
        su._cable_quiet = lambda: real(limit=1)
        launcher.claim_cable("the brake test")
        assert su._run("install")
        assert len(restarts) == 1 and not su.restarting
        assert "hasn't restarted" in su.lines[-1] and gh.installed() == V3
    finally:
        launcher.free_cable()


# ---- over SSH: launcher.py --check / --update / --rollback ----
def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def cli(gh, port, *args, timeout=120):
    env = {**os.environ, "HOME": str(gh.app.parent), "TD5_PORT": str(port)}
    return subprocess.run([sys.executable, str(gh.app / "launcher.py"), *args], env=env,
                          capture_output=True, text=True, timeout=timeout)


def test_cli_with_no_launcher_running(launcher, gh):
    a, b, c = three_versions(gh)
    port = free_port()
    r = cli(gh, port, "--check")
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"{c[:7]} from 04 Dec 2026 can be installed" in r.stdout
    r = cli(gh, port, "--update")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Installed" in r.stdout and "Now reboot" in r.stdout and gh.installed() == V3
    r = cli(gh, port, "--update")
    assert r.returncode == 0 and "Up to date" in r.stdout and len(gh.backups()) == 1
    r = cli(gh, port, "--rollback")
    assert r.returncode == 0 and gh.installed() == V1


def test_cli_with_an_older_launcher_running(launcher, gh):
    """The first launcher with updates is copied across by hand while the old one still runs:
    that one answers 404, so the update is done in the CLI's own process."""
    three_versions(gh)

    class Old(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(404)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Not found")

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Old)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        r = cli(gh, srv.server_address[1], "--update")
    finally:
        srv.shutdown()
        srv.server_close()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "older and can't update itself" in r.stdout and "Now reboot" in r.stdout
    assert gh.installed() == V3


def run_id(port):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", "/api/health", headers={"Host": f"127.0.0.1:{port}"})
    r = conn.getresponse()
    body = json.loads(r.read())
    conn.close()
    return body["run"]


def test_cli_asks_the_running_launcher_which_restarts_itself(launcher, gh):
    """The usual case on the Pi: the kiosk's launcher does the update, restarts in the same
    process (so the autostart is undisturbed) and comes back as the new version."""
    a, b, c = three_versions(gh)
    port = free_port()
    env = {**os.environ, "HOME": str(gh.app.parent), "TD5_PORT": str(port)}
    proc = subprocess.Popen([sys.executable, str(gh.app / "launcher.py")], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        for _ in range(100):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)
        before = run_id(port)
        r = cli(gh, port, "--update")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "Restarting..." in r.stdout
        assert run_id(port) != before                # so a page left open reloads
        assert f"Running {c[:7]} from 04 Dec 2026, Third version: a longer subject line." in r.stdout
        assert proc.poll() is None                   # the same process, now running the new file
        assert gh.installed() == V3 and len(gh.backups()) == 1
        r = cli(gh, port, "--check")
        assert r.returncode == 0 and "Up to date" in r.stdout
    finally:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
