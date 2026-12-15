# td5-launcher, a touch-screen diagnostic tool for the Land Rover Td5 on a Raspberry Pi.
# Copyright (C) 2026 freddiedavis and contributors. SPDX-License-Identifier: GPL-3.0-or-later
"""The online demo in docs/demo: the real page, with src/demo.js answering its /api calls from a
recording of the launcher driving the simulated vehicle in test/fakes.

- write_app(root): docs/demo/app.html (the page as launcher.py serves it, plus the demo scripts)
  and docs/demo/demo.js. tools/splice.py calls it, so the demo keeps up with the page.
- build_recording(raw): turns what tests/record_demo.py captured into docs/demo/recording.js.
  Run tools/record-demo.sh when the API's answers change shape.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEMO = ROOT / "docs" / "demo"
SCRIPTS = '<script src="recording.js"></script>\n<script src="demo.js"></script>\n'

# Answered by demo.js itself, not replayed from an action's frames.
OWN_PATHS = {"/api/gauges", "/api/history"}
REPORT = re.compile(r"^/api/history/[0-9-]+/(report|edit|delete|pdf|usb)")
RID = re.compile(r"^/api/history/[0-9-]+/")
EPISODE_CAP_MS = 12000    # a job plays back in at most this long (the ABS unit's quiet wait is ~30 s;
                          # a power bleed left to run, ~11 s, plays at its real speed)
GAUGE_START_CAP_MS = 3000
GAUGE_LOOP_MS = 40000
GITHUB = "https://github.com/freddiedavis/td5-launcher.git"


def page_html(root=ROOT):
    """The page exactly as launcher.py serves it, from a throwaway HOME so the import touches nothing."""
    with tempfile.TemporaryDirectory() as home:
        code = "import sys; sys.path.insert(0, sys.argv[1]); import launcher; sys.stdout.write(launcher.PAGE)"
        out = subprocess.run([sys.executable, "-c", code, str(root)], capture_output=True, text=True,
                             env={**os.environ, "HOME": home, "TD5_CABLE": "/dev/null"}, check=True)
    return out.stdout


def app_html(page):
    """The page with the demo scripts loaded before its own, so they answer its fetches."""
    i = page.index("<title>")
    assert page.find("<script") > i, "the page has a script before its title: load the demo's first"
    return page[:i] + SCRIPTS + page[i:]


def write_app(root=ROOT):
    demo = root / "docs" / "demo"
    demo.mkdir(parents=True, exist_ok=True)
    (demo / "app.html").write_text(app_html(page_html(root)))
    (demo / "demo.js").write_text((root / "src" / "demo.js").read_text())


def canon(x):
    return json.dumps(x, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def norm_path(path):
    """A report id in a path stands for any report."""
    return RID.sub("/api/history/:rid/", path.split("?", 1)[0])


def action_key(path, req):
    return norm_path(path) + " " + canon(req if req is not None else {})


def _dedupe(frames):
    out = []
    for f in frames:
        if not out or canon(out[-1][1:]) != canon(f[1:]):
            out.append(f)
    return out


def _scale(frames_by_path, cap_ms):
    """Squeeze an action's frames so the last change lands within cap_ms."""
    settle = max((fr[-1][0] for fr in frames_by_path.values() if fr), default=0)
    k = min(1.0, cap_ms / settle) if settle else 1.0
    return {p: [[round(f[0] * k), *f[1:]] for f in fr] for p, fr in frames_by_path.items()}


def scrub(raw):
    """The recording's throwaway paths read as a Pi's: its home is /home/td5, its GitHub is GitHub."""
    text = json.dumps(raw, ensure_ascii=False)
    for old, new in ((raw.get("github"), GITHUB), (raw.get("home"), "/home/td5")):
        if old:
            text = text.replace(json.dumps(old)[1:-1], new)
    return json.loads(text)


def finished(action):
    """Whether everything the press changed had stopped being busy by the end of its frames."""
    return not any(isinstance(fr[-1][2], dict) and fr[-1][2].get("busy") for fr in action["frames"].values())


