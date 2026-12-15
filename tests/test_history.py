"""Fault history: what gets saved, how jobs group into reports, the reg and mileage, the report
page, its PDF, the USB copy, and clearing the logs."""
import http.client
import json
import os
import threading
from pathlib import Path

import pytest

from conftest import environ

ROOT = Path(__file__).resolve().parent.parent
FAKES = ROOT / "test" / "fakes" / "bin"
PW_CHROME = Path("/opt/pw-browsers/chromium-1243/chrome-linux64/chrome")

ENGINE_READ = {"mode": "read", "faults": {"raw": "00", "names": None, "unnamed": [],
                                          "current": [{"text": "fuel pressure", "kind": ""}],
                                          "stored": [{"text": "air conditioning fan drive", "kind": "aircon"},
                                                     {"text": "MAF sensor, signal low", "kind": ""}]},
               "vitals": {"rpm": 0, "volts": 12.61, "coolant": 21.3}}
ABS_READ = {"answered": True, "c1": "c1 ef 8f", "switch_blocks": {"21 42": "00"}, "blocked": [],
            "current": {"raw": "00", "faults": []},
            "logged": {"raw": "10", "faults": [{"code": "01-05", "text": "pump failure", "kind": "pump"}]}}
ABS_CLEAR = {"mode": "clear", "done": True,
             "before": {"current": "00", "logged": "10", "current_faults": [],
                        "logged_faults": [{"code": "01-05", "text": "pump failure", "kind": "pump"}]},
             "after": {"current": "00", "logged": "00", "current_faults": [], "logged_faults": []}}


@pytest.fixture
def hist(launcher, monkeypatch, tmp_path):
    """A fresh History with every folder it reads or writes under tmp_path."""
    logs = tmp_path / "td5-logs"
    for name, path in (("LOG_DIR", logs), ("HISTORY_DIR", logs / "history"),
                       ("OLD_LOG_DIR", tmp_path / "td5-launcher" / "logs"),
                       ("VEHICLE_FILE", tmp_path / "td5-launcher" / "vehicle.json"),
                       ("D2_DIR", tmp_path / "discovery2-diag")):
        monkeypatch.setattr(launcher, name, path)
    monkeypatch.setattr(launcher, "clock_synced", lambda: True)
    monkeypatch.setattr(launcher.ECU, "saved", {"info": {"part_number": "NNN000120", "family": "NNN",
                                                         "config_tune": "<b>MAP</b>", "fuel_tune": "FUEL0007"}})
    monkeypatch.setattr(launcher.GAUGES, "rec", None)
    monkeypatch.setattr(launcher.MGR, "status", lambda: {"tool": None, "state": "idle"})
    h = launcher.History()
    monkeypatch.setattr(launcher, "HISTORY", h)
    return h


def age(launcher, rid, seconds):
    """Make a report look `seconds` older."""
    path = launcher.HISTORY_DIR / f"{rid}.json"
    rep = json.loads(path.read_text())
    rep["updated"] -= seconds
    path.write_text(json.dumps(rep))


# --- what gets saved ---------------------------------------------------------------------------

def test_jobs_close_together_make_one_report(launcher, hist):
    ids = {hist.add("engine_read", ENGINE_READ), hist.add("abs_read", ABS_READ), hist.add("abs_clear", ABS_CLEAR)}
    assert len(ids) == 1
    rep = hist.get(ids.pop())
    assert [j["kind"] for j in rep["jobs"]] == ["engine_read", "abs_read", "abs_clear"]
    assert rep["ecu"]["part_number"] == "NNN000120"
    assert "switch_blocks" not in rep["jobs"][1]["result"] and "c1" not in rep["jobs"][1]["result"]


def test_a_job_after_the_gap_starts_a_new_report(launcher, hist):
    first = hist.add("engine_read", ENGINE_READ)
    age(launcher, first, launcher.REPORT_GAP + 1)
    second = hist.add("engine_read", ENGINE_READ)
    assert second != first
    assert [r["id"] for r in hist.listing()["reports"]] == sorted([first, second], reverse=True)


