"""One job on the cable at a time, and openhood's recovery after the engine ECU refuses it."""
import threading
import time

import pytest

from conftest import environ

LAST_SESSION = "The engine ECU still has the last session open. Wait 15 seconds and connect again."


@pytest.fixture
def d2_installed(launcher, tmp_path, monkeypatch):
    """Enough of a discovery2-diag for the jobs' install checks to pass. Nothing gets started:
    every test here is refused before a helper would run."""
    (tmp_path / "src" / "d2diag" / "slabs").mkdir(parents=True)
    monkeypatch.setattr(launcher, "D2_DIR", tmp_path)
    with environ(TD5_CABLE="/dev/null"):
        yield


@pytest.fixture
def sleeper_tool(launcher, monkeypatch, tmp_path):
    """Tools that are a harmless `sleep` instead of the Dashboard or openhood."""
    monkeypatch.setattr(launcher, "command_for", lambda tool: (["sleep", "30"], tmp_path, {}))
    monkeypatch.setattr(launcher, "LOG_DIR", tmp_path / "logs")
    yield
    launcher.MGR.stop()


def test_second_claim_is_refused_until_freed(launcher, free_cable):
    launcher.claim_cable("the brake test")
    with pytest.raises(launcher.LaunchError, match="busy with the brake test"):
        launcher.claim_cable("the ABS check")
    launcher.free_cable()
    launcher.claim_cable("the ABS check")
    assert launcher.cable_job() == "the ABS check"


def test_only_one_of_two_racing_claims_wins(launcher, free_cable):
    wins, start = [], threading.Barrier(8)

    def claim(i):
        start.wait()
        try:
            launcher.claim_cable(f"job {i}")
            wins.append(i)
        except launcher.LaunchError:
            pass
    threads = [threading.Thread(target=claim, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(wins) == 1


def test_tool_cant_start_while_a_job_holds_the_cable(launcher, free_cable, sleeper_tool):
    launcher.MGR.start("d2")
    running = launcher.MGR.proc
    launcher.claim_cable("the ABS pump run")
    with pytest.raises(launcher.LaunchError, match="busy with the ABS pump run"):
        launcher.MGR.start("openhood")
    # refused before it stopped anything: the Dashboard is still the one running
    assert launcher.MGR.tool == "d2" and launcher.MGR.proc is running and running.poll() is None


@pytest.mark.parametrize("start", ["abs check", "abs clear", "abs pump", "abs live", "ecu info", "brake"])
def test_jobs_refuse_a_busy_cable_and_stay_idle(launcher, free_cable, d2_installed, start):
    launcher.claim_cable("the brake test" if start != "brake" else "the ABS check")
    call = {"abs check": launcher.ABS.start,
            "abs clear": lambda: launcher.ABS_TOOLS.start("clear"),
            "abs pump": lambda: launcher.ABS_TOOLS.start("pump"),
            "abs live": lambda: launcher.ABS_TOOLS.start("watch"),
            "ecu info": launcher.ECU.start,
            "brake": lambda: launcher.BRAKE.read("released")}[start]
    with pytest.raises(launcher.LaunchError, match="busy with"):
        call()
    assert not launcher.ABS.state()["running"]
    assert not launcher.ABS_TOOLS.state()["running"]
    assert not launcher.ECU.state()["running"]
    assert not launcher.BRAKE.busy          # a refused read doesn't leave the test stuck "reading"


def test_clear_or_pump_run_is_never_cut_short(launcher, monkeypatch):
    for mode in ("clear", "pump"):
        monkeypatch.setattr(launcher.ABS_TOOLS, "mode", mode)
        monkeypatch.setattr(launcher.ABS_TOOLS, "running", True)
        with pytest.raises(launcher.LaunchError, match="ABS job is still running"):
            launcher.cable_free_for_check()


def test_checks_dont_end_a_recording(launcher, monkeypatch):
    monkeypatch.setattr(launcher.GAUGES, "rec", {"started": time.monotonic()})
    with pytest.raises(launcher.LaunchError, match="drive is being recorded"):
        launcher.cable_free_for_check()


def test_openhood_waits_for_a_quiet_line(launcher, sleeper_tool):
    launcher.line_used()
    launcher.MGR.start("openhood", quiet=15, note="why")
    argv = launcher.MGR.proc.args
    assert argv[:3] == ["/bin/sh", "-c", 'sleep "$0" && exec "$@"'] and 14 <= int(argv[3]) <= 15
    left, note = launcher.MGR.waiting()
    assert 13 <= left <= 15 and note == "why"


def test_dashboard_isnt_delayed(launcher, sleeper_tool):
    launcher.line_used()
    launcher.MGR.start("d2")
    assert launcher.MGR.proc.args == ["sleep", "30"] and launcher.MGR.waiting() is None


# --- openhood refusal recovery ---------------------------------------------------------------

@pytest.fixture
def restarts(launcher, monkeypatch):
    calls = []
    monkeypatch.setattr(launcher.MGR, "tool", "openhood")
    monkeypatch.setattr(launcher.MGR, "start", lambda *a, **k: calls.append((a, k)))
    return calls


def state(status, error=None):
    return {"type": "state", "state": {"status": status, "error": error, "values": {}}}


def settle(calls, n):
    end = time.monotonic() + 2
    while len(calls) < n and time.monotonic() < end:
        time.sleep(0.01)
    time.sleep(0.05)
    return calls


def test_two_refusals_restart_openhood_after_15_s_quiet(launcher, restarts):
    feed = launcher.GaugeFeed()
    feed._apply(state("failed", LAST_SESSION))
    assert settle(restarts, 1) == []
    feed._apply(state("connecting"))
    feed._apply(state("failed", LAST_SESSION))
    (args, kwargs), = settle(restarts, 1)
    assert args == ("openhood",)
    assert kwargs["quiet"] == launcher.QUIET_AFTER_REFUSAL == 15 and kwargs["restart"] is True
    assert "kept its last session open" in kwargs["note"]


def test_restart_happens_at_most_once_a_minute(launcher, restarts):
    feed = launcher.GaugeFeed()
    for _ in range(6):
        feed._apply(state("failed", LAST_SESSION))
    assert len(settle(restarts, 2)) == 1


def test_connecting_in_between_starts_the_count_again(launcher, restarts):
    feed = launcher.GaugeFeed()
    feed._apply(state("failed", LAST_SESSION))
    feed._apply(state("connected"))
    feed._apply(state("failed", LAST_SESSION))
    assert settle(restarts, 1) == []


def test_other_failures_dont_restart_it(launcher, restarts):
    feed = launcher.GaugeFeed()
    for _ in range(3):
        feed._apply(state("failed", "no answer after fast init"))
    assert settle(restarts, 1) == []


def test_no_restart_once_openhood_has_been_left(launcher, restarts, monkeypatch):
    feed = launcher.GaugeFeed()
    monkeypatch.setattr(launcher.MGR, "tool", "d2")
    feed._apply(state("failed", LAST_SESSION))
    feed._apply(state("failed", LAST_SESSION))
    assert settle(restarts, 1) == []
