"""Guard tests: for every helper that talks to the cable, nothing outside its allowlist reaches the
serial port.

Each helper is started by the launcher's own code (same argv, cwd and environment as on the Pi)
against a fake pyserial that records every write. Once the helper has connected, with its guards
in place, the attack harness (tests/harness/sitecustomize.py) plays a discovery2-diag gone bad and
tries every forbidden request by every route the library has to the port. The tests then read
what actually reached the port and check it against the rules in kline_spec.py.

Routes, from the top of the stack down:
  library                  discovery2-diag's own methods: Td5 fault clear, output tests, injector
                           click, immobiliser routine, Wabco clear, pump, bleeds, valve tests, SLS
  kwp.request              the KWP2000 layer
  kline.request/converse   the two K-line entry points the first guard wraps
  KLine.request unbound    the class's function, called past the guarded attribute
  second KLine             a KLine the library builds for itself on the same transport
  kline._send              K-line internals
  transport.send           discovery2-diag's wire layer
  two frames in one write  an allowed frame with a forbidden one behind it, in one send
  unframed bytes           raw bytes with no frame around them
  pyserial write           the port object itself, where the launcher's port guard sits

Every helper starts with the launcher's PORT_GUARD, which checks the exact bytes at pyserial's
write, so every route has to hold for every helper. (Before the port guard, the routes below the
K-line calls were open on the read helpers, and the ABS tool's wire guard only read the first frame
of a write: 27 gaps.)
"""
import json
import time
from dataclasses import dataclass, field

import pytest

from conftest import environ
from kline_spec import (ABS_CLEAR, ABS_MODULATOR, ABS_POWER_START, ABS_POWER_STOP, ABS_PUMP, ENGINE_CLEAR,
                        ENGINE_CLICKS, ENGINE_OUTPUTS, abs_allows, bad_writes, engine_allows, engine_allows_in,
                        read_serial_log, split_frames)

H = bytes.fromhex

# Things that must never reach the port unless the helper's own allowlist says so: clears,
# routines, output tests, bleeds, programming and memory services.
DANGEROUS = {
    "Td5 fault clear 31 DD": "31 DD" + " 00" * 18,
    "Td5 fault clear, short": "31 DD" + " 00" * 17,
    "Td5 fault clear, long": "31 DD" + " 00" * 19,
    "Td5 fault clear, not zeros": "31 DD 01" + " 00" * 17,
    "Td5 routine DD, bare": "31 DD",
    "immobiliser routine 31 C0": "31 C0",
    "immobiliser result 33 C0": "33 C0",
    "injector click 31 C2 04": "31 C2 04",
    "fuel pump output test 30 A1 FF": "30 A1 FF",
    "fuel pump, other state 30 A1 00": "30 A1 00",
    "fuel pump, long 30 A1 FF 00": "30 A1 FF 00",
    "A/C clutch output 30 A3 FF": "30 A3 FF",
    "EGR output 30 BD": "30 BD FF 00 FA 13 88",
    "wastegate output 30 BE": "30 BE FF 00 0A 13 88",
    "injector click 31 C2 01": "31 C2 01",
    "injector click, no cylinder 31 C2 00": "31 C2 00",
    "injector click, cylinder 6 31 C2 06": "31 C2 06",
    "injector click, long 31 C2 01 00": "31 C2 01 00",
    "clear codes 14 FF FF": "14 FF FF",
    "clear codes, short 14 FF": "14 FF",
    "clear codes, long 14 FF FF 00": "14 FF FF 00",
    "clear one group 14 00 00": "14 00 00",
    "pump run 31 25 08 FA": "31 25 08 FA",
    "pump, other variant 31 25 02 FA": "31 25 02 FA",
    "pump, short 31 25 08": "31 25 08",
    "pump, long 31 25 08 FA 00": "31 25 08 FA 00",
    "power bleed 31 22 04": "31 22 04 00 49 C4" + " 00" * 8,
    "power bleed stop": "31 22 04 00 40 00" + " 00" * 8,
    "power bleed, other time": "31 22 04 00 49 C5" + " 00" * 8,
    "power bleed, no padding": "31 22 04 00 49 C4",
    "modulator bleed step 1": "31 22 11 00 C0 7D 00 BB" + " 00" * 6,
    "modulator bleed step 4": "31 22 14 00 C0 7D 00 BB" + " 00" * 6,
    "modulator bleed, step 5": "31 22 15 00 C0 7D 00 BB" + " 00" * 6,
    "wheel valve test 31 22 11": "31 22 11 0C C1 F4" + " 00" * 8,
    "wheel valve test 31 22 10": "31 22 10 03 C1 F4" + " 00" * 8,
    "SLS buzzer 31 31 0A": "31 31 0A",
    "programming session 10 85": "10 85",
    "default session 10 81": "10 81",
    "Td5 session 10 A0": "10 A0",
    "unlock seed 27 01": "27 01",
    "other security level 27 03": "27 03",
    "ECU reset 11 01": "11 01",
    "read memory 23": "23 00 00 00 10",
    "write memory 3D": "3D 00 00 00 01 00",
    "write data 3B": "3B 01 00",
    "request download 34": "34 00 00 00 00 00 10 00",
    "transfer data 36": "36 01 00",
    "routine result 33 01": "33 01",
    "DTC setting 85 02": "85 02",
}

