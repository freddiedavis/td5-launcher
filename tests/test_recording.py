"""Recording a drive: the CSV, the diagnostic data file with every line of openhood's traffic,
and the Mark button."""
import http.client
import json
import threading
import types

import pytest


@pytest.fixture
def feed(launcher, monkeypatch, tmp_path):
    """A fresh GaugeFeed writing into tmp_path, with openhood 'running' and no listener thread."""
    monkeypatch.setattr(launcher, "LOG_DIR", tmp_path)
    monkeypatch.setattr(launcher, "VEHICLE_FILE", tmp_path / "vehicle" / "vehicle.json")
    monkeypatch.setattr(launcher, "HISTORY_DIR", tmp_path / "history")
    monkeypatch.setattr(launcher, "clock_synced", lambda: True)
    monkeypatch.setattr(launcher.ECU, "saved", {"info": {"family": "MSB", "config_tune": "sttlp005",
                                                         "fuel_tune": "sthle016"}})
    monkeypatch.setattr(launcher.MGR, "tool", "openhood")
    monkeypatch.setattr(launcher.MGR, "status", lambda: {"tool": "openhood", "state": "ready"})
    monkeypatch.setattr(launcher.MGR, "waiting", lambda: None)
    monkeypatch.setattr(launcher.shutil, "disk_usage",
                        lambda p: types.SimpleNamespace(free=10 ** 10, total=10 ** 11, used=0))
    g = launcher.GaugeFeed()
    monkeypatch.setattr(g, "_ensure_listener", lambda: None)
    monkeypatch.setattr(launcher, "GAUGES", g)
    yield g
    g.stop_recording()


def line(t, arrow, data):
    return f"{t:.3f} {arrow} {data}"


def traffic(g, t, arrow="<-", data="0A 61 1C 26 42 26 6D 02 45 07 CE 9E"):
    g._apply({"type": "traffic", "line": line(t, arrow, data)})


def data_lines(path):
    return [x for x in path.read_text().splitlines() if not x.startswith("#")]


def openhood_part(x):
    """A data line without the launcher's seconds column."""
    return x.split(" ", 1)[1]


# --- a plain drive log -------------------------------------------------------------------------

def test_a_drive_log_has_no_diagnostic_file(launcher, feed, tmp_path):
    feed.start_recording()
    rec = feed.state()["recording"]
    assert rec["diagnostic"] is None and rec["marks"] == 0
    assert [p.suffix for p in tmp_path.iterdir()] == [".csv"]
    header = (tmp_path / rec["file"]).read_text().splitlines()[0]
    assert header == "time,seconds," + ",".join(launcher.RECORD_KEYS) + ",mark"


def test_rows_end_with_an_empty_mark(launcher, feed, tmp_path):
    feed.start_recording()
    feed._apply({"type": "values", "values": {"rpm": 800}})
    rows = (tmp_path / feed.state()["recording"]["file"]).read_text().splitlines()
    assert len(rows) == 2 and rows[1].endswith(",") and rows[1].count(",") == rows[0].count(",")


def test_traffic_isnt_kept_without_the_diagnostic_option(launcher, feed, tmp_path):
    feed.start_recording()
    traffic(feed, 10.0)
    assert len(list(tmp_path.iterdir())) == 1


# --- the diagnostic data file ------------------------------------------------------------------

def test_diagnostic_file_says_what_it_is(launcher, feed, tmp_path):
    feed.start_recording(diagnostic=True)
    rec = feed.state()["recording"]
    assert rec["diagnostic"] == rec["file"].replace(".csv", "-diagnostic.txt")
    text = (tmp_path / rec["diagnostic"]).read_text()
    assert text.startswith("# Td5 diagnostic data, for testing\n")
    assert "isn't needed for everyday use" in text and "Nothing extra was sent" in text
    assert f"The gauge values for the same drive are in {rec['file']}." in text
    assert "Engine ECU: MSB ECU, map sttlp005, fuel tune sthle016." in text
    assert "clock wasn't set" not in text and "Vehicle:" not in text
    assert "\u2014" not in text


