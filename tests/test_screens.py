"""Every screen at the Pi's 1000x600 CSS px: no page errors, no em dashes, nothing wider than the
screen, and the main screens (Home and both Gauges pages) don't scroll.

Starts launcher.py with the fakes, like tools/run-dev.sh but in a temporary home, on port 8000
(the port is fixed in launcher.py), so stop a running dev launcher first. Screenshots go to
test/screens/. Needs Playwright for Python: pip install playwright && playwright install chromium.
TD5_CHROMIUM can point at a Chromium binary to use instead of Playwright's own.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fake_github import FakeGitHub

playwright = pytest.importorskip("playwright.sync_api", reason="Playwright for Python isn't installed")

pytestmark = pytest.mark.screens
ROOT = Path(__file__).resolve().parent.parent
FAKES = ROOT / "test" / "fakes"
SHOTS = ROOT / "test" / "screens"
BASE = "http://127.0.0.1:8000"
HOME = {}   # the dev launcher's temporary home, for the screens that change it


def chromium_for_pdfs():
    """The History screen's PDFs: Playwright's own Chromium stands in for the Pi's."""
    exe = os.environ.get("TD5_CHROMIUM")
    if not exe:
        with playwright.sync_playwright() as p:
            exe = p.chromium.executable_path
    return exe


def port_busy(port):
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