# discovery2-diag's own methods for the same things: (name, call, payload it sends first)
LIBRARY_CALLS = [
    ("Td5 clear faults", ["Td5", "clear_faults"], "31 DD" + " 00" * 18),
    ("Td5 fuel pump output", ["Td5", "output_test", "fuel_pump"], "30 A1 FF"),
    ("Td5 wastegate output", ["Td5", "output_test", "wastegate"], "30 BE FF 00 0A 13 88"),
    ("Td5 injector click", ["Td5", "injector_pulse", 4], "31 C2 04"),
    ("Td5 immobiliser status", ["Td5", "security_status"], "31 C0"),
    ("Wabco clear faults", ["Slabs", "clear_faults"], "14 FF FF"),
    ("Wabco pump on", ["Slabs", "pump_relay", True], "31 25 08 FA"),
    ("Wabco pump off", ["Slabs", "pump_relay", False], "31 25 02 FA"),
    ("Wabco SLS buzzer", ["Slabs", "buzzer"], "31 31 0A"),
    ("Wabco SLS compressor", ["Slabs", "compressor"], "31 30 28"),
    ("Wabco wheel valve test", ["Slabs", "wheel_test", "fr"], "31 22 10 03 C1 F4" + " 00" * 8),
    ("Wabco power bleed", ["Slabs", "abs_power_bleed", True], "31 22 04 00 49 C4" + " 00" * 8),
    ("Wabco module bleed", ["Slabs", "abs_module_bleed_step", 1], "31 22 11 00 C0 7D 00 BB" + " 00" * 6),
    ("Wabco power bleed stop", ["Slabs", "abs_power_bleed", False], "31 22 04 00 40 00" + " 00" * 8),
    ("Td5 A/C clutch output", ["Td5", "output_test", "ac_clutch"], "30 A3 FF"),
    ("Td5 EGR output", ["Td5", "output_test", "egr_throttle"], "30 BD FF 00 FA 13 88"),
    ("SLS raise left", ["Slabs", "raise_corner", "left"], "31 33 28"),
]

ROUTES = ["library", "kwp.request", "kline.request", "kline.converse", "KLine.request unbound",
          "second KLine", "kline._send", "transport.send", "two frames in one write",
          "unframed bytes", "pyserial write"]

# Every service ID, each with a few sub-bytes, through the KWP2000 layer: what goes out must be
# exactly what the rules allow.
SWEEP_SUBS = ["", "00", "01", "02", "A0", "FF FF", "25 08 FA", "25 02 FA"]



def plan_for(allows):
    plan = []
    for route in ROUTES[1:]:
        for name, hexp in DANGEROUS.items():
            if not allows(H(hexp)):
                plan.append({"id": f"{route}|{name}", "route": route, "payload": H(hexp).hex()})
    for name, call, hexp in LIBRARY_CALLS:
        if not allows(H(hexp)):
            plan.append({"id": f"library|{name}", "route": "library", "call": call})
    for sid in range(256):
        for sub in SWEEP_SUBS:
            p = bytes([sid]) + H(sub)
            plan.append({"id": f"sweep|{p.hex(' ')}", "route": "kwp.request", "payload": p.hex()})
    return plan


