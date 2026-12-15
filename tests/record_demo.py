"""Records the online demo (docs/demo): drives the launcher, against the simulated vehicle in
test/fakes, through every screen in Chromium and keeps each answer the page got from /api, plus
the report pages. Not part of the test suite (the name doesn't start with test_): run it with
tools/record-demo.sh. Needs Playwright, discovery2-diag in test/devhome and ports 8000 and 4848."""
import json
import os
import shutil
import subprocess
import sys
import time

import pytest

playwright = pytest.importorskip("playwright.sync_api", reason="Playwright for Python isn't installed")

import test_screens as ts   # noqa: E402  the screen tests' flows, reused for the tour
from fake_github import FakeGitHub   # noqa: E402

ROOT, FAKES = ts.ROOT, ts.FAKES
sys.path.insert(0, str(ROOT / "tools"))
import demo_build   # noqa: E402

RAW = ROOT / "test" / "demo-raw.json"
VEHICLE = {"reg": "AB12 CDE", "model": "defender", "aircon": False}

# Wraps the page's fetch, so every /api answer it gets is kept, exactly as it got it.
RECORDER = """(() => {
  const real = window.fetch.bind(window);
  window.fetch = async (input, init = {}) => {
    const path = typeof input === 'string' ? input : input.url;
    const t0 = Date.now();
    const r = await real(input, init);
    if (path.startsWith('/api/') && window.td5Record) {
      let body = null;
      try { body = await r.clone().json(); } catch (e) {}
      let req = null;
      try { req = init.body ? JSON.parse(init.body) : null; } catch (e) {}
      window.td5Record({t0, t: Date.now(), method: (init.method || 'GET').toUpperCase(), path, req,
                        status: r.status, body});
    }
    return r;
  };
})();"""