def build_recording(raw):
    """raw: {"captured": epoch s, "entries": [{t0, t, method, path, req, status, body}],
    "reports": {id: html}, "vehicle": {...}, "home": the dev home, "github": the fake GitHub's
    path}. Times are epoch ms."""
    raw = scrub(raw)
    entries = sorted((e for e in raw["entries"] if e.get("body") is not None and not
                      e["path"].split("?", 1)[0].endswith("/report")), key=lambda e: e["t0"])
    gets = [e for e in entries if e["method"] == "GET"]
    posts = [e for e in entries if e["method"] == "POST"]

    # What each GET first answered (before anything was pressed, for most): the demo starts there.
    idle = {}
    for e in gets:
        if e["path"] not in idle and e["path"] not in OWN_PATHS and not REPORT.match(e["path"]):
            idle[e["path"]] = [e["status"], e["body"]]

    # Each POST, and how every GET it changed went on to answer until the next POST.
    last = {}          # path -> the last answer seen, to tell which GETs an action changed
    gi = 0
    actions = []
    for i, post in enumerate(posts):
        while gi < len(gets) and gets[gi]["t0"] < post["t"]:
            last[gets[gi]["path"]] = canon([gets[gi]["status"], gets[gi]["body"]])
            gi += 1
        end = posts[i + 1]["t0"] if i + 1 < len(posts) else float("inf")
        frames = {}
        while gi < len(gets) and gets[gi]["t0"] < end:
            g = gets[gi]
            gi += 1
            p = g["path"]
            if p in OWN_PATHS or REPORT.match(p):
                continue
            frames.setdefault(p, []).append([max(0, g["t0"] - post["t"]), g["status"], g["body"]])
        changed = {}
        for p, fr in frames.items():
            fr = _dedupe(fr)
            if len(fr) > 1 or last.get(p) != canon(fr[0][1:]):
                changed[p] = fr
            last[p] = canon(fr[-1][1:])
        actions.append({"key": action_key(post["path"], post["req"]), "path": norm_path(post["path"]),
                        "status": post["status"], "body": post["body"],
                        "frames": _scale(changed, EPISODE_CAP_MS)})

    # A press the tour cut short (the next press came while it was still busy, like Stop during a
    # power bleed) would stay busy for ever in the demo. Keep only the presses of that button that
    # finished by themselves, where there are any.
    done = {a["key"] for a in actions if finished(a)}
    actions = [a for a in actions if finished(a) or a["key"] not in done]

    # Gauges: openhood starting, then a loop of live values while nothing is being recorded.
    g = [e for e in gets if e["path"] == "/api/gauges"]
    start_post = next((p for p in posts if p["path"] == "/api/start/openhood"), None)
    live = lambda b: b.get("tool") == "ready" and b.get("status") == "connected" and b.get("age") is not None
    start, loop = [], []
    if start_post:
        for e in g:
            if e["t0"] < start_post["t"]:
                continue
            if live(e["body"]):
                break
            start.append([e["t0"] - start_post["t"], 200, e["body"]])
    runs, run = [], []
    for e in g:
        if live(e["body"]) and not e["body"].get("recording"):
            if run and e["t0"] - run[-1]["t0"] > 2000:
                runs.append(run)
                run = []
            run.append(e)
        elif run:
            runs.append(run)
            run = []
    if run:
        runs.append(run)
    best = max(runs, key=len, default=[])
    for e in best:
        dt = e["t0"] - best[0]["t0"]
        if dt > GAUGE_LOOP_MS:
            break
        b = dict(e["body"])
        b.pop("recording", None)
        b.pop("last_recording", None)
        loop.append([dt, b])
    start = [[f[0], f[2]] for f in _scale({"g": _dedupe(start)}, GAUGE_START_CAP_MS)["g"]] if start else []

    histories = [e["body"] for e in gets if e["path"] == "/api/history"]
    return {"captured": raw["captured"], "idle": idle, "actions": actions,
            "gauges": {"start": start, "loop": loop},
            "history": histories[-1] if histories else {"reports": []},
            "reports": raw.get("reports", {}), "vehicle": raw.get("vehicle")}


def write_recording(rec, root=ROOT):
    demo = root / "docs" / "demo"
    demo.mkdir(parents=True, exist_ok=True)
    body = json.dumps(rec, separators=(",", ":"), ensure_ascii=False)
    (demo / "recording.js").write_text(
        "// The launcher's answers, recorded from the simulated vehicle in test/fakes by\n"
        "// tools/record-demo.sh. Data for demo.js; nothing here came from a real vehicle.\n"
        f"window.TD5_DEMO = {body};\n")