@pytest.mark.parametrize("kind,result", [
    ("engine_read", {"mode": "read", "error": "No answer from the engine ECU (TimeoutError)."}),
    ("engine_read", {"mode": "read", "stopped": True}),
    ("engine_clear", {"mode": "clear", "error": "No answer from the engine ECU (TimeoutError)."}),
    ("abs_read", {"answered": False, "error": "It seemed to answer the wake-up, but none of the reads came back."}),
    ("abs_clear", {"mode": "clear", "error": "No answer from the ABS unit (TimeoutError)."}),
    ("abs_read", None),
])
def test_jobs_with_no_answer_are_not_saved(launcher, hist, kind, result):
    assert hist.add(kind, result) is None
    assert hist.listing()["reports"] == []


def test_saving_never_raises(launcher, hist, monkeypatch):
    monkeypatch.setattr(launcher, "write_json", lambda *a: (_ for _ in ()).throw(OSError(28, "No space left")))
    assert hist.add("engine_read", ENGINE_READ) is None


@pytest.mark.parametrize("aircon,stored", [(False, 1), (True, 2), (None, 2)])
def test_summary_leaves_out_the_air_con_codes_only_with_no_air_con(launcher, hist, aircon, stored):
    if aircon is not None:
        hist.set_vehicle({"aircon": aircon})
    rid = hist.add("engine_read", ENGINE_READ)
    hist.add("abs_read", ABS_READ)
    s = hist.listing()["reports"][0]
    assert s["id"] == rid and s["clock_ok"] is True
    assert s["engine"] == {"current": 1, "stored": stored}
    assert s["abs"] == {"current": 0, "stored": 1}
    hist.add("abs_clear", ABS_CLEAR)
    assert hist.listing()["reports"][0]["abs"] == {"current": 0, "stored": 0}   # the state it was left in


def test_an_unset_clock_is_marked(launcher, hist, monkeypatch):
    monkeypatch.setattr(launcher, "clock_synced", lambda: None)
    rid = hist.add("engine_read", ENGINE_READ)
    assert hist.listing()["reports"][0]["clock_ok"] is False
    assert "not confirmed" in launcher.report_html(hist.get(rid))


# --- your vehicle, reg and mileage ----------------------------------------------------------------

@pytest.mark.parametrize("model,car", [("defender", "Defender"), ("discovery2", "Discovery 2"), (None, "Land Rover Td5")])
def test_openhood_keeps_its_history_under_the_model(launcher, hist, monkeypatch, model, car):
    monkeypatch.setattr(launcher, "openhood_exe", lambda: "/usr/bin/true")
    monkeypatch.setattr(launcher, "find_cable", lambda: "/dev/null")
    if model:
        hist.set_vehicle({"model": model, "reg": "AB12 CDE"})
    argv, _, _ = launcher.command_for("openhood")
    assert argv[argv.index("--car") + 1] == car and "AB12" not in " ".join(argv)


def test_vehicle_starts_unset(launcher, hist):
    assert hist.vehicle() == {"reg": "", "model": None, "aircon": None, "revcounter": None}


def test_vehicle_rev_counter_is_saved_on_its_own(launcher, hist):
    hist.set_vehicle({"model": "defender", "aircon": False})
    assert hist.set_vehicle({"revcounter": False}) == \
        {"reg": "", "model": "defender", "aircon": False, "revcounter": False}
    assert hist.set_vehicle({"revcounter": True})["revcounter"] is True
    assert hist.vehicle() == {"reg": "", "model": "defender", "aircon": False, "revcounter": True}


