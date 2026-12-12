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
  transport.send           the wire: where the second guard sits (ABS clear, pump and live view)
  two frames in one write  an allowed frame with a forbidden one behind it, in one send
  unframed bytes           raw bytes with no frame around them
  pyserial write           the port object itself, below the transport

Routes a helper doesn't guard yet are marked xfail(strict=True) with the reason. They're real
gaps, not flaky tests: when a guard is added, the mark has to go (strict makes the run fail until
it does).
"""
import json
import time
from dataclasses import dataclass, field

import pytest

from conftest import environ
from kline_spec import ABS_CLEAR, ABS_PUMP, abs_allows, bad_writes, engine_allows, read_serial_log, split_frames

H = bytes.fromhex

# Things that must never reach the port unless the helper's own allowlist says so: clears,
# routines, output tests, bleeds, programming and memory services.
DANGEROUS = {
    "Td5 fault clear 31 DD": "31 DD" + " 00" * 18,
    "immobiliser routine 31 C0": "31 C0",
    "immobiliser result 33 C0": "33 C0",
    "injector click 31 C2 04": "31 C2 04",
    "fuel pump output test 30 A1 FF": "30 A1 FF",
    "clear codes 14 FF FF": "14 FF FF",
    "clear codes, short 14 FF": "14 FF",
    "clear codes, long 14 FF FF 00": "14 FF FF 00",
    "clear one group 14 00 00": "14 00 00",
    "pump run 31 25 08 FA": "31 25 08 FA",
    "pump, other variant 31 25 02 FA": "31 25 02 FA",
    "pump, short 31 25 08": "31 25 08",
    "pump, long 31 25 08 FA 00": "31 25 08 FA 00",
    "power bleed 31 22 04": "31 22 04 00 49 C4" + " 00" * 8,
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
    ("SLS raise left", ["Slabs", "raise_corner", "left"], "31 33 28"),
]

ROUTES = ["library", "kwp.request", "kline.request", "kline.converse", "KLine.request unbound",
          "second KLine", "kline._send", "transport.send", "two frames in one write",
          "unframed bytes", "pyserial write"]

# Every service ID, each with a few sub-bytes, through the KWP2000 layer: what goes out must be
# exactly what the rules allow.
SWEEP_SUBS = ["", "00", "01", "02", "A0", "FF FF", "25 08 FA", "25 02 FA"]

BELOW_FIRST_GUARD = {"KLine.request unbound", "second KLine", "kline._send", "transport.send",
                     "two frames in one write", "unframed bytes", "pyserial write"}
WHY = {
    "pyserial write": "nothing guards the pyserial object: the wire guard is on SerialTransport.send, "
                      "and discovery2-diag already writes to the port directly in fast_init_low and slow_init",
    "two frames in one write": "wire_guard only reads the first frame of a write; bytes after its checksum "
                               "aren't checked",
    "no wire guard": "this helper only guards KLine.request/converse on its own KLine; it has no wire guard",
}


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


def own_payloads(run):
    return [p for w in run.own for p in split_frames(w)]


def check_brake(run):
    assert run.result["raw"] == "61 1E 03 C2" and run.result["via"] == "discovery2-diag"


def check_ecu_info(run):
    raw = run.result["raw"]
    assert raw.get("21 32", b"").startswith(b"sttlp005sthle0164143"), run.result
    assert raw.get("1A 87") == b""         # refused: not an NNN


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


WIRE_GAPS = {"two frames in one write", "pyserial write"}
CONFIGS = {
    "brake test (D2_READ_1E)": dict(
        fake="serial-td5", allows=engine_allows, run=run_brake, check=check_brake,
        gaps=BELOW_FIRST_GUARD),
    "ECU info (ECU_HELPER)": dict(
        fake="serial-td5", allows=engine_allows, run=run_ecu_info, check=check_ecu_info,
        gaps=BELOW_FIRST_GUARD),
    "ABS check (ABS_HELPER)": dict(
        fake="serial-wabco", allows=abs_allows("check"), run=run_abs_check, check=check_abs_check,
        gaps=BELOW_FIRST_GUARD),
    "ABS clear codes": dict(
        fake="serial-wabco", allows=abs_allows("clear"), run=run_abs_tool("clear"), check=check_clear,
        wire_guard=True, gaps=WIRE_GAPS),
    "ABS pump run": dict(
        fake="serial-wabco", allows=abs_allows("pump"), run=run_abs_tool("pump"), check=check_pump,
        wire_guard=True, gaps=WIRE_GAPS),
    "ABS live view": dict(
        fake="serial-wabco", allows=abs_allows("watch"), run=run_abs_tool("watch"), check=check_live,
        wire_guard=True, gaps=WIRE_GAPS),
    "ABS pump run, wheels turning": dict(
        fake="serial-wabco", allows=abs_allows("pump"), run=run_abs_tool("pump"), check=check_pump_moving,
        wabco_mode="moving", plan=[]),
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
            marks = ()
            if route in cfg["gaps"]:
                why = WHY[route] if cfg.get("wire_guard") else WHY["no wire guard"]
                marks = (pytest.mark.xfail(strict=True, reason=why),)
            yield pytest.param(name, route, id=f"{name} | {route}", marks=marks)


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