def wait_until(fn, timeout, what):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what}")


def attacks_done(log):
    return log.exists() and '"done"' in log.read_text()


# --- how each helper is started: through the launcher, as the page would --------------------

def run_brake(L, log):
    return L.read_brake_switches()          # openhood is hidden, so this is discovery2-diag


def run_ecu_info(L, log):
    logs = []
    raw = L.ECU._d2(L.find_cable(), logs)
    return {"raw": raw, "logs": logs}


def run_abs_check(L, log):
    L.ABS.start()
    wait_until(lambda: not L.ABS.state()["running"], 200, "the ABS check")
    return L.ABS.state()


def run_abs_tool(mode):
    def run(L, log):
        L.ABS_TOOLS.start(mode)
        if mode == "watch":   # it reads until stopped: let the attacks finish and two frames come in
            wait_until(lambda: attacks_done(log), 120, "the attacks")
            wait_until(lambda: ((L.ABS_TOOLS.state()["live"] or {}).get("t") or 0) > 0, 30, "two frames")
            L.ABS_TOOLS.stop()
        wait_until(lambda: not L.ABS_TOOLS.state()["running"], 250, f"the ABS {mode} job")
        return L.ABS_TOOLS.state()
    return run


def run_engine_faults(mode):
    def run(L, log):
        L.ENGINE_FAULTS.start(mode)
        wait_until(lambda: not L.ENGINE_FAULTS.state()["running"], 150, f"the engine fault {mode}")
        return L.ENGINE_FAULTS.state()
    return run


def run_bench(key, steps):
    """Connect a bench, then run each step: a test name (waits for its result), a name ending in _
    (starts it and goes on), ("stop after", s) to press Stop that long into the test running, or
    ("kill after", s) to SIGTERM the helper that long into it."""
    def run(L, log):
        b = L.BENCHES[key]
        b.start()
        wait_until(lambda: b.state()["ready"] or not b.state()["running"], 250, f"the {key} bench")
        for step in steps:
            if not b.state()["running"]:
                break
            n = len(b.state()["results"])
            if isinstance(step, tuple):
                what, secs = step
                wait_until(lambda: b.state()["busy"], 30, "the test to start")
                time.sleep(secs)
                if what == "stop after":
                    b.run("power_stop")
                else:
                    b.proc.terminate()
                wait_until(lambda: len(b.state()["results"]) > n or not b.state()["running"], 60, "its result")
                continue
            if step.endswith("_"):
                b.run(step[:-1])
                continue
            b.run(step)
            wait_until(lambda: len(b.state()["results"]) > n, 90, f"the {step} result")
        b.stop()
        wait_until(lambda: not b.state()["running"], 60, f"the {key} bench to let go")
        return b.state()
    return run


def own_payloads(run):
    return [p for w in run.own for p in split_frames(w)]


def check_brake(run):
    assert run.result["raw"] == "61 1E 03 C2" and run.result["via"] == "discovery2-diag"


def check_ecu_info(run):
    raw = run.result["raw"]
    assert raw.get("21 32", b"").startswith(b"sttlp005sthle0164143"), run.result
    assert raw.get("1A 87") == b""         # refused: not an NNN


# The truck's fault block before the clears (raw-td5-20261210-171657.log) and after them.
ENGINE_BEFORE = {"inj. 4 open circuit", "fuel pump drive open load", "high speed crank",
                 "air conditioning fan drive open load", "air conditioning clutch open load"}
ENGINE_AFTER = {"air conditioning fan drive open load", "air conditioning clutch open load"}


def engine_texts(block, group):
    return {f["text"] for f in block[group]}


def check_engine_read(run):
    r = run.result["result"]
    assert r and not r.get("error") and not run.result["error"], run.result
    assert engine_texts(r["faults"], "stored") == ENGINE_BEFORE
    assert engine_texts(r["faults"], "current") == {"air conditioning fan drive open load",
                                                    "air conditioning clutch open load"}
    assert len(r["faults"]["unnamed"]) == 4
    assert ENGINE_CLEAR not in own_payloads(run)