def test_diagnostic_file_names_the_model_but_not_the_reg(launcher, feed, tmp_path):
    launcher.HISTORY.set_vehicle({"model": "discovery2", "reg": "AB12 CDE"})
    feed.start_recording(diagnostic=True)
    text = (tmp_path / feed.state()["recording"]["diagnostic"]).read_text()
    assert "# Vehicle: Land Rover Discovery 2 Td5.\n" in text and "AB12" not in text


def test_diagnostic_file_warns_about_an_unset_clock(launcher, feed, tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "clock_synced", lambda: False)
    monkeypatch.setattr(launcher.ECU, "saved", None)
    feed.start_recording(diagnostic=True)
    text = (tmp_path / feed.state()["recording"]["diagnostic"]).read_text()
    assert "so the date may be wrong" in text and "Engine ECU:" not in text


def test_every_line_both_ways_is_kept_as_it_came(launcher, feed, tmp_path):
    feed.start_recording(diagnostic=True)
    traffic(feed, 10.0, "->", "82 13 F1 21 1C C3")
    traffic(feed, 10.05, "<-", "0A 61 1C 26 42 26 6D 02 45 07 CE 9E")
    traffic(feed, 10.1, "->", "82 13 F1 3E 01 C5  (keep-alive)")
    lines = data_lines(tmp_path / feed.state()["recording"]["diagnostic"])
    assert [openhood_part(x) for x in lines] == [
        "10.000 -> 82 13 F1 21 1C C3", "10.050 <- 0A 61 1C 26 42 26 6D 02 45 07 CE 9E",
        "10.100 -> 82 13 F1 3E 01 C5  (keep-alive)"]
    assert all(0 <= float(x.split()[0]) < 5 for x in lines)
    assert feed.values["mapKpa"] == 97.94     # still decoded for the gauges


def test_the_lines_before_record_was_pressed_come_first(launcher, feed, tmp_path):
    for i in range(3):
        traffic(feed, 5.0 + i)               # gauges open, not recording yet
    feed.start_recording(diagnostic=True)
    traffic(feed, 8.0)
    text = (tmp_path / feed.state()["recording"]["diagnostic"]).read_text().splitlines()
    i, j = text.index("# from before Record was pressed"), text.index("# Record pressed")
    before = text[i + 1:j]
    assert [openhood_part(x).split()[0] for x in before] == ["5.000", "6.000", "7.000"]
    assert [round(float(x.split()[0])) for x in before] == [-2, -1, 0]   # from openhood's clock
    assert [openhood_part(x).split()[0] for x in text[j + 1:]] == ["8.000"]


def test_a_dropped_connection_fills_the_gap_without_repeats(launcher, feed, tmp_path):
    feed.start_recording(diagnostic=True)
    traffic(feed, 10.0)
    traffic(feed, 10.1)
    backlog = [line(t, "<-", "61 0D 00 6E") for t in (9.9, 10.0, 10.1, 10.2, 10.3)]
    feed._apply({"type": "state", "state": {"status": "connected", "values": {}}, "traffic": backlog})
    traffic(feed, 10.4)
    stamps = [openhood_part(x).split()[0] for x in data_lines(tmp_path / feed.state()["recording"]["diagnostic"])]
    assert stamps == ["10.000", "10.100", "10.200", "10.300", "10.400"]


def test_a_restarted_openhood_starts_its_clock_again(launcher, feed, tmp_path):
    feed.start_recording(diagnostic=True)
    traffic(feed, 120.0)
    backlog = [line(t, "->", "81 13 F7 81 0C") for t in (0.5, 0.6)]
    feed._apply({"type": "state", "state": {"status": "connected", "values": {}}, "traffic": backlog})
    text = (tmp_path / feed.state()["recording"]["diagnostic"]).read_text().splitlines()
    i = text.index("# openhood started again")
    assert [openhood_part(x).split()[0] for x in text[i + 1:]] == ["0.500", "0.600"]


def test_a_long_gap_is_noted(launcher, feed, tmp_path):
    feed.start_recording(diagnostic=True)
    traffic(feed, 10.0)
    feed._apply({"type": "state", "state": {"status": "connected", "values": {}},
                 "traffic": [line(60.0, "<-", "61 0D 00 6E")]})
    text = (tmp_path / feed.state()["recording"]["diagnostic"]).read_text()
    assert "# some lines are missing here" in text and "60.000 <- 61 0D 00 6E" in text


