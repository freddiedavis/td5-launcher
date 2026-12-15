/* td5-launcher online demo. Copyright (C) 2026 freddiedavis and contributors.
   SPDX-License-Identifier: GPL-3.0-or-later

   Answers the page's /api calls in the browser, from a recording of the real launcher driving the
   simulated vehicle in test/fakes (recording.js, made by tools/record-demo.sh). Pressing a button
   plays back what the launcher answered when that button was pressed during the recording, sped
   up. Nothing here talks to a vehicle, a Pi or a server. Loaded before the page's own script. */
(() => {
  "use strict";
  const R = window.TD5_DEMO;
  if (!R) return;
  const realFetch = window.fetch.bind(window);
  const MODELS = { defender: "Defender Td5", discovery2: "Discovery 2 Td5" };
  const MARKS = ["Idle", "Full throttle", "Lift off", "Steady cruise", "Something odd"];
  const now = () => performance.now();
  const copy = (x) => (x === undefined ? x : JSON.parse(JSON.stringify(x)));
  const DEMO = "This is the online demo.";

  // Recorded epoch times (s or ms) move to now, so "2 min ago" and the clocks read right.
  const shiftS = Date.now() / 1000 - R.captured;
  function shift(v) {
    if (typeof v === "number") {
      if (v > 1.6e9 && v < 2.2e9) return v + shiftS;
      if (v > 1.6e12 && v < 2.2e12) return v + shiftS * 1000;
      return v;
    }
    if (Array.isArray(v)) return v.map(shift);
    if (v && typeof v === "object") {
      const o = {};
      for (const k of Object.keys(v)) o[k] = shift(v[k]);
      return o;
    }
    return v;
  }
  function canon(x) {
    if (Array.isArray(x)) return "[" + x.map(canon).join(",") + "]";
    if (x && typeof x === "object")
      return "{" + Object.keys(x).sort().map((k) => JSON.stringify(k) + ":" + canon(x[k])).join(",") + "}";
    return JSON.stringify(x);
  }
  const normPath = (p) => p.split("?")[0].replace(/^\/api\/history\/[0-9-]+\//, "/api/history/:rid/");

  // ---- replay: every GET answers from its idle answer, or from the frames of the last action
  const state = {};
  for (const [p, sb] of Object.entries(R.idle)) state[p] = { fixed: sb };
  const played = {};
  function current(p) {
    const s = state[p];
    if (!s) return null;
    if (s.fixed) return s.fixed;
    const el = now() - s.start;
    let cur = s.frames[0];
    for (const f of s.frames) { if (f[0] <= el) cur = f; else break; }
    if (el > s.frames[s.frames.length - 1][0]) state[p] = { fixed: [cur[1], cur[2]] };
    return [cur[1], cur[2]];
  }
  function play(path, req) {
    const key = normPath(path) + " " + canon(req || {});
    let list = R.actions.filter((a) => a.key === key);
    if (!list.length) list = R.actions.filter((a) => a.path === normPath(path));
    if (!list.length) return [409, { error: `${DEMO} That button wasn't pressed when it was recorded.` }];
    const n = (played[key] = (played[key] ?? -1) + 1);
    const a = list[n % list.length];
    const t = now();
    for (const [p, frames] of Object.entries(a.frames)) state[p] = { frames, start: t };
    return [a.status, copy(a.body)];
  }

  // ---- what the demo keeps itself: your vehicle, brightness, the history list, gauges and Record
  const vehicle = Object.assign({ reg: "", model: null, aircon: null, revcounter: null }, copy(R.vehicle) || {});
  let brightness = 100;
  const history = copy(R.history);
  let gaugesFrom = null, rec = null, lastRec = null, recordedLast = null;
  for (const a of R.actions) if (a.path === "/api/gauges/record/stop" && a.body) recordedLast = a.body.last_recording;

  function stamp() {
    const d = new Date(), z = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}${z(d.getMonth() + 1)}${z(d.getDate())}-${z(d.getHours())}${z(d.getMinutes())}${z(d.getSeconds())}`;
  }
  function recState() {
    if (!rec) return null;
    const seconds = Math.floor((now() - rec.start) / 1000);
    return { file: rec.file, rows: seconds * 5, seconds, diagnostic: rec.diag, marks: rec.marks,
             last_mark: rec.last };
  }
  function gauges() {
    const G = R.gauges, el = gaugesFrom === null ? Infinity : now() - gaugesFrom;
    let g;
    const startEnd = G.start.length ? G.start[G.start.length - 1][0] + 400 : 0;
    if (el < startEnd) {
      g = G.start[0][1];
      for (const f of G.start) if (f[0] <= el) g = f[1];
    } else {
      const span = G.loop[G.loop.length - 1][0] + 250, t = (now() % span);
      g = G.loop[0][1];
      for (const f of G.loop) { if (f[0] <= t) g = f[1]; else break; }
    }
    return Object.assign(copy(g), { recording: recState(), last_recording: lastRec, mark_names: MARKS });
  }

  const json = (status, body) => [status, body];
  const refuse = (why) => json(409, { error: `${DEMO} ${why}` });

  function get(path) {
    const p = path.split("?")[0];
    if (p === "/api/gauges") return json(200, gauges());
    if (p === "/api/history") return json(200, history);
    const cur = current(p);
    if (!cur) return json(404, { error: `${DEMO} It has no answer for ${p}.` });
    const [status, body] = cur;
    const out = copy(body);
    // A Pi has a 32 GB card, not the test machine's disk.
    if (p === "/api/storage" && out && out.disk) out.disk = { free: 21.6e9, total: 31.3e9 };
    if (p === "/api/health" && out) {
      Object.assign(out, { vehicle: copy(vehicle), brightness, clock_synced: true,
                           recording: rec ? Math.floor((now() - rec.start) / 1000) : null });
    }
    return json(status, out);
  }

  function post(path, req) {
    const p = path.split("?")[0];
    if (p === "/api/poweroff") return refuse("On the Pi, this shuts it down safely.");
    if (p === "/api/start/d2")
      return refuse("On the Pi, this starts discovery2-diag's Dashboard full screen, read-only. It isn't part of the demo.");
    if (p === "/api/update")
      return refuse("On the Pi, this updates discovery2-diag and openhood from the internet.");
    if (p === "/api/selfupdate/install" || p === "/api/selfupdate/rollback")
      return refuse("On the Pi, this installs the new launcher after a trial run, and keeps a backup.");
    if (p === "/api/brightness") {
      brightness = [100, 60, 30, 10].find((l) => l < brightness - 2) ?? 100;
      return json(200, { brightness });
    }
    if (p === "/api/vehicle") {
      if ("model" in req && !(req.model in MODELS)) return json(409, { error: "Choose a Defender Td5 or a Discovery 2 Td5." });
      if ("aircon" in req && typeof req.aircon !== "boolean") return json(409, { error: "Air con is either fitted or not." });
      if ("revcounter" in req && typeof req.revcounter !== "boolean")
        return json(409, { error: "The rev counter is either fitted or not." });
      if ("reg" in req) {
        const reg = String(req.reg || "").toUpperCase().split(/\s+/).filter(Boolean).join(" ");
        if (reg.length > 10 || !/^[A-Z0-9 ]*$/.test(reg)) return json(409, { error: "A reg is up to 10 letters, numbers and spaces." });
        vehicle.reg = reg;
      }
      if ("model" in req) vehicle.model = req.model;
      if ("aircon" in req) vehicle.aircon = req.aircon;
      if ("revcounter" in req) vehicle.revcounter = req.revcounter;
      return json(200, copy(vehicle));
    }
    if (p === "/api/start/openhood") {
      // Gauges starts openhood behind the scenes; the openhood button on Home opens it full screen.
      const g = document.getElementById("gauges");
      if (!g || g.hidden)
        return refuse("On the Pi, this opens openhood full screen. The demo only has the launcher's own screens: " +
                      "its live values are on Gauges.");
      if (gaugesFrom === null || now() - gaugesFrom > 15000) gaugesFrom = now();
      return play(p, req);
    }
    if (p === "/api/gauges/record/start") {
      if (!rec) rec = { start: now(), file: `drive-${stamp()}.csv`, marks: 0, last: null,
                        diag: req.diagnostic === true ? `drive-${stamp()}-diagnostic.txt` : null };
      lastRec = null;
      return json(200, gauges());
    }
    if (p === "/api/gauges/record/mark") {
      if (!rec) return json(409, { error: "Nothing is being recorded." });
      if (!MARKS.includes(req.label)) return json(409, { error: "Choose one of the marks." });
      rec.marks += 1;
      rec.last = { n: rec.marks, label: req.label, seconds: Math.floor((now() - rec.start) / 1000) };
      return json(200, gauges());
    }
    if (p === "/api/gauges/record/stop") {
      if (rec) {
        const r = recState();
        lastRec = Object.assign(copy(recordedLast) || {}, { file: r.file, rows: r.rows, marks: r.marks,
          reason: "Stopped.", diagnostic: r.diagnostic, diag_lines: r.diagnostic ? r.seconds * 40 : 0 });
        rec = null;
      }
      return json(200, gauges());
    }
    const m = p.match(/^\/api\/history\/([0-9-]+)\/(edit|delete)$/);
    if (m) {
      const i = history.reports.findIndex((r) => r.id === m[1]);
      if (i < 0) return json(404, { error: "No such report." });
      if (m[2] === "delete") { history.reports.splice(i, 1); return json(200, { ok: true }); }
      const r = history.reports[i];
      if ("mileage" in req) {
        const t = String(req.mileage ?? "").replace(/,/g, "").trim();
        if (t && !/^\d{1,7}$/.test(t)) return json(409, { error: "Mileage is a whole number, up to 7 digits." });
        r.mileage = t ? Number(t) : null;
      }
      if ("reg" in req) r.reg = String(req.reg || "").toUpperCase().trim();
      return json(200, copy(r));
    }
    return play(p, req);
  }

  window.fetch = async (input, init = {}) => {
    const url = typeof input === "string" ? input : input.url;
    const path = url.startsWith(location.origin) ? url.slice(location.origin.length) : url;
    if (!path.startsWith("/api/")) return realFetch(input, init);
    const method = (init.method || "GET").toUpperCase();
    let req = {};
    try { req = init.body ? JSON.parse(init.body) : {}; } catch (e) { req = {}; }
    if (!req || typeof req !== "object" || Array.isArray(req)) req = {};
    await new Promise((r) => setTimeout(r, 40 + Math.random() * 60));
    const [status, body] = method === "POST" ? post(path, req) : get(path);
    // On the Pi the launcher runs from ~/td5-launcher; the recording ran it from a test checkout.
    if (path.startsWith("/api/selfupdate") && body && "runs_installed" in body) body.runs_installed = true;
    // The history list keeps its recorded dates, to match the recorded reports it opens.
    const out = path.split("?")[0] === "/api/history" ? body : shift(body);
    return new Response(JSON.stringify(out), { status, headers: { "Content-Type": "application/json" } });
  };

  // ---- frames: the report page, and the outside tools, which the demo can't show
  const note = (title, text) => `<!DOCTYPE html><html><head><meta charset="utf-8"><style>
    body{font:17px/1.45 system-ui,sans-serif;color:#26302b;margin:0;display:grid;place-items:center;height:100vh;background:#eef0ec}
    div{max-width:520px;padding:24px 28px;background:#fff;border:2px solid #c9cec7;border-radius:14px}
    h1{font-size:22px;margin:0 0 8px}</style></head><body><div><h1>${title}</h1><p>${text}</p></div></body></html>`;
  function framePage(src) {
    const m = src.match(/^\/api\/history\/([0-9-]+)\/report/);
    if (m) return R.reports[m[1]] || note("Not in the demo", "This report wasn't recorded.");
    return note("Not in the demo", "On the Pi, this shows the tool full screen. The online demo only has the launcher's own screens.");
  }
  const srcDesc = Object.getOwnPropertyDescriptor(HTMLIFrameElement.prototype, "src");
  Object.defineProperty(HTMLIFrameElement.prototype, "src", {
    configurable: true,
    get() { return this.getAttribute("data-demo-src") || srcDesc.get.call(this); },
    set(v) {
      const s = String(v);
      if (s.startsWith("/api/") || /^https?:\/\/(127\.0\.0\.1|localhost)[:/]/.test(s)) {
        this.setAttribute("data-demo-src", s);
        this.srcdoc = framePage(s);
      } else srcDesc.set.call(this, v);
    },
  });
  const removeAttr = Element.prototype.removeAttribute;
  Element.prototype.removeAttribute = function (name) {
    if (this instanceof HTMLIFrameElement && name === "src") {
      removeAttr.call(this, "srcdoc");
      removeAttr.call(this, "data-demo-src");
    }
    return removeAttr.call(this, name);
  };
})();