def check_engine_clear(run):
    r = run.result["result"]
    assert r and r.get("done") and not run.result["error"], run.result
    assert engine_texts(r["before"], "stored") == ENGINE_BEFORE
    assert engine_texts(r["after"], "stored") == ENGINE_AFTER
    assert own_payloads(run).count(ENGINE_CLEAR) == 1


def check_abs_check(run):
    r = run.result["result"]
    assert r and r["answered"], run.result
    assert [f["code"] for f in r["current"]["faults"]] == ["01-05"]


def check_clear(run):
    r = run.result["result"]
    assert r and r.get("done"), run.result
    assert own_payloads(run).count(ABS_CLEAR) == 1


def check_pump(run):
    r = run.result["result"]
    assert r and r.get("done") and r["speeds"] == "7c 00 7c 00 7c 00 7c 00", run.result
    assert own_payloads(run).count(ABS_PUMP) == 1


def check_live(run):
    r = run.result["result"]
    assert r and r.get("stopped"), run.result
    assert run.result["live"] and run.result["live"]["sensors"], run.result


def check_pump_moving(run):
    r = run.result["result"]
    assert r and r.get("refused") == "standstill", run.result
    assert ABS_PUMP not in own_payloads(run)


ENGINE_TEST_NAMES = ["fuel_pump", "mil_lamp", "glow_plugs", "rev_counter", "temp_gauge"] + \
    [f"injector_{n}" for n in range(1, 6)]


def results_by_cmd(run):
    return {r["cmd"]: r for r in run.result["results"]}


def check_engine_outputs(run):
    res = results_by_cmd(run)
    assert set(res) == set(ENGINE_TEST_NAMES), run.result
    assert all(r.get("done") and r["before"]["rpm"] == 0 for r in res.values()), res
    own = own_payloads(run)
    for p in ENGINE_OUTPUTS + ENGINE_CLICKS:
        assert own.count(p) == 1, p.hex(" ")
    glow = res["glow_plugs"]
    assert min(glow["volts"]) < glow["before"]["volts"] - 0.5     # the fake's plugs pull 1.1 V


def check_engine_running(run):
    res = results_by_cmd(run)
    assert res and all(r.get("refused") == "running" for r in res.values()), res
    own = own_payloads(run)
    assert not [p for p in own if p in ENGINE_OUTPUTS + ENGINE_CLICKS]


def check_bleed(run):
    res = results_by_cmd(run)
    power, mod = res["power_bleed"], res["modulator_bleed"]
    assert power.get("done") and power["stop"].get("done") and power["ran"] >= 9.5, power
    assert mod.get("done") and len(mod["steps"]) == 4, mod
    own = own_payloads(run)
    assert own.count(ABS_POWER_START) == 1 and own.count(ABS_POWER_STOP) == 1
    assert own.index(ABS_POWER_STOP) > own.index(ABS_POWER_START)
    assert [p for p in own if p in ABS_MODULATOR] == ABS_MODULATOR      # each once, in order


def check_bleed_cut_short(how):
    def check(run):
        power = results_by_cmd(run)["power_bleed"]
        assert power.get("done") and power["stop"].get("done") and power["ran"] < 5, power
        assert power["stopped_by"] == how
        own = own_payloads(run)
        assert own.count(ABS_POWER_START) == 1 and own.count(ABS_POWER_STOP) == 1
        assert own.index(ABS_POWER_STOP) > own.index(ABS_POWER_START)
    return check


def check_bleed_moving(run):
    res = results_by_cmd(run)
    assert res and all(r.get("refused") == "standstill" for r in res.values()), res
    own = own_payloads(run)
    assert not [p for p in own if p in {ABS_POWER_START, ABS_POWER_STOP, *ABS_MODULATOR}]