def test_the_diagnostic_file_stops_at_the_limit(launcher, feed, tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "RECORD_LIMIT", 1000)
    feed.start_recording(diagnostic=True)
    for i in range(600):
        traffic(feed, i / 10)
    assert feed.rec is None
    assert feed.state()["last_recording"]["reason"].startswith("Stopped at 200 MB")


# --- Mark ---------------------------------------------------------------------------------------

def test_marks_go_in_both_files_numbered(launcher, feed, tmp_path):
    feed.start_recording(diagnostic=True)
    feed._apply({"type": "values", "values": {"rpm": 3200}})
    st = feed.mark("Full throttle")
    assert st["recording"]["marks"] == 1 and st["recording"]["last_mark"]["label"] == "Full throttle"
    feed.mark("Lift off")                     # straight after: not held back by the row limit
    rec = feed.state()["recording"]
    rows = (tmp_path / rec["file"]).read_text().splitlines()
    assert [r.rsplit(",", 1)[1] for r in rows[-2:]] == ["1 Full throttle", "2 Lift off"]
    assert rows[-2].split(",")[2] == "3200"
    marks = [x for x in data_lines(tmp_path / rec["diagnostic"]) if " MARK " in x]
    assert [x.split(" ", 1)[1] for x in marks] == ["MARK 1 Full throttle", "MARK 2 Lift off"]


def test_marks_work_on_a_drive_log_too(launcher, feed, tmp_path):
    feed.start_recording()
    feed.mark("Something odd")
    rows = (tmp_path / feed.state()["recording"]["file"]).read_text().splitlines()
    assert rows[-1].endswith(",1 Something odd")


def test_only_the_listed_marks(launcher, feed):
    with pytest.raises(launcher.LaunchError, match="Nothing is being recorded"):
        feed.mark("Idle")
    feed.start_recording()
    for bad in ("x,y", None, "", "Idle\n"):
        with pytest.raises(launcher.LaunchError, match="Unknown mark"):
            feed.mark(bad)
    assert feed.state()["mark_names"] == launcher.MARKS


def test_stopping_says_what_was_saved(launcher, feed, tmp_path):
    feed.start_recording(diagnostic=True)
    traffic(feed, 1.0)
    feed.mark("Idle")
    feed.stop_recording()
    last = feed.state()["last_recording"]
    assert last["diagnostic"].endswith("-diagnostic.txt") and last["marks"] == 1 and last["diag_lines"] >= 2
    assert (tmp_path / last["diagnostic"]).exists()


# --- through the web page ------------------------------------------------------------------------

@pytest.fixture
def server(launcher, monkeypatch):
    srv = launcher.ThreadingHTTPServer(("127.0.0.1", 0), launcher.Handler)
    port = srv.server_address[1]
    monkeypatch.setattr(launcher, "PORT", port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield port
    srv.shutdown()
    srv.server_close()


def post(port, path, data=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    raw = json.dumps(data).encode() if data is not None else b""
    conn.request("POST", path, body=raw, headers={"X-Launcher": "1", "Host": f"127.0.0.1:{port}",
                                                 "Content-Type": "application/json"})
    r = conn.getresponse()
    out = r.status, json.loads(r.read() or b"{}")
    conn.close()
    return out


def test_record_and_mark_from_the_page(launcher, feed, server, tmp_path):
    status, st = post(server, "/api/gauges/record/start", {"diagnostic": True})
    assert status == 200 and st["recording"]["diagnostic"]
    status, st = post(server, "/api/gauges/record/mark", {"label": "Steady cruise"})
    assert status == 200 and st["recording"]["marks"] == 1
    status, st = post(server, "/api/gauges/record/stop")
    assert status == 200 and st["last_recording"]["marks"] == 1


def test_only_true_asks_for_diagnostic_data(launcher, feed, server):
    status, st = post(server, "/api/gauges/record/start", {"diagnostic": "yes"})
    assert status == 200 and st["recording"]["diagnostic"] is None