@pytest.fixture(scope="module")
def dev_launcher(tmp_path_factory, d2_copy):
    if port_busy(8000) or port_busy(4848):
        pytest.skip("port 8000 or 4848 is in use: stop the dev launcher first")
    home = tmp_path_factory.mktemp("screens-home")
    state = home / "state"
    for d in ("td5-launcher", "td5-logs", ".local/bin", "bl/10-0045"):
        (home / d).mkdir(parents=True)
    state.mkdir()
    (home / "bl/10-0045/max_brightness").write_text("255")
    (home / "bl/10-0045/brightness").write_text("255")
    (state / "pedal").write_text("03 C2")
    (home / ".local/bin/openhood").symlink_to(FAKES / "bin" / "openhood")
    shutil.copytree(d2_copy("serial-wabco"), home / "discovery2-diag")
    os.remove(home / "discovery2-diag" / "src" / "sitecustomize.py")      # no attacks here
    shutil.copy(ROOT / "reference" / "defender-1999" / "ecu-info.json", home / "td5-launcher")
    # The Update screen: a stand-in for GitHub with newer launchers than the one installed.
    gh = FakeGitHub(tmp_path_factory.mktemp("github"), home / "td5-launcher")
    base = (ROOT / "launcher.py").read_bytes()
    gh.commit("Test: the version installed", base + b"\n# 1\n")
    gh.commit("Test: README only", readme="test")
    gh.commit("Test: a second version", base + b"\n# 2\n")
    gh.commit("Test: a third version, with a longer subject line to see how the list wraps on the "
              "Pi's screen", base + b"\n# 3\n")
    gh.set_up()
    gh.install(base + b"\n# 1\n")
    HOME["dir"], HOME["state"] = home, state
    env = {**os.environ, "HOME": str(home), "TD5_CABLE": "/dev/null",
           "TD5_BACKLIGHT_GLOB": str(home / "bl" / "*"), "TD5_TEST_STATE": str(state),
           "FAKE_SERIAL_LOG": str(state / "serial.log"), "FAKE_WABCO_MODE": "normal",
           "FAKE_WABCO_STATE": str(state / "wabco.json"),
           "FAKE_TD5_SERIAL": str(FAKES / "serial-td5" / "serial" / "__init__.py"),
           "PATH": f"{FAKES / 'bin'}{os.pathsep}{os.environ['PATH']}",
           "TD5_CHROMIUM_BIN": os.environ.get("TD5_CHROMIUM_BIN") or chromium_for_pdfs()}
    for k in ("TD5_ATTACK_PLAN", "TD5_ATTACK_LOG"):
        env.pop(k, None)
    proc = subprocess.Popen([sys.executable, str(ROOT / "launcher.py")], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    end = time.monotonic() + 15
    while not port_busy(8000):
        if time.monotonic() > end or proc.poll() is not None:
            proc.kill()
            pytest.fail("launcher.py didn't start")
        time.sleep(0.2)
    yield state
    proc.terminate()
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        proc.kill()


@pytest.fixture(scope="module")
def page(dev_launcher):
    SHOTS.mkdir(exist_ok=True)
    with playwright.sync_playwright() as p:
        exe = os.environ.get("TD5_CHROMIUM")
        browser = p.chromium.launch(**({"executable_path": exe} if exe else {}))
        pg = browser.new_page(viewport={"width": 1000, "height": 600})
        pg.errors = []
        pg.on("pageerror", lambda e: pg.errors.append(f"page error: {e}"))
        pg.on("console", lambda m: m.type == "error" and pg.errors.append(f"console: {m.text}"))
        pg.on("response", lambda r: r.status >= 400 and pg.errors.append(f"{r.status} {r.url}"))
        pg.goto(BASE + "/")
        pg.wait_for_timeout(1500)
        yield pg
        browser.close()


def look(page, name):
    page.wait_for_timeout(600)
    page.screenshot(path=str(SHOTS / f"{name}.png"))
    info = page.evaluate("""() => {
        const panel = [...document.querySelectorAll('main > section.panel')].find((s) => !s.hidden);
        const doc = document.scrollingElement;
        return {panel: panel && panel.id, docScrolls: doc.scrollHeight > innerHeight || doc.scrollWidth > innerWidth,
                overY: panel ? panel.scrollHeight - panel.clientHeight : 0,
                overX: panel ? panel.scrollWidth - panel.clientWidth : 0,
                emDash: document.body.innerText.includes('\\u2014')};
    }""")
    errors, page.errors[:] = list(page.errors), []
    return info, errors


def api(page, path, method="GET"):
    return page.evaluate("""([path, method]) => fetch(path, {method, headers: {'X-Launcher': '1'}})
                            .then((r) => r.json())""", [path, method])


def wait_api(page, path, done, timeout=120):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        st = api(page, path)
        if done(st):
            return st
        time.sleep(1)
    raise AssertionError(f"{path} didn't finish")


def go_home(page):
    page.keyboard.press("Escape")   # closes a picker or the keypad left open by the screen before
    page.click("#home")
    page.wait_for_timeout(500)


# (name, how to get there, main screen?)
def home(page): go_home(page)
def gauges_driving(page): page.click("#gauges-nav"); page.wait_for_timeout(4000)
def gauges_check(page): page.click("#gauges-nav"); page.click("[data-gpage='check']"); page.wait_for_timeout(2500)
def record_ready(page):
    page.wait_for_selector("#g-rec:not([disabled])", timeout=30000)


def recording(page):
    """Recording diagnostic data, whichever screen ran before, with no picker left open."""
    page.keyboard.press("Escape")
    if not api(page, "/api/gauges").get("recording"):
        gauges_record_choose(page)
        page.click("#rp-diag")
        page.wait_for_timeout(2500)


def gauges_record_choose(page):
    page.keyboard.press("Escape")
    gauges_check(page)
    record_ready(page)
    page.click("#g-rec")
def gauges_recording_diag(page): recording(page)
def gauges_mark(page): recording(page); page.click("#g-mark")


def gauges_marked(page):
    gauges_mark(page)
    page.click("#mp-keys [data-i='1']")
    page.wait_for_timeout(300)


def gauges_diag_saved(page):
    recording(page)
    page.click("#g-rec")
    page.wait_for_selector("#msg-title")


def vehicle_unset(page): go_home(page); page.click("#open-vehicle"); page.wait_for_timeout(500)


def vehicle_set(page):
    vehicle_unset(page)
    assert page.text_content("#veh-name") == "Not set yet"
    page.click("[data-model='defender']")
    page.wait_for_timeout(500)
    page.click("[data-aircon='false']")
    page.wait_for_timeout(800)
    assert page.text_content("#veh-msg") == "Saved."
    assert page.evaluate("getComputedStyle(document.querySelector('#veh-msg')).color") == "rgb(30, 132, 73)"   # --go
    assert page.get_attribute("[data-model='defender']", "aria-pressed") == "true"
    assert page.get_attribute("[data-aircon='false']", "aria-pressed") == "true"
    assert page.text_content("#veh-name") == "Defender Td5, no air con"
    assert api(page, "/api/health")["vehicle"] == {"reg": "", "model": "defender", "aircon": False, "revcounter": None}


def network(page): go_home(page); page.click("#open-net")
def brake(page): go_home(page); page.click("#open-brake")
def abs_start(page): go_home(page); page.click("#open-abs")
def clear_confirm(page): abs_start(page); page.click("#abs-clear-btn")
def pump_confirm(page): abs_start(page); page.click("#abs-pump-btn")
def ecu_saved(page): go_home(page); page.click("#open-ecu")


def abs_result(page):
    abs_start(page)
    page.click("#abs-run")
    wait_api(page, "/api/abscheck", lambda st: not st["running"])
    page.wait_for_timeout(1500)


def abs_live(page):
    abs_start(page)
    page.click("#abs-live-btn")
    wait_api(page, "/api/abstools", lambda st: st["live"] and st["live"]["t"] is not None)
    page.wait_for_timeout(1500)


def pump_result(page):
    pump_confirm(page)
    page.click("#abstool-go")
    wait_api(page, "/api/abstools", lambda st: not st["running"])
    page.wait_for_timeout(1500)


def faults_start(page): go_home(page); page.click("#open-faults")
def faults_engine_confirm(page): faults_start(page); page.click("[data-fc='engine-ask']")


def faults_engine_read(page):
    faults_start(page)
    page.click("[data-fc='engine-read']")
    wait_api(page, "/api/enginefaults", lambda st: not st["running"])
    page.wait_for_timeout(1500)


def faults_engine_cleared(page):
    faults_engine_confirm(page)
    page.click("[data-fc='engine-clear']")
    wait_api(page, "/api/enginefaults", lambda st: not st["running"])
    page.wait_for_timeout(1500)


def faults_abs_cleared(page):
    faults_start(page)
    page.click("[data-fc='abs-ask']")
    page.click("[data-fc='abs-clear']")
    wait_api(page, "/api/abstools", lambda st: not st["running"] and st["mode"] == "clear")
    page.wait_for_timeout(1500)


def faults_both(page):
    faults_start(page)
    last = api(page, "/api/abscheck")["finished"] or 0
    page.click("#fc-both")
    wait_api(page, "/api/enginefaults", lambda st: not st["running"])
    # Read both starts the ABS check once the engine read is done
    wait_api(page, "/api/abscheck", lambda st: not st["running"] and (st["finished"] or 0) > last)
    page.wait_for_timeout(1500)


def quick_start(page): go_home(page); page.click("#open-quick")


def quick_result(page):
    quick_start(page)
    page.click("#qc-run")
    wait_api(page, "/api/enginefaults", lambda st: not st["running"])
    page.wait_for_timeout(2500)
    wait_api(page, "/api/abscheck", lambda st: not st["running"])
    page.wait_for_timeout(1500)


def outputs_start(page): go_home(page); page.click("#open-outputs")


def history(page): go_home(page); page.click("#open-history"); page.wait_for_timeout(1200)


def history_keypad(page):
    history(page)
    page.click("#hist-reg-btn")
    for key in ("A", "B", "1", "2", "space", "C", "D", "E"):
        page.click(f"#kp-keys [data-k='{key}']")


def history_reg_saved(page):
    page.click("#kp-done")
    page.wait_for_timeout(1200)
    assert page.text_content("#hist-plate") == "AB12 CDE"


def history_mileage(page):
    page.click("[data-ha='mileage']")
    page.keyboard.type("123456")


def history_message(page, button):
    page.click(f"[data-ha='{button}']")
    page.wait_for_function("() => { const t = document.querySelector('#hist-msg').textContent; "
                           "return t && !t.endsWith('\u2026'); }", timeout=90000)
    page.wait_for_timeout(1000)


def history_pdf(page):
    page.click("#kp-done")
    page.wait_for_timeout(1000)
    history_message(page, "pdf")
    assert page.text_content("#hist-msg").startswith("Saved the PDF"), page.text_content("#hist-msg")


def history_usb(page):
    (HOME["state"] / "usbstick").mkdir(exist_ok=True)
    history_message(page, "usb")
    assert "You can take the stick out" in page.text_content("#hist-msg"), page.text_content("#hist-msg")
    assert list((HOME["state"] / "usbstick" / "td5-reports").glob("AB12CDE-*.pdf"))


def storage(page): history(page); page.click("#open-storage"); page.wait_for_timeout(800)


def storage_confirm(page): storage(page); page.click("[data-st='logs-ask']")


def outputs_ran(page):
    outputs_start(page)
    page.click("#ot-conn")
    wait_api(page, "/api/bench/engine", lambda st: st["ready"])
    page.wait_for_timeout(1200)
    for cmd in ("injector_2", "glow_plugs"):
        page.click(f"[data-ot='{cmd}']")
        wait_api(page, "/api/bench/engine", lambda st: not st["busy"] and any(r["cmd"] == cmd for r in st["results"]))
    page.wait_for_timeout(1200)


def bleed_start(page): go_home(page); page.click("#open-bleed")


def bleed_running(page):
    bleed_start(page)
    page.click("#bl-conn")
    wait_api(page, "/api/bench/abs", lambda st: st["ready"])
    page.wait_for_timeout(1200)
    page.click("[data-bl='power_bleed']")
    wait_api(page, "/api/bench/abs", lambda st: st["busy"] == "power_bleed")
    page.wait_for_timeout(2500)


def bleed_done(page):
    page.click("[data-bl='power_stop']")
    wait_api(page, "/api/bench/abs", lambda st: not st["busy"])
    page.click("[data-bl='modulator_bleed']")
    wait_api(page, "/api/bench/abs", lambda st: not st["busy"] and len(st["results"]) >= 2)
    page.wait_for_timeout(1200)


def updates(page): go_home(page); page.click("#update")


def updates_not_set_up(page):
    repo = HOME["dir"] / "td5-launcher" / "repo"
    repo.rename(repo.with_name("repo-off"))
    try:
        updates(page)
        page.wait_for_timeout(300)
    finally:
        repo.with_name("repo-off").rename(repo)


def updates_checked(page):
    updates(page)
    page.click("#up-check")
    wait_api(page, "/api/selfupdate", lambda st: not st["busy"])
    page.wait_for_timeout(1200)


def updates_installed(page):
    page.click("#up-install")
    wait_api(page, "/api/selfupdate", lambda st: not st["busy"])
    page.wait_for_timeout(1200)
    st = api(page, "/api/selfupdate")
    assert st["ok"] and st["installed"]["subject"].startswith("Test: a third version"), st["log"]


SCREENS = [("home", home, True), ("vehicle", vehicle_unset, True), ("vehicle-set", vehicle_set, True),
           ("gauges-driving", gauges_driving, True),
           ("gauges-engine-check", gauges_check, True), ("gauges-record-choose", gauges_record_choose, True),
           ("gauges-recording-diag", gauges_recording_diag, True), ("gauges-mark", gauges_mark, True),
           ("gauges-marked", gauges_marked, True), ("gauges-diag-saved", gauges_diag_saved, False),
           ("network", network, False),
           ("brake", brake, False), ("abs", abs_start, False), ("abs-result", abs_result, False),
           ("abs-live", abs_live, False), ("abs-clear-confirm", clear_confirm, False),
           ("abs-pump-confirm", pump_confirm, False), ("abs-pump-result", pump_result, False),
           ("ecu-info-saved", ecu_saved, False), ("quick", quick_start, False),
           ("quick-result", quick_result, False), ("faults", faults_start, False),
           ("faults-engine-read", faults_engine_read, False),
           ("faults-engine-clear-confirm", faults_engine_confirm, False),
           ("faults-engine-cleared", faults_engine_cleared, False), ("faults-abs-cleared", faults_abs_cleared, False),
           ("faults-both", faults_both, False),
           ("outputs", outputs_start, False), ("outputs-ran", outputs_ran, False),
           ("bleed", bleed_start, False), ("bleed-running", bleed_running, False), ("bleed-done", bleed_done, False),
           ("updates-not-set-up", updates_not_set_up, False), ("updates", updates, False),
           ("updates-checked", updates_checked, False), ("updates-installed", updates_installed, False),
           ("history", history, True), ("history-keypad", history_keypad, True),
           ("history-reg-saved", history_reg_saved, True), ("history-mileage", history_mileage, True),
           ("history-pdf", history_pdf, True), ("history-usb", history_usb, True),
           ("storage", storage, True), ("storage-confirm", storage_confirm, True),
           ("home-after-faults", home, True)]


@pytest.mark.parametrize("name,goto,main", SCREENS, ids=[s[0] for s in SCREENS])
def test_screen(page, name, goto, main):
    goto(page)
    info, errors = look(page, name)
    assert not errors
    assert not info["emDash"]
    assert not info["docScrolls"], "the page itself scrolls"
    assert info["overX"] <= 0, f"{info['overX']} px wider than the screen"
    if main:
        assert info["overY"] <= 0, f"a main screen scrolls by {info['overY']} px"


def visible_panel(page):
    page.wait_for_timeout(700)
    return page.evaluate("""() => { const p = [...document.querySelectorAll('main > section.panel')]
                                    .find((s) => !s.hidden); return p ? p.id : 'view'; }""")


def press_back(page):
    page.locator("main > section.panel:not([hidden]) button:visible", has_text="Back").first.click()
    return visible_panel(page)


# (what to tap from Home, the screen that opens, where its Back goes)
BACK_TRIPS = [
    (["#open-quick"], "quick", "chooser"), (["#open-faults"], "faults", "chooser"),
    (["#open-gauges"], "gauges", "chooser"), (["#gauges-nav"], "gauges", "chooser"),
    (["#open-outputs"], "outputs", "chooser"), (["#open-brake"], "brake", "chooser"),
    (["#open-ecu"], "ecu", "chooser"), (["#open-abs"], "abs", "chooser"),
    (["#open-pump"], "abstool", "chooser"),              # not ABS check: it wasn't opened from there
    (["#open-bleed"], "bleed", "chooser"), (["#open-net"], "network", "chooser"),
    (["#chip-net"], "network", "chooser"), (["#update"], "updates", "chooser"),
    (["#open-abs", "#abs-pump-btn"], "abstool", "abs"), (["#open-abs", "#abs-clear-btn"], "abstool", "abs"),
    (["#open-abs", "#abs-live-btn"], "abslive", "abs"),
    (["#open-quick", "[data-qc='faults']"], "faults", "quick"), (["#open-quick", "[data-qc='abs']"], "abs", "quick"),
    (["#open-quick", "[data-qc='ecu']"], "ecu", "quick"), (["#open-faults", "#gauges-nav"], "gauges", "faults"),
    (["#open-history"], "history", "chooser"), (["#open-history", "#open-storage"], "storage", "history"),
    (["#open-quick", "#qc-report"], "history", "quick"), (["#open-faults", "#fc-report"], "history", "faults"),
    (["#open-vehicle"], "vehicle", "chooser"),
]


@pytest.mark.parametrize("taps,screen,back_to", BACK_TRIPS, ids=["-".join(t[0]) for t in BACK_TRIPS])
def test_back_goes_where_you_came_from(page, taps, screen, back_to):
    go_home(page)
    for tap in taps:
        page.click(tap)
        page.wait_for_timeout(500)
    assert visible_panel(page) == screen
    assert press_back(page) == back_to
    assert not page.errors


def test_back_walks_back_out(page):
    go_home(page)
    for tap in ("#open-quick", "[data-qc='abs']", "#abs-pump-btn"):
        page.click(tap)
        page.wait_for_timeout(500)
    assert [press_back(page) for _ in range(3)] == ["abs", "quick", "chooser"]


def test_diagnostic_recording_keeps_every_line_and_the_marks(page):
    if api(page, "/api/gauges").get("recording"):
        api(page, "/api/gauges/record/stop", "POST")
    go_home(page)
    gauges_record_choose(page)
    assert "for testing" in page.inner_text("#rp-diag").lower()
    page.click("#rp-diag")
    page.wait_for_timeout(3000)
    assert page.inner_text("#g-rec").endswith("Diagnostic data")
    page.click("#g-mark")
    page.click("#mp-keys [data-i='0']")
    page.wait_for_timeout(1500)
    assert page.inner_text("#g-mark") == "Marked 1"
    page.click("#g-mark")
    assert page.inner_text("#mp-last").startswith("Last mark: 1, Idle, at 0:0")
    page.click("#mp-cancel")
    page.click("#g-rec")
    page.wait_for_timeout(800)
    assert page.inner_text("#msg-title") == "Diagnostic data saved"
    assert "for testing" in page.inner_text("#msg-text") and "Copy to USB" in page.inner_text("#msg-text")
    assert page.inner_text("#msg-log").endswith("* ~/Downloads/")
    logs = HOME["dir"] / "td5-logs"
    diag = max(logs.glob("drive-*-diagnostic.txt"))
    text = diag.read_text()
    assert text.startswith("# Td5 diagnostic data, for testing\n") and "Engine ECU: map sttlp005" in text
    assert " -> 82 13 F1 21 1B C2\n" in text and " 61 1C " in text and " MARK 1 Idle\n" in text
    assert text.index("# Record pressed") < text.index(" MARK 1 Idle")
    rows = (logs / diag.name.replace("-diagnostic.txt", ".csv")).read_text().splitlines()
    assert rows[0].endswith(",mark") and sum(r.endswith(",1 Idle") for r in rows) == 1
    assert not page.errors


def test_report_button_opens_the_saved_report(page):
    go_home(page)
    page.click("#open-quick")
    page.wait_for_timeout(800)
    rid = page.get_attribute("#qc-report", "data-id")
    assert rid and page.is_visible("#qc-report")
    page.click("#qc-report")
    page.wait_for_timeout(1200)
    assert page.get_attribute(f"[data-hist='{rid}']", "aria-current") == "true"
    assert page.get_attribute("#hist-frame", "src").startswith(f"/api/history/{rid}/report")


def test_rev_counter_sweep_follows_your_vehicle(page):
    """Not fitted: Home says so and Output tests leaves the sweep out. Fitted: it's back."""
    vfile = HOME["dir"] / "td5-launcher" / "vehicle.json"
    saved = json.loads(vfile.read_text()) if vfile.exists() else {}
    try:
        go_home(page)
        page.click("#open-vehicle")
        page.wait_for_timeout(500)
        for fitted in (False, True):
            page.click(f"[data-revcounter='{str(fitted).lower()}']")
            page.wait_for_timeout(800)
            assert page.text_content("#veh-msg") == "Saved."
            assert page.get_attribute(f"[data-revcounter='{str(fitted).lower()}']", "aria-pressed") == "true"
            assert page.get_attribute(f"[data-revcounter='{str(not fitted).lower()}']", "aria-pressed") == "false"
            assert api(page, "/api/health")["vehicle"]["revcounter"] is fitted
            assert ("no rev counter" in page.text_content("#veh-name")) is not fitted
        page.click("[data-revcounter='false']")
        page.wait_for_timeout(800)
        outputs_start(page)
        page.wait_for_timeout(1000)
        shown = page.eval_on_selector_all("#ot-tests [data-ot]", "els => els.map((e) => e.dataset.ot)")
        assert shown == ["fuel_pump", "glow_plugs", "mil_lamp", "temp_gauge"]
        go_home(page)
        page.click("#open-vehicle")
        page.wait_for_timeout(500)
        page.click("[data-revcounter='true']")
        page.wait_for_timeout(800)
        outputs_start(page)
        page.wait_for_timeout(1000)
        assert page.is_visible("#ot-tests [data-ot='rev_counter']")
    finally:
        vfile.write_text(json.dumps(saved))
        page.reload()
        page.wait_for_timeout(1000)


def test_air_con_faults_follow_your_vehicle(page):
    """Not set: the air con faults count, with a hint. Fitted: they count. Not fitted: grey, and not counted."""
    vfile = HOME["dir"] / "td5-launcher" / "vehicle.json"
    saved = json.loads(vfile.read_text()) if vfile.exists() else {}
    try:
        for aircon, grey, hint in ((None, False, True), (True, False, False), (False, True, False)):
            v = {k: x for k, x in saved.items() if k != "aircon"}
            if aircon is not None:
                v["aircon"] = aircon
            vfile.write_text(json.dumps(v))
            page.reload()
            page.wait_for_timeout(1500)
            faults_start(page)
            page.wait_for_timeout(1500)
            if "air conditioning" not in page.inner_text("#faults"):
                faults_engine_read(page)
            text = page.inner_text("#faults")
            lists = text.split("Also set")[0].split("No air con fitted?")[0]
            assert ("Normal with no air con fitted" in text) is grey, text
            assert ("No air con fitted?" in text) is hint, text
            assert ("air conditioning" in lists) is not grey, text
    finally:
        vfile.write_text(json.dumps(saved))
        page.reload()
