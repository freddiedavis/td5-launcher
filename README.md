# Td5 launcher

A free touch-screen diagnostic tool for the **Land Rover Defender Td5 and Discovery 2 Td5**, along
the lines of a Nanocom. It runs on a Raspberry Pi with the official 7" touchscreen and talks to the
vehicle through a cheap KKL USB cable on the diagnostic socket. It reads and clears fault codes,
runs output tests and the ABS bleed, shows live engine data and keeps a history of every read.

**[Try the demo in your browser](https://freddiedavis.github.io/td5-launcher/demo/)**: the real
screens, answering from a recording of a simulated Defender. Nothing to install, and nothing is
sent anywhere.

![Home screen](docs/screens/home.png)

*Screenshots are from a dev run against the simulated vehicle in `test/fakes`.*

> **Use it at your own risk.** This is a hobby project with no warranty. It sends a few writes to
> the engine ECU and the ABS unit (listed under [Safety](#safety)), each behind a confirm, and some
> of them haven't been tried on every model yet. Read [Safety](#safety) before you use the write
> functions, and never run a test or a bleed while driving.

## Supported vehicles

- **Defender Td5:** tested on a 1999 Defender with an early engine ECU. All the reads, the
  engine fault clear and the ABS clear codes work. Not tried on a Defender yet: the engine output
  tests and injector click, and the ABS pump run and bleeds.
- **Discovery 2 Td5:** not tried with this launcher yet. It has the same engine ECU family and a
  Wabco ABS unit too. The bytes for the output tests, injector click, ABS clear codes, pump run
  and bleeds are discovery2-diag's captures from the factory tool on a Discovery 2 Td5.

The launcher only talks to the engine ECU and the ABS unit. It doesn't cover the Discovery 2's
self-levelling suspension, the body control unit, the airbag unit or the V8. Set your model under
**Your vehicle** on Home: it changes the hints, the reports and which faults count, never what's
sent to the vehicle.

If you try it on a vehicle and something works, or doesn't, please say so in an issue (see
[Reporting problems](#reporting-problems-and-helping-out)).

## What it does

Home has Quick check, Fault codes and History first, then a column for each unit: **Engine ECU**
and **ABS**.

- **Your vehicle:** the model (Defender Td5 or Discovery 2 Td5), whether air con and a rev counter
  are fitted, and the reg for the reports. Without air con, the engine ECU always reports the air
  con fan and clutch drives as faults; choose **Not fitted** and those show in grey and don't
  count. With no rev counter, Output tests leaves out the rev counter sweep.
- **Quick check:** both units' fault codes, the battery (charged, or charging with the engine
  running) and the coolant, read in one go and shown on one page. Read-only.
- **Fault codes:** reads the engine ECU's and the ABS unit's faults side by side, current and
  stored, and clears either one after a confirm. A clear reads the codes before and after, so you
  see what went and what came straight back. **Read both** reads the engine, then the ABS.
- **History:** every engine and ABS read and clear is saved by itself, as a report with the date,
  the reg and the ECU's names. Reads within 15 minutes of each other share a report. Add the
  mileage, **Save PDF** (made by the Pi's own Chromium), or **Copy to USB** stick. **Storage**
  shows what the history, recorded drives and tool logs take up, and deletes them after a
  confirm.
- **Gauges:** rev counter, boost, coolant, battery, road speed and more, live from the engine ECU
  through openhood. An engine check page shows injector balance, the accelerator pedal tracks,
  manifold pressure, air mass, fuel injected and the wastegate control. **Record** saves a drive
  log (CSV), or **diagnostic data** for testing: the drive log plus every message to and from the
  engine ECU, for working out new values. **Mark** notes what the vehicle was doing (idle, full
  throttle, lift off, steady cruise, something odd) in both files.
- **Output tests:** connect once, then fuel pump, glow plugs, warning lamp, rev counter, temp gauge
  and an injector click for each cylinder, with the engine stopped. The battery is watched while
  each runs, so a glow plug or fuel pump that draws nothing shows up.
- **Brake switch test:** four pedal readings through the engine ECU, with a pass or fail.
- **ABS check:** reads the Wabco unit's current and stored faults, with a live view of the wheel
  sensors and battery. From there, **Clear codes** and **Run pump** each ask first.
- **Bleed:** a guided power bleed (one caliper at a time, up to 10 s each, with a Stop) and
  modulator bleed, with the wheels still.
- **Other tools:** starts discovery2-diag's Dashboard or openhood on the cable, one at a time. The
  Dashboard can only read: its clear, test and bleed buttons are blocked at the port.
- **ECU info:** the map and tune names and part number, read once and kept.
- **Top bar:** cable, power and network status, the clock, screen brightness and power off.
- **Network and SSH:** the Pi's address, the SSH command and the fallback hotspot's details.
- **Update:** installs the latest launcher from GitHub, with a trial run first, a backup and Roll
  back. **Update tools** pulls the latest discovery2-diag and openhood.

| Quick check | Fault codes |
|---|---|
| ![Quick check](docs/screens/quick-result.png) | ![Fault codes](docs/screens/faults-engine-read.png) |
| **Output tests** | **ABS bleed** |
| ![Output tests](docs/screens/outputs-ran.png) | ![ABS bleed](docs/screens/bleed-done.png) |
| **History** | **Your vehicle** |
| ![History](docs/screens/history.png) | ![Your vehicle](docs/screens/vehicle.png) |
| **Record** | **Mark** |
| ![Record](docs/screens/record.png) | ![Mark](docs/screens/mark.png) |

## What you need

- A Raspberry Pi with Wi-Fi, running Raspberry Pi OS Trixie 64-bit with the desktop.
- The official Raspberry Pi 7" touchscreen (800x480). The layout is built for exactly that size.
- A **KKL 409.1 USB cable with an FTDI chip**, for the 16-pin diagnostic socket. The engine ECU
  and the ABS unit share its K-line (pin 7).
- A way to power the Pi in the vehicle, such as a good 12 V to USB-C supply.
- Optional: a push button between GPIO3 and ground, for shutting down.
- Another computer for SSH while you set it up.

## Install

**[INSTALL.md](INSTALL.md)** takes you from a fresh card to the launcher on the screen. In short:
flash Raspberry Pi OS, clone [discovery2-diag](https://github.com/Leijoma/discovery2-diag), copy
`launcher.py` and `td5-setup.sh` across, run the setup script, add the kiosk autostart and
reboot. After that, the Pi updates itself from this repo's `main` branch from its Update screen.

Once it's running, open **Your vehicle** on Home and set the model, air con and rev counter first.

## Safety

The rule is that nothing may brick or change the engine ECU. In short:

- **Engine ECU: reads, plus three kinds of write.** The requests a read needs (wake-up, session,
  seed and key, identification and local identifier reads); the fault clear, only from the Fault
  codes screen after a confirm; and the output tests and injector clicks, only from Output tests
  and only with the engine stopped. No immobiliser routines, memory access, coding or
  programming.
- **ABS unit: reads, plus clear codes, a pump run and the bleeds.** Clear codes and the pump run
  each have a confirm; the power bleed and modulator bleed run only from Bleed. The pump run and
  the bleeds only run with all four wheels reading still, and a power bleed is always followed by
  its stop.
- **Each write is allowed byte for byte, only in its own screen.** The exact bytes are in
  [CLAUDE.md](CLAUDE.md), under Safety rules.
- **Every helper that talks to the cable runs under a guard** that blocks anything outside its
  allowlist at the serial port, and **one job holds the cable at a time.** The test suite tries
  every forbidden request by every route and checks none reaches the port.
- **discovery2-diag's Dashboard can only read.** It runs under the same guard, so its clear,
  output test, injector, pump, SLS, valve test and bleed buttons all answer "Blocked".
- **The web server only listens on 127.0.0.1,** checks the Host header and needs `X-Launcher: 1`
  on every POST.
- **A launcher update can't land half done.** A new `launcher.py` has to compile and serve the
  page in a trial run before it replaces the old one, which is backed up first. It won't install
  while the cable is in use.

What's known and what's still unconfirmed is in [CLAUDE.md](CLAUDE.md), under "Not yet
confirmed" and "Open work".

## How it fits together

```
 Chromium kiosk ──> launcher.py (127.0.0.1:8000)
                      ├── openhood watch         (127.0.0.1:4848, read-only engine data)
                      ├── discovery2-diag Dashboard (127.0.0.1:8080)
                      └── guarded helpers        (fault codes, output tests, brake test, ECU info,
                                                  ABS check, pump, bleed)
                                │
                          KKL cable, K-line (pin 7)
                           ├── engine ECU (0x13)
                           └── Wabco ABS unit (0x29)
```

- `launcher.py` is the whole app in one file: a stdlib-only Python HTTP server with the page
  embedded. It's deployed as that one file.
- [discovery2-diag](https://github.com/Leijoma/discovery2-diag) provides the Dashboard, the K-line
  library the helpers import and the Td5 fault names. It's cloned to `~/discovery2-diag` on the Pi
  and isn't part of this repo.
- [openhood](https://github.com/tuffjocke/openhood) streams engine data for the gauges. It's
  installed with npm into `~/.local`.

## Reporting problems and helping out

Open an issue on this repo. It helps to include:

- Your model and year, and the **ECU info** screen's map and tune names.
- What you pressed and what the screen said. A photo of the screen is fine.
- For a gauge value that looks wrong, or a value you'd like added: on Gauges, **Record**, choose
  **Diagnostic data**, use **Mark** for what you're doing (idle, full throttle and so on), then
  attach the `drive-*-diagnostic.txt` file. It's every message to and from the engine ECU, so the
  value can be worked out from it. It has no reg or location in it, but have a look before you
  post it.
- For a fault or ABS problem, the report from **History** (Save PDF or Copy to USB).

Facts about these vehicles found this way are also welcome upstream at
[discovery2-diag](https://github.com/Leijoma/discovery2-diag).

## Develop and test

Needs Python 3 and git. Nothing in this section runs on the Pi.

```bash
tools/run-dev.sh            # then open http://127.0.0.1:8000/ in a 1000x600 window
```

The first run clones discovery2-diag into `test/devhome` and puts a simulated K-line with the ABS
unit and the engine ECU in front of it, built from a real Defender's answers. Other modes:
`refuse`, `moving`, `wiggle` and `silent`. Files in `test/state` steer the fakes; see CLAUDE.md.

The page source is `src/page.html`. After editing it, copy it into `launcher.py`:

```bash
python3 tools/splice.py
```

Tests:

```bash
pip install -r requirements-dev.txt
python3 -m pytest
```

Run `tools/run-dev.sh` once first so discovery2-diag is in `test/devhome`, or point `TD5_D2_DIR` at
a checkout. The suite takes about 7 minutes.

- **Guard tests** (`tests/test_guards.py`) start each helper through the launcher against a fake
  serial port that records every write, then try every forbidden request by every route to the
  port. What reaches the port is checked against `tests/kline_spec.py`, written from the safety
  rules. Every route has to be blocked before the port. The Dashboard gets the same treatment,
  then every write button on its page is pressed.
- **The rest:** decoders, history and reports, recording, the cable lock and quiet-line timing,
  the web checks, self-update, the page staying in sync with `src/`, and no em dashes in the UI.
- **Screens** (`tests/test_screens.py`): Playwright at 1000x600 over every screen, checking nothing
  scrolls or overflows where it mustn't. Skipped if Playwright isn't installed. Screenshots go to
  `test/screens/`.
- **The online demo** (`docs/demo`, `tests/test_demo.py`): the page with `src/demo.js`, which
  answers every `/api` call in the browser from `docs/demo/recording.js`. `tools/splice.py` keeps
  the demo's copy of the page up to date. When the launcher's answers change shape, record it again
  with `tools/record-demo.sh` (about 5 minutes: it drives the dev launcher through every screen).
  GitHub Pages serves `docs/` from `main`.

Pull requests are welcome. Keep `launcher.py` a single stdlib-only file, keep the guards, and
don't add a new write to either unit without the exact bytes from a real capture and a test in
`tests/test_guards.py`.

## Layout

| Path | What it is |
|---|---|
| `launcher.py` | The app. Deployed to `~/td5-launcher/launcher.py`. |
| `src/page.html` | The page source, spliced into `launcher.py` by `tools/splice.py`. |
| `td5-setup.sh` | One-off Pi setup. See INSTALL.md. |
| `tools/run-dev.sh` | Runs the launcher on a dev machine with fakes. Never on the Pi. |
| `test/fakes/` | Fake system tools, a fake openhood and simulated K-lines. |
| `tests/` | The pytest suite. `tests/harness/` is test-only. |
| `reference/defender-1999/` | Real logs and readings from a 1999 Defender Td5. See its README. |
| `docs/demo/` | The online demo, served by GitHub Pages. `docs/screens/` holds the README's screenshots. |
| `CLAUDE.md` | Hardware, safety rules and exact bytes, what's known, open work. |

## Licence and credits

Copyright (C) 2026 freddiedavis and contributors.

The Td5 launcher is free software: you can redistribute it and/or modify it under the terms of the
**GNU General Public License, version 3 or (at your option) any later version**. It's distributed
in the hope that it will be useful, but **without any warranty**, without even the implied
warranty of merchantability or fitness for a particular purpose. See [LICENSE](LICENSE).

It stands on other people's work:

- **[discovery2-diag](https://github.com/Leijoma/discovery2-diag)** by Leijoma: the K-line
  library, the Td5 fault names and the Dashboard. AGPL-3.0-or-later (code) and CC BY-SA 4.0
  (data). It's installed separately and keeps its own licence.
- **[openhood](https://github.com/tuffjocke/openhood)** by tuffjocke: the live engine data.
  GPL-3.0. Installed separately from npm.
- **[Fira Sans](https://github.com/mozilla/Fira)**, embedded in the page: SIL Open Font License
  1.1, in [LICENSES/OFL-1.1-FiraSans.txt](LICENSES/OFL-1.1-FiraSans.txt).

Land Rover, Defender and Discovery are trademarks of Jaguar Land Rover Limited. Nanocom is a
trademark of its owner. This project isn't affiliated with, endorsed by or connected to either of
them. The names are only used to say which vehicles it's for and what it's like.