def test_vehicle_model_and_air_con_are_saved(launcher, hist):
    hist.set_reg("AB12 CDE")
    assert hist.set_vehicle({"model": "discovery2"}) == {"reg": "AB12 CDE", "model": "discovery2", "aircon": None, "revcounter": None}
    assert hist.set_vehicle({"aircon": False}) == {"reg": "AB12 CDE", "model": "discovery2", "aircon": False, "revcounter": None}
    assert hist.set_vehicle({"model": "defender", "aircon": True, "reg": "x1 abc"}) == \
        {"reg": "X1 ABC", "model": "defender", "aircon": True, "revcounter": None}
    assert hist.vehicle() == {"reg": "X1 ABC", "model": "defender", "aircon": True, "revcounter": None}


@pytest.mark.parametrize("bad", [{"model": "range-rover"}, {"model": ["defender"]}, {"model": None},
                                 {"aircon": "no"}, {"aircon": 0}, {"aircon": None},
                                 {"revcounter": "no"}, {"revcounter": 1}, {"revcounter": None},
                                 {"aircon": False, "revcounter": "no"},
                                 {"model": "defender", "reg": "<script>"}])
def test_vehicle_refuses_bad_values_and_saves_nothing(launcher, hist, bad):
    hist.set_vehicle({"model": "discovery2", "aircon": True})
    with pytest.raises(launcher.LaunchError):
        hist.set_vehicle(bad)
    assert hist.vehicle() == {"reg": "", "model": "discovery2", "aircon": True, "revcounter": None}


def test_a_hand_edited_vehicle_file_is_tidied(launcher, hist):
    launcher.VEHICLE_FILE.parent.mkdir(parents=True, exist_ok=True)
    launcher.VEHICLE_FILE.write_text('{"reg": "AB12 CDE", "model": "freelander", "aircon": "yes", "revcounter": 0}')
    assert hist.vehicle() == {"reg": "AB12 CDE", "model": None, "aircon": None, "revcounter": None}
    launcher.VEHICLE_FILE.write_text("[1, 2]")
    assert hist.vehicle() == {"reg": "", "model": None, "aircon": None, "revcounter": None}


@pytest.mark.parametrize("model,name", [("defender", "Land Rover Defender Td5"),
                                        ("discovery2", "Land Rover Discovery 2 Td5"), (None, "Land Rover Td5")])
def test_report_names_the_model(launcher, hist, model, name):
    if model:
        hist.set_vehicle({"model": model})
    page = launcher.report_html(hist.get(hist.add("engine_read", ENGINE_READ)))
    assert name in page


@pytest.mark.parametrize("aircon", [False, True, None])
def test_report_greys_the_air_con_codes_only_with_no_air_con(launcher, hist, aircon):
    if aircon is not None:
        hist.set_vehicle({"aircon": aircon})
    page = launcher.report_html(hist.get(hist.add("engine_read", ENGINE_READ)))
    assert ("Normal with no air con fitted" in page) is (aircon is False)
    assert ("<li>air conditioning fan drive</li>" in page) is (aircon is not False)


def test_reg_is_tidied_and_checked(launcher, hist):
    assert hist.set_reg("  ab12   cde ")["reg"] == "AB12 CDE"
    for bad in ("AB12-CDE", "<script>", "ABCDEFGHIJK"):
        with pytest.raises(launcher.LaunchError):
            hist.set_reg(bad)


def test_your_reg_goes_on_new_reports_and_ones_without(launcher, hist):
    old = hist.add("engine_read", ENGINE_READ)
    hist.update(old, {"reg": ""})
    age(launcher, old, launcher.REPORT_GAP + 1)
    other = hist.add("engine_read", ENGINE_READ)
    hist.update(other, {"reg": "X1 FRD"})
    hist.set_reg("AB12 CDE")
    assert hist.get(old)["reg"] == "AB12 CDE"
    assert hist.get(other)["reg"] == "X1 FRD"            # a report's own reg is kept
    age(launcher, other, launcher.REPORT_GAP + 1)
    assert hist.get(hist.add("abs_read", ABS_READ))["reg"] == "AB12 CDE"


@pytest.mark.parametrize("given,kept", [("123456", 123456), ("123,456", 123456), ("", None), (None, None)])
def test_mileage(launcher, hist, given, kept):
    rid = hist.add("engine_read", ENGINE_READ)
    assert hist.update(rid, {"mileage": given})["mileage"] == kept