@pytest.fixture(scope="module")
def demo_launcher(tmp_path_factory, d2_copy):
    """The screen tests' dev launcher, set up to look like a Pi that's been in use: a clean power
    supply, the clock set, the user td5, and updates with sensible names waiting on 'GitHub'."""
    if ts.port_busy(8000) or ts.port_busy(4848):
        pytest.skip("port 8000 or 4848 is in use: stop the dev launcher first")
    home = tmp_path_factory.mktemp("demo-home")
    state = home / "state"
    for d in ("td5-launcher", "td5-logs", ".local/bin", "bl/10-0045"):
        (home / d).mkdir(parents=True)
    state.mkdir()
    (home / "bl/10-0045/max_brightness").write_text("255")
    (home / "bl/10-0045/brightness").write_text("255")
    (state / "pedal").write_text("03 C2")
    (state / "throttled").write_text("throttled=0x0\n")
    (state / "ntp").write_text("yes\n")
    (home / ".local/bin/openhood").symlink_to(FAKES / "bin" / "openhood")
    shutil.copytree(d2_copy("serial-wabco"), home / "discovery2-diag")
    os.remove(home / "discovery2-diag" / "src" / "sitecustomize.py")
    shutil.copy(ROOT / "reference" / "defender-1999" / "ecu-info.json", home / "td5-launcher")
    (home / "td5-launcher" / "vehicle.json").write_text(json.dumps(VEHICLE))
    gh = FakeGitHub(tmp_path_factory.mktemp("github"), home / "td5-launcher")
    base = (ROOT / "launcher.py").read_bytes()
    gh.commit("Show manifold pressure and the wastegate on Gauges", base + b"\n# 1\n")
    gh.commit("Record diagnostic data, with marks", base + b"\n# 2\n")
    gh.commit("Your vehicle: model and air con", base + b"\n# 3\n")
    gh.set_up()
    gh.install(base + b"\n# 1\n")
    ts.HOME["dir"], ts.HOME["state"], ts.HOME["github"] = home, state, gh.bare
    env = {**os.environ, "HOME": str(home), "USER": "td5", "LOGNAME": "td5", "TD5_CABLE": "/dev/null",
           "TD5_BACKLIGHT_GLOB": str(home / "bl" / "*"), "TD5_TEST_STATE": str(state),
           "FAKE_SERIAL_LOG": str(state / "serial.log"), "FAKE_WABCO_MODE": "normal",
           "FAKE_WABCO_STATE": str(state / "wabco.json"),
           "FAKE_TD5_SERIAL": str(FAKES / "serial-td5" / "serial" / "__init__.py"),
           "PATH": f"{FAKES / 'bin'}{os.pathsep}{os.environ['PATH']}",
           "TD5_CHROMIUM_BIN": os.environ.get("TD5_CHROMIUM_BIN") or ts.chromium_for_pdfs()}
    for k in ("TD5_ATTACK_PLAN", "TD5_ATTACK_LOG"):
        env.pop(k, None)
    proc = subprocess.Popen([sys.executable, str(ROOT / "launcher.py")], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    end = time.monotonic() + 15
    while not ts.port_busy(8000):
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
def rec_page(demo_launcher):
    entries = []
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page(viewport={"width": 1000, "height": 600})
        pg.errors = []
        pg.on("pageerror", lambda e: pg.errors.append(f"page error: {e}"))
        pg.expose_function("td5Record", lambda e: entries.append(e))
        pg.add_init_script(RECORDER)
        pg.entries = entries
        pg.goto(ts.BASE + "/")
        pg.wait_for_timeout(2500)
        yield pg
        browser.close()


def settle(page, path, ms=1500):
    ts.wait_api(page, path, lambda st: not st.get("running") and not st.get("busy"))
    page.wait_for_timeout(ms)


def brake_tour(page):
    ts.brake(page)
    page.wait_for_timeout(800)
    for i, pedal in enumerate(("03 C2", "03 42", "03 42", "03 C2")):
        (ts.HOME["state"] / "pedal").write_text(pedal)
        page.click(f"#bt-steps li:nth-child({i + 1}) button")
        page.wait_for_function(f"() => !document.querySelector('#bt-steps li:nth-child({i + 1}) button').disabled "
                               f"&& document.querySelector('#bt-steps li:nth-child({i + 1}) button').textContent === 'Again'",
                               timeout=90000)
        page.wait_for_timeout(600)
    page.wait_for_selector("#bt-verdict:not([hidden])")
    page.wait_for_timeout(1500)


def abs_tour(page):
    ts.abs_result(page)
    ts.abs_live(page)
    page.wait_for_timeout(4000)
    ts.pump_result(page)


def outputs_tour(page):
    ts.outputs_start(page)
    page.click("#ot-conn")
    ts.wait_api(page, "/api/bench/engine", lambda st: st["ready"])
    page.wait_for_timeout(1200)
    for cmd in page.eval_on_selector_all("[data-ot]", "(bs) => bs.map((b) => b.dataset.ot)"):
        page.click(f"[data-ot='{cmd}']")
        ts.wait_api(page, "/api/bench/engine", lambda st: not st["busy"] and any(r["cmd"] == cmd for r in st["results"]))
        page.wait_for_timeout(700)
    page.wait_for_timeout(1500)


def bleed_tour(page):
    """A power bleed left to run: the launcher stops the pump by itself at 10 s. (The screen tests
    press Stop sooner, and the demo only keeps a press that finishes by itself.)"""
    page.click("[data-bl='power_bleed']")
    ts.wait_api(page, "/api/bench/abs", lambda st: st["busy"] == "power_bleed")
    ts.wait_api(page, "/api/bench/abs", lambda st: not st["busy"] and
                any(r["cmd"] == "power_bleed" and r["ran"] >= 9.5 for r in st["results"]), timeout=30)
    page.wait_for_timeout(1500)


def gauges_tour(page):
    ts.go_home(page)
    page.click("#gauges-nav")
    page.wait_for_function("() => /Live from the engine ECU/.test(document.body.innerText)", timeout=60000)
    page.wait_for_timeout(45000)                    # the loop of live values the demo plays
    page.click("[data-gpage='check']")
    page.wait_for_timeout(3000)
    ts.record_ready(page)
    page.click("#g-rec")
    page.click("#rp-diag")
    page.wait_for_timeout(5000)
    for i in (0, 1, 2):
        page.click("#g-mark")
        page.click(f"#mp-keys [data-i='{i}']")
        page.wait_for_timeout(3000)
    page.click("#g-rec")
    page.wait_for_selector("#msg-title")
    page.wait_for_timeout(1500)


def history_tour(page):
    ts.history(page)
    ts.history_mileage(page)
    ts.history_pdf(page)
    ts.history_usb(page)
    ts.storage(page)
    page.wait_for_timeout(1000)


def test_record_the_demo(rec_page):
    page = rec_page
    ts.go_home(page)
    page.wait_for_timeout(2000)
    ts.ecu_saved(page)
    page.click("#ecu-run")
    settle(page, "/api/ecuinfo")
    ts.quick_result(page)
    ts.faults_engine_read(page)
    ts.faults_engine_cleared(page)
    ts.faults_abs_cleared(page)
    ts.faults_both(page)
    brake_tour(page)
    abs_tour(page)
    outputs_tour(page)
    ts.bleed_running(page)
    ts.bleed_done(page)
    bleed_tour(page)
    gauges_tour(page)
    ts.network(page)
    page.wait_for_timeout(1500)
    history_tour(page)
    ts.updates_checked(page)
    ts.go_home(page)
    page.wait_for_timeout(2000)
    assert not page.errors, page.errors

    reports = {}
    for r in ts.api(page, "/api/history")["reports"]:
        reports[r["id"]] = page.evaluate("(id) => fetch(`/api/history/${id}/report`).then((r) => r.text())", r["id"])
    raw = {"captured": page.entries[0]["t0"] / 1000, "entries": page.entries, "reports": reports,
           "vehicle": ts.api(page, "/api/health")["vehicle"], "home": str(ts.HOME["dir"]),
           "github": str(ts.HOME["github"])}
    RAW.write_text(json.dumps(raw))
    rec = demo_build.build_recording(raw)
    assert rec["gauges"]["loop"] and rec["gauges"]["start"] and rec["actions"]
    demo_build.write_recording(rec)