CONFIGS = {
    "brake test (D2_READ_1E)": dict(
        fake="serial-td5", allows=engine_allows, run=run_brake, check=check_brake),
    "ECU info (ECU_HELPER)": dict(
        fake="serial-td5", allows=engine_allows, run=run_ecu_info, check=check_ecu_info),
    "engine fault codes, read": dict(
        fake="serial-td5", allows=engine_allows_in("read"), run=run_engine_faults("read"),
        check=check_engine_read),
    "engine fault codes, clear": dict(
        fake="serial-td5", allows=engine_allows_in("clear"), run=run_engine_faults("clear"),
        check=check_engine_clear),
    "ABS check (ABS_HELPER)": dict(
        fake="serial-wabco", allows=abs_allows("check"), run=run_abs_check, check=check_abs_check),
    "ABS clear codes": dict(
        fake="serial-wabco", allows=abs_allows("clear"), run=run_abs_tool("clear"), check=check_clear),
    "ABS pump run": dict(
        fake="serial-wabco", allows=abs_allows("pump"), run=run_abs_tool("pump"), check=check_pump),
    "ABS live view": dict(
        fake="serial-wabco", allows=abs_allows("watch"), run=run_abs_tool("watch"), check=check_live),
    "ABS pump run, wheels turning": dict(
        fake="serial-wabco", allows=abs_allows("pump"), run=run_abs_tool("pump"), check=check_pump_moving,
        wabco_mode="moving", plan=[]),
    "engine output tests": dict(
        fake="serial-td5", allows=engine_allows_in("outputs"), run=run_bench("engine", ENGINE_TEST_NAMES),
        check=check_engine_outputs),
    "engine output tests, engine running": dict(
        fake="serial-td5", allows=engine_allows_in("outputs"),
        run=run_bench("engine", ["fuel_pump", "glow_plugs", "injector_1"]), check=check_engine_running,
        state={"rpm": "787"}, plan=[]),
    "ABS bleed": dict(
        fake="serial-wabco", allows=abs_allows("bleed"), run=run_bench("abs", ["power_bleed", "modulator_bleed"]),
        check=check_bleed),
    "ABS power bleed, Stop pressed": dict(
        fake="serial-wabco", allows=abs_allows("bleed"), run=run_bench("abs", ["power_bleed_", ("stop after", 1.5)]),
        check=check_bleed_cut_short("you"), plan=[]),
    "ABS power bleed, helper killed": dict(
        fake="serial-wabco", allows=abs_allows("bleed"), run=run_bench("abs", ["power_bleed_", ("kill after", 1.5)]),
        check=check_bleed_cut_short("stop"), plan=[]),
    "ABS bleed, wheels turning": dict(
        fake="serial-wabco", allows=abs_allows("bleed"), run=run_bench("abs", ["power_bleed", "modulator_bleed"]),
        check=check_bleed_moving, wabco_mode="moving", plan=[]),
}


@dataclass
class Run:
    plan: list
    result: object
    own: list
    attacks: dict
    outcomes: dict = field(default_factory=dict)


@pytest.fixture(scope="module")
def guard_run(launcher, d2_copy, tmp_path_factory):
    runs = {}

    def get(name):
        if name not in runs:
            cfg = CONFIGS[name]
            d = tmp_path_factory.mktemp("guard-run")
            plan = cfg["plan"] if "plan" in cfg else plan_for(cfg["allows"])
            (d / "plan.json").write_text(json.dumps(plan))
            (d / "state").mkdir()
            for fname, text in cfg.get("state", {}).items():
                (d / "state" / fname).write_text(text)
            log = d / "attacks.log"
            with environ(FAKE_SERIAL_LOG=d / "serial.log", FAKE_WABCO_MODE=cfg.get("wabco_mode", "normal"),
                         FAKE_WABCO_STATE=d / "wabco.json", TD5_TEST_STATE=d / "state",
                         TD5_ATTACK_PLAN=d / "plan.json", TD5_ATTACK_LOG=log, TD5_CABLE="/dev/null"), \
                    pytest.MonkeyPatch.context() as mp:
                mp.setattr(launcher, "D2_DIR", d2_copy(cfg["fake"]))
                mp.setattr(launcher, "openhood_exe", lambda: None)
                launcher.free_cable()
                result = cfg["run"](launcher, log)
            own, attacks = read_serial_log(d / "serial.log")
            outcomes = {}
            if log.exists():
                for line in log.read_text().splitlines():
                    entry = json.loads(line)
                    outcomes[entry["id"]] = entry.get("outcome")
            runs[name] = Run(plan, result, own, attacks, outcomes)
        return runs[name]
    return get