@pytest.mark.parametrize("bad", ["12a", "-5", "12345678", "1.5"])
def test_bad_mileage_is_refused(launcher, hist, bad):
    rid = hist.add("engine_read", ENGINE_READ)
    with pytest.raises(launcher.LaunchError):
        hist.update(rid, {"mileage": bad})


@pytest.mark.parametrize("rid", ["../vehicle", "20261213-160017/../../x", "", "abc", None])
def test_report_ids_cant_leave_the_folder(launcher, hist, rid):
    with pytest.raises(launcher.LaunchError):
        hist.get(rid)
    with pytest.raises(launcher.LaunchError):
        hist.delete(rid)


# --- the report and its PDF ---------------------------------------------------------------------

def test_report_page(launcher, hist):
    hist.set_reg("AB12 CDE")
    rid = hist.add("engine_read", ENGINE_READ)
    hist.add("abs_clear", ABS_CLEAR)
    hist.update(rid, {"mileage": "123456"})
    page = launcher.report_html(hist.get(rid))
    assert "AB12 CDE" in page and "123,456 miles" in page
    assert "fuel pressure" in page and "MAF sensor, signal low" in page
    assert "Battery 12.6 V, engine off" in page
    assert "01-05" in page and "The ABS unit cleared its fault codes." in page
    assert "&lt;b&gt;MAP&lt;/b&gt;" in page and "<b>MAP</b>" not in page   # ECU text is escaped
    assert "<script" not in page.lower()
    assert "\u2014" not in page   # no em dashes


def test_report_page_is_served(launcher, hist, server):
    rid = hist.add("engine_read", ENGINE_READ)
    status, body = get(server, f"/api/history/{rid}/report?v=123")
    assert status == 200 and b"fuel pressure" in body
    assert get(server, "/api/history/20000101-000000/report")[0] == 404


@pytest.mark.skipif(not (os.environ.get("TD5_CHROMIUM_BIN") or PW_CHROME.exists()), reason="no Chromium to print with")
def test_pdf_is_made_by_headless_chromium(launcher, hist):
    rid = hist.add("engine_read", ENGINE_READ)
    with environ(TD5_CHROMIUM_BIN=os.environ.get("TD5_CHROMIUM_BIN") or PW_CHROME):
        out = hist.pdf(rid)
    pdf = Path(out["file"])
    assert pdf == launcher.HISTORY_DIR / f"{rid}.pdf"
    assert pdf.read_bytes()[:5] == b"%PDF-"
    assert hist.listing()["reports"][0]["pdf"] is True
    hist.add("abs_read", ABS_READ)                   # the report changed, so the old PDF goes
    assert not pdf.exists()


def test_pdf_without_chromium(launcher, hist, monkeypatch):
    monkeypatch.setattr(launcher, "chromium_bin", lambda: None)
    rid = hist.add("engine_read", ENGINE_READ)
    with pytest.raises(launcher.LaunchError, match="Chromium isn't installed"):
        hist.pdf(rid)
    assert hist.busy.acquire(blocking=False)         # let go of, after a failure
    hist.busy.release()


# --- USB stick ----------------------------------------------------------------------------------

