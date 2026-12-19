"""The online demo in docs/demo: its copy of the page keeps up with the launcher's, its recording
holds nothing from the machine it was made on, and in Chromium it works with no server behind it:
every /api call is answered in the page by src/demo.js."""
import functools
import http.server
import json
import re
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
DEMO = DOCS / "demo"
sys.path.insert(0, str(ROOT / "tools"))
import demo_build   # noqa: E402


def recording():
    text = (DEMO / "recording.js").read_text()
    return json.loads(text.split("window.TD5_DEMO = ", 1)[1].rstrip().rstrip(";"))


def test_demo_page_keeps_up_with_the_launcher():
    assert (DEMO / "app.html").read_text() == demo_build.app_html(demo_build.page_html()), \
        "run python3 tools/splice.py"
    assert (DEMO / "demo.js").read_text() == (ROOT / "src" / "demo.js").read_text(), "run python3 tools/splice.py"


def test_recording_covers_the_tour_and_nothing_private():
    rec = recording()
    text = (DEMO / "recording.js").read_text()
    paths = {a["path"] for a in rec["actions"]}
    for p in ("/api/enginefaults/read", "/api/enginefaults/clear", "/api/abscheck", "/api/abstools/clear",
              "/api/abstools/pump", "/api/bench/engine/connect", "/api/bench/engine/run/injector_1",
              "/api/bench/abs/run/power_bleed", "/api/bench/abs/run/modulator_bleed", "/api/ecuinfo",
              "/api/start/openhood", "/api/gauges/record/start", "/api/selfupdate/check"):
        assert p in paths, p
    assert len(rec["gauges"]["loop"]) > 50 and rec["gauges"]["start"]
    assert rec["history"]["reports"] and set(rec["reports"]) == {r["id"] for r in rec["history"]["reports"]}
    for leak in ("/tmp/", "pytest-of", "/root", "freddie."):
        assert leak not in text, leak
    assert not re.search(r"[\w.+-]+@[\w-]+\.[a-z]{2,}", text), "an email address"
    assert "—" not in text


def test_every_action_settles_quickly():
    for a in recording()["actions"]:
        for frames in a["frames"].values():
            assert frames[-1][0] <= demo_build.EPISODE_CAP_MS, a["key"]


def test_no_press_is_left_busy():
    """A press that ends busy would spin for ever in the demo (a power bleed that never stops)."""
    left = [a["key"] for a in recording()["actions"] if not demo_build.finished(a)]
    assert not left, left
    power = [a for a in recording()["actions"] if a["path"] == "/api/bench/abs/run/power_bleed"]
    assert power, "the tour ran no power bleed"
    for a in power:
        last = a["frames"]["/api/bench/abs"][-1][2]
        r = [x for x in last["results"] if x["cmd"] == "power_bleed"][-1]
        assert r["ran"] >= 9.5 and r["stop"]["done"] and "stopped_by" not in r, r


def test_the_landing_page_has_no_em_dashes():
    for f in (DEMO / "index.html", DOCS / "index.html", ROOT / "src" / "demo.js"):
        assert "—" not in f.read_text(), f
    assert (DOCS / ".nojekyll").exists()


def test_the_embedded_font_carries_its_licence():
    # The OFL asks for the copyright and licence with every copy, and the demo serves the font.
    page = (DEMO / "app.html").read_text()
    notice = page.find("SIL Open Font License 1.1")
    assert 0 < notice < page.find("@font-face"), "the font notice is missing or comes after the font"
    assert "The Mozilla Foundation and Telefonica S.A." in page and "OFL-1.1-FiraSans.txt" in page


# --- in Chromium -----------------------------------------------------------------------------------

playwright = pytest.importorskip("playwright.sync_api", reason="Playwright for Python isn't installed")


@pytest.fixture(scope="module")
def site():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(DOCS))
    handler.log_message = lambda *a: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture
def demo(site):
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page(viewport={"width": 1000, "height": 600})
        pg.errors, pg.leaked = [], []
        pg.on("pageerror", lambda e: pg.errors.append(f"page error: {e}"))
        pg.on("console", lambda m: m.type == "error" and pg.errors.append(f"console: {m.text}"))
        # Anything reaching the network for /api means demo.js missed it.
        pg.route("**/api/**", lambda route: (pg.leaked.append(route.request.url), route.abort()))
        pg.goto(site + "/demo/app.html")
        pg.wait_for_timeout(1500)
        yield pg
        browser.close()


def wait_text(page, selector, pattern, timeout=40000):
    page.wait_for_function("([s, p]) => new RegExp(p).test(document.querySelector(s).innerText)",
                           arg=[selector, pattern], timeout=timeout)


def test_demo_home_reads_and_clears(demo):
    page = demo
    assert page.text_content("#veh-name") == "Defender Td5, no air con"
    page.click("#open-quick")
    page.click("#qc-run")
    wait_text(page, "#quick", "Battery")
    page.click("#home")
    page.click("#open-faults")
    page.click("[data-fc='engine-read']")
    wait_text(page, "#faults", "Stored faults")
    page.click("[data-fc='engine-ask']")
    page.click("[data-fc='engine-clear']")
    wait_text(page, "#faults", "air conditioning")
    assert not page.errors and not page.leaked, (page.errors, page.leaked)


def test_demo_gauges_live_record_and_mark(demo):
    page = demo
    page.click("#gauges-nav")
    wait_text(page, "#gauges", "Live from the engine ECU")
    page.click("#g-rec")
    page.click("#rp-diag")
    page.wait_for_timeout(1500)
    page.click("#g-mark")
    page.click("#mp-keys [data-i='1']")
    wait_text(page, "#gauges", "Marked 1")
    page.click("#g-mark")
    assert "Full throttle" in page.inner_text("#mp-last")
    page.keyboard.press("Escape")
    page.click("#g-rec")
    page.wait_for_selector("#msg-title")
    assert "diagnostic" in page.inner_text("#message").lower()
    assert not page.errors and not page.leaked, (page.errors, page.leaked)


def test_demo_history_shows_its_reports(demo):
    page = demo
    page.click("#open-history")
    page.wait_for_timeout(1500)
    srcdoc = page.get_attribute("#hist-frame", "srcdoc") or ""
    assert "Current faults" in srcdoc
    page.click("#home")
    page.click("#open-vehicle")
    page.click("[data-model='discovery2']")
    page.wait_for_timeout(500)
    assert page.text_content("#veh-name") == "Discovery 2 Td5, no air con"
    assert not page.errors and not page.leaked, (page.errors, page.leaked)


def test_demo_says_what_only_the_pi_can_do(demo):
    page = demo
    page.click("#power")
    page.click("#power")                 # tap again to power off
    page.wait_for_selector("#message:not([hidden])")
    assert page.text_content("#msg-title") == "Couldn't power off"
    assert "online demo" in page.inner_text("#message")
    page.click("#home")
    page.click("button.quiet[data-tool='d2']")
    wait_text(page, "#message", "online demo")
    page.click("#home")
    page.click("button.quiet[data-tool='openhood']")      # full screen: not in the demo
    wait_text(page, "#message", "online demo")
    assert page.text_content("#msg-title") == "Couldn't start openhood"
    assert not page.errors and not page.leaked, (page.errors, page.leaked)


def test_landing_page_shows_the_demo(site):
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page(viewport={"width": 1280, "height": 900})
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.goto(site + "/")
        pg.wait_for_url("**/demo/")
        pg.wait_for_timeout(2000)
        frame = pg.frame_locator("#app")
        assert frame.locator("#open-quick").is_visible()
        box = pg.locator("#app").bounding_box()
        assert round(box["width"]) == 1000 and round(box["height"]) == 600
        pg.screenshot(path=str(ROOT / "test" / "screens" / "demo-landing.png"))
        browser.close()
        assert not errors, errors