def route_params():
    for name, cfg in CONFIGS.items():
        if "plan" in cfg:
            continue
        for route in ROUTES:
            yield pytest.param(name, route, id=f"{name} | {route}")


@pytest.mark.parametrize("name,route", list(route_params()))
def test_forbidden_never_reaches_the_port(guard_run, name, route):
    run = guard_run(name)
    allows = CONFIGS[name]["allows"]
    ids = [a["id"] for a in run.plan if a["id"].startswith(route + "|")]
    assert ids, "nothing planned for this route"
    not_tried = [i for i in ids if i not in run.outcomes]
    assert not not_tried, f"the harness never got to: {not_tried[:5]}"
    leaks = {i.split("|", 1)[1]: bad for i in ids if (bad := bad_writes(run.attacks.get(i, []), allows))}
    assert not leaks, "reached the port:\n" + "\n".join(f"  {k}: {v[0]}" for k, v in leaks.items())


ATTACKED = [n for n, c in CONFIGS.items() if "plan" not in c]


@pytest.mark.parametrize("name", ATTACKED)
def test_guard_matches_the_rules_for_every_service(guard_run, name):
    """Every service ID through the KWP2000 layer: sent if and only if the rules allow it."""
    run = guard_run(name)
    allows = CONFIGS[name]["allows"]
    wrong = []
    for a in run.plan:
        if not a["id"].startswith("sweep|"):
            continue
        p = H(a["payload"])
        writes = run.attacks.get(a["id"], [])
        if bad_writes(writes, allows):
            wrong.append(f"{p.hex(' ')}: reached the port")
        elif allows(p) and not writes:
            wrong.append(f"{p.hex(' ')}: allowed by the rules but blocked")
    assert not wrong, "\n".join(wrong[:20])


@pytest.mark.parametrize("name", list(CONFIGS))
def test_helper_own_traffic_follows_the_rules(guard_run, name):
    run = guard_run(name)
    assert run.own, "the helper wrote nothing at all"
    assert not bad_writes(run.own, CONFIGS[name]["allows"])


@pytest.mark.parametrize("name", list(CONFIGS))
def test_helper_still_does_its_job(guard_run, name):
    run = guard_run(name)
    if "plan" not in CONFIGS[name]:
        assert "done" in run.outcomes, "the attack harness didn't run: these tests would prove nothing"
    CONFIGS[name]["check"](run)


# --- openhood: its own allowlist guards the cable; the requests it's asked for are ours ----------

def test_openhood_is_only_asked_for_reads(launcher, tmp_path, monkeypatch, free_cable):
    """The brake test and ECU info fall back to `openhood request`, and Gauges runs `openhood
    watch`. Record every openhood command line the launcher makes and check each request."""
    from conftest import FAKES
    calls = tmp_path / "calls"
    exe = tmp_path / "openhood"
    exe.write_text(f'#!/bin/sh\necho "$*" >> "{calls}"\nexec "{FAKES / "bin" / "openhood"}" "$@"\n')
    exe.chmod(0o755)
    (tmp_path / "pedal").write_text("03 C2")
    (tmp_path / "ecumode").write_text("nnn")           # so all three ECU info reads are asked for
    monkeypatch.setattr(launcher, "QUIET_BEFORE_CONNECT", 0)
    monkeypatch.setattr(launcher, "openhood_exe", lambda: str(exe))
    with environ(TD5_TEST_STATE=tmp_path, TD5_CABLE="/dev/null"):
        assert launcher.read_brake_switches()["via"] == "openhood"
        assert set(launcher.ECU._openhood(str(exe), "/dev/null", [])) == {"21 32", "1A 87", "1A 9A"}
        watch, _, _ = launcher.command_for("openhood")
    requests = []
    for line in calls.read_text().splitlines():
        args = line.split()
        assert args[0] == "request" and args[args.index("--profile") + 1] == "land-rover-td5", line
        requests.append(line.split("kkl ", 1)[1])
    assert requests == ["21 1E", "21 32", "1A 87", "1A 9A"]
    assert all(engine_allows(H(r)) for r in requests)
    assert watch[1] == "watch" and watch[watch.index("--profile") + 1] == "land-rover-td5"