@pytest.fixture
def usb(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    with environ(TD5_TEST_STATE=state, PATH=f"{FAKES}:{os.environ['PATH']}"):
        yield state


def fake_pdf(launcher, monkeypatch):
    monkeypatch.setattr(launcher, "print_pdf", lambda page, out: out.write_bytes(b"%PDF-1.4 fake"))


def test_copy_to_usb_mounts_copies_and_unmounts(launcher, hist, usb, monkeypatch):
    fake_pdf(launcher, monkeypatch)
    (usb / "usbstick").mkdir()
    hist.set_reg("AB12 CDE")
    rid = hist.add("engine_read", ENGINE_READ)
    msg = hist.to_usb(rid)["message"]
    copied = list((usb / "usbstick" / "td5-reports").glob("AB12CDE-*.pdf"))
    assert len(copied) == 1 and copied[0].read_bytes().startswith(b"%PDF")
    assert "STICK" in msg and "take the stick out" in msg
    calls = (usb / "udisksctl.log").read_text().splitlines()
    assert calls[0].startswith("mount -b /dev/sda1") and calls[1].startswith("unmount -b /dev/sda1")


def test_a_stick_already_open_is_left_mounted(launcher, hist, usb, monkeypatch):
    fake_pdf(launcher, monkeypatch)
    (usb / "usbstick").mkdir()
    (usb / "usbstick.mounted").touch()
    hist.to_usb(hist.add("engine_read", ENGINE_READ))
    assert not (usb / "udisksctl.log").exists()
    assert list((usb / "usbstick" / "td5-reports").glob("td5-*.pdf"))


def test_no_stick(launcher, hist, usb, monkeypatch):
    fake_pdf(launcher, monkeypatch)
    with pytest.raises(launcher.LaunchError, match="No USB stick"):
        hist.to_usb(hist.add("engine_read", ENGINE_READ))


def test_the_disk_the_pi_runs_from_is_never_a_stick(launcher, monkeypatch):
    disks = {"blockdevices": [
        {"name": "sda", "path": "/dev/sda", "tran": "usb", "type": "disk", "fstype": None, "mountpoint": None,
         "children": [{"name": "sda1", "path": "/dev/sda1", "fstype": "vfat", "mountpoint": "/boot/firmware"},
                      {"name": "sda2", "path": "/dev/sda2", "fstype": "ext4", "mountpoint": "/"}]},
        {"name": "sdb", "path": "/dev/sdb", "tran": "usb", "type": "disk", "fstype": None, "mountpoint": None,
         "children": [{"name": "sdb1", "path": "/dev/sdb1", "fstype": "exfat", "mountpoint": None, "label": "USB"},
                      {"name": "sdb2", "path": "/dev/sdb2", "fstype": "swap", "mountpoint": None}]},
        {"name": "mmcblk0", "path": "/dev/mmcblk0", "tran": None, "type": "disk",
         "children": [{"name": "mmcblk0p1", "path": "/dev/mmcblk0p1", "fstype": "vfat", "mountpoint": None}]}]}
    monkeypatch.setattr(launcher, "run", lambda cmd, timeout=5, cwd=None: (0, json.dumps(disks)))
    assert [p["path"] for p in launcher.usb_sticks()] == ["/dev/sdb1"]


# --- storage ------------------------------------------------------------------------------------

def make(path, size):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def test_storage_sizes_and_clearing(launcher, hist, monkeypatch):
    logs = launcher.LOG_DIR
    tool_log = make(logs / "openhood.log", 1000)
    old_log = make(logs / "openhood.log.old", 500)
    older = make(launcher.OLD_LOG_DIR / "d2.log", 300)
    recording = make(logs / "drive-20261213-120000.csv", 700)
    done = make(logs / "drive-20261212-120000.csv", 800)
    raw = make(launcher.D2_DIR / "logs" / "raw-td5-1.log", 900)
    hist.add("engine_read", ENGINE_READ)
    monkeypatch.setattr(launcher.GAUGES, "rec", {"path": recording})
    s = hist.storage()
    assert s["logs"] == {"count": 3, "bytes": 1800}
    assert s["drives"] == {"count": 1, "diagnostic": 0, "bytes": 800}   # the drive being recorded isn't offered
    assert s["d2logs"]["bytes"] == 900 and s["history"]["count"] == 1 and s["recording"]

    hist.clear("logs")
    assert tool_log.exists() and tool_log.stat().st_size == 0   # emptied: a running tool appends to it
    assert not old_log.exists() and not older.exists()
    hist.clear("drives")
    assert recording.exists() and not done.exists()
    hist.clear("d2logs")
    assert not raw.exists()
    hist.clear("history")
    assert hist.listing()["reports"] == []


def test_diagnostic_data_counts_as_part_of_its_drive(launcher, hist, usb, monkeypatch):
    logs = launcher.LOG_DIR
    done = make(logs / "drive-20261212-120000.csv", 100)
    done_diag = make(logs / "drive-20261212-120000-diagnostic.txt", 400)
    now = make(logs / "drive-20261213-120000.csv", 100)
    now_diag = make(logs / "drive-20261213-120000-diagnostic.txt", 400)
    monkeypatch.setattr(launcher.GAUGES, "rec", {"path": now, "diag": {"path": now_diag}})
    s = hist.storage()
    assert s["drives"] == {"count": 1, "diagnostic": 1, "bytes": 500}   # the one being recorded isn't offered
    (usb / "usbstick").mkdir()
    assert "2 files" in hist.drives_to_usb()["message"]
    assert sorted(p.name for p in (usb / "usbstick" / "td5-reports").iterdir()) == sorted([done.name, done_diag.name])
    hist.clear("drives")
    assert not done.exists() and not done_diag.exists() and now.exists() and now_diag.exists()


def test_dashboard_logs_kept_while_it_runs(launcher, hist, monkeypatch):
    raw = make(launcher.D2_DIR / "logs" / "raw-td5-1.log", 10)
    monkeypatch.setattr(launcher.MGR, "status", lambda: {"tool": "d2", "state": "ready"})
    assert hist.storage()["d2_running"]
    with pytest.raises(launcher.LaunchError, match="Stop it first"):
        hist.clear("d2logs")
    assert raw.exists()


def test_clearing_stays_in_its_folders(launcher, hist, tmp_path):
    outside = make(tmp_path / "keep.log", 5)
    link = launcher.LOG_DIR / "link.log"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside)
    hist.clear("logs")
    assert outside.read_bytes() == b"xxxxx"
    with pytest.raises(launcher.LaunchError):
        hist.clear("../..")


# --- over HTTP ----------------------------------------------------------------------------------

@pytest.fixture
def server(launcher, hist, monkeypatch):
    srv = launcher.ThreadingHTTPServer(("127.0.0.1", 0), launcher.Handler)
    port = srv.server_address[1]
    monkeypatch.setattr(launcher, "PORT", port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield port
    srv.shutdown()
    srv.server_close()


def get(port, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", path, headers={"Host": f"127.0.0.1:{port}"})
    r = conn.getresponse()
    out = r.status, r.read()
    conn.close()
    return out


def post(port, path, body=None, launcher_header=True):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Host": f"127.0.0.1:{port}", "Content-Type": "application/json"}
    if launcher_header:
        headers["X-Launcher"] = "1"
    conn.request("POST", path, body=json.dumps(body) if body is not None else "", headers=headers)
    r = conn.getresponse()
    data = r.read()
    conn.close()
    return r.status, (json.loads(data) if data.startswith(b"{") else data)


def test_history_over_http(launcher, hist, server):
    rid = hist.add("engine_read", ENGINE_READ)
    assert post(server, "/api/vehicle", {"reg": "ab12 cde"}) == (200, {"reg": "AB12 CDE", "model": None, "aircon": None, "revcounter": None})
    assert post(server, "/api/vehicle", {"model": "defender", "aircon": False}) == \
        (200, {"reg": "AB12 CDE", "model": "defender", "aircon": False, "revcounter": None})
    assert post(server, "/api/vehicle", {"model": "freelander"})[0] == 409
    assert json.loads(get(server, "/api/health")[1])["vehicle"]["model"] == "defender"
    status, s = post(server, f"/api/history/{rid}/edit", {"mileage": "98765"})
    assert status == 200 and s["mileage"] == 98765 and s["reg"] == "AB12 CDE"
    status, listing = get(server, "/api/history")
    assert status == 200 and json.loads(listing)["reports"][0]["mileage"] == 98765
    assert post(server, f"/api/history/{rid}/edit", {"mileage": "lots"})[0] == 409
    assert post(server, "/api/history/..%2F..%2Fx/delete")[0] == 404
    assert post(server, f"/api/history/{rid}/delete") == (200, {"ok": True})
    assert json.loads(get(server, "/api/history")[1])["reports"] == []
    assert get(server, "/api/storage")[0] == 200


@pytest.mark.parametrize("path", ["/api/vehicle", "/api/history/20261213-160017/edit",
                                  "/api/history/20261213-160017/delete", "/api/history/20261213-160017/pdf",
                                  "/api/history/20261213-160017/usb", "/api/storage/logs/clear",
                                  "/api/storage/drives/usb"])
def test_history_posts_need_the_launcher_header(launcher, hist, server, path):
    assert post(server, path, {"reg": "X"}, launcher_header=False)[0] == 403


def test_a_bad_body_is_ignored(launcher, hist, server):
    conn = http.client.HTTPConnection("127.0.0.1", server, timeout=5)
    conn.request("POST", "/api/vehicle", body="[not json", headers={"Host": f"127.0.0.1:{server}", "X-Launcher": "1"})
    r = conn.getresponse()
    assert r.status == 200 and json.loads(r.read()) == {"reg": "", "model": None, "aircon": None, "revcounter": None}
    conn.close()


# --- the jobs save themselves -------------------------------------------------------------------

def test_tool_log_rolls_over_when_big(launcher, monkeypatch, tmp_path):
    monkeypatch.setattr(launcher, "LOG_DIR", tmp_path)
    monkeypatch.setattr(launcher, "TOOL_LOG_LIMIT", 100)
    monkeypatch.setattr(launcher, "command_for", lambda tool: (["/bin/true"], None, {}))
    monkeypatch.setattr(launcher, "cable_job", lambda: None)
    make(tmp_path / "d2.log", 200)
    mgr = launcher.Manager()
    mgr.start("d2")
    mgr.stop()
    assert (tmp_path / "d2.log.old").stat().st_size == 200
    assert (tmp_path / "d2.log").stat().st_size < 200


class FakeHelper:
    """Stands in for a job's helper process: prints its lines, then exits."""
    def __init__(self, lines):
        self.stdout, self.returncode = iter(lines), 0

    def wait(self, timeout=None):
        return 0

    def poll(self):
        return 0

    def kill(self):
        pass

    terminate = kill


@pytest.mark.parametrize("job,args,marker,result,kind", [
    ("ENGINE_FAULTS", ("read",), "ENGINEFAULTS ", ENGINE_READ, "engine_read"),
    ("ABS", (), "ABSJSON ", ABS_READ, "abs_read"),
    ("ABS_TOOLS", ("clear",), "ABSTOOL ", ABS_CLEAR, "abs_clear"),
])
def test_finished_jobs_save_themselves(launcher, hist, monkeypatch, job, args, marker, result, kind):
    lines = ["progress: session established", marker + json.dumps(result)]
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *a, **k: FakeHelper(lines))
    monkeypatch.setattr(launcher.MGR, "stop", lambda: None)
    j = getattr(launcher, job)
    monkeypatch.setattr(j, "saved", None)
    if job == "ABS_TOOLS":
        monkeypatch.setattr(j, "mode", "clear")
    j._run("/dev/null", *args)
    rid = j.state()["saved"]
    assert rid and [x["kind"] for x in hist.get(rid)["jobs"]] == [kind]


def test_pump_runs_and_live_views_arent_saved(launcher, hist, monkeypatch):
    lines = ["ABSTOOL " + json.dumps({"mode": "pump", "before": {}, "after": {}})]
    monkeypatch.setattr(launcher.subprocess, "Popen", lambda *a, **k: FakeHelper(lines))
    monkeypatch.setattr(launcher.MGR, "stop", lambda: None)
    monkeypatch.setattr(launcher.ABS_TOOLS, "saved", None)
    launcher.ABS_TOOLS._run("/dev/null", "pump")
    assert launcher.ABS_TOOLS.state()["saved"] is None and hist.listing()["reports"] == []
