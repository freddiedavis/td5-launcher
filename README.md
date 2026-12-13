# Td5 launcher

A touch screen diagnostic tool for a 1999 Land Rover Defender Td5, along the lines of a Nanocom. It
runs on a Raspberry Pi behind the dash and talks to the truck through a KKL cable on the diagnostic
socket. On the Pi's 7" screen it reads and clears fault codes, runs output tests and the ABS bleed,
and shows live engine data.

![Home screen](docs/screens/home.png)

*Screenshots are from a dev run against the fakes in `test/fakes`, not the truck.*

## What it does

Home has Quick check, Fault codes and History first, then a column for each unit: **Engine ECU** and **ABS**.

- **Quick check:** both units' fault codes, the battery (charged, or charging with the engine
  running) and the coolant, read in one go and shown on one page. Read-only.
- **Fault codes:** reads the engine ECU's and the ABS unit's faults side by side, current and
  stored, and clears either one after a confirm. A clear reads the codes before and after, so you
  see what went and what came straight back. **Read both** reads the engine, then the ABS.
- **History:** every engine and ABS read and clear is saved by itself, as a report with the date,
  the reg and the ECU's names. Reads within 15 minutes of each other share a report. Add the
  mileage, **Save PDF** (made by the Pi's own Chromium), or **Copy to USB** stick. Type the reg
  once and it goes on every report. **Storage** shows what the history, recorded drives and tool
  logs take up, and deletes them after a confirm.
- **Gauges:** rev counter, boost, coolant, battery, road speed and more, live from the engine ECU
  through openhood. An engine check page shows injector balance, the accelerator pedal tracks,
  manifold pressure, air mass, fuel injected and the wastegate control. **Record** saves a drive
  log (CSV), or **diagnostic data** for testing: the drive log plus every message to and from the
  engine ECU, for working out new values. **Mark** notes what the truck was doing (idle, full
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
  back (or `launcher.py --update` over SSH). Update tools pulls the latest discovery2-diag and
  openhood.

| Quick check | Fault codes |
|---|---|
| ![Quick check](docs/screens/quick-result.png) | ![Fault codes](docs/screens/faults-engine-read.png) |
| **Output tests** | **ABS bleed** |
| ![Output tests](docs/screens/outputs-ran.png) | ![ABS bleed](docs/screens/bleed-done.png) |
| **History** | **Storage** |
| ![History](docs/screens/history.png) | ![Storage](docs/screens/storage.png) |
| **Record** | **Mark** |
| ![Record](docs/screens/record.png) | ![Mark](docs/screens/mark.png) |

## Safety

The rule is that nothing may brick or change the engine ECU. In short:

- **Engine ECU: reads, plus the writes asked for.** The requests a read needs (wake-up, session,
  seed and key, identification and local identifier reads); the fault clear, only from the Fault
  codes screen after a confirm; and the output tests and injector clicks, only from Output tests
  and only with the engine stopped. No immobiliser routines, memory access or programming.
- **ABS unit: reads, plus the writes asked for:** clear codes and a pump run, each behind a
  confirm; the power bleed and modulator bleed, only from Bleed. The pump run and the bleeds only
  run with all four wheels reading still, and a power bleed is always followed by its stop.
- **Each write is allowed byte for byte, only in its own screen.** The exact bytes are in CLAUDE.md.
- **Every helper that talks to the cable runs under a guard** that blocks anything outside its
  allowlist, and **one job holds the cable at a time.**
- **discovery2-diag's Dashboard can only read.** It runs under the same guard, with the read rules
  of both units, so its clear, output test, injector, pump, SLS, valve test and bleed buttons all
  answer "Blocked".
- **The web server only listens on 127.0.0.1,** checks the Host header and needs `X-Launcher: 1` on
  every POST.
- **A launcher update can't land half done.** The Pi reads its GitHub repo with a read-only deploy
  key. A new `launcher.py` has to compile and serve the page in a trial run before it replaces the
  old one, which is backed up first. It won't install while the cable is in use, and the restart
  waits for any job on the cable to finish.

The full rules, what's known about the truck and the open work are in [CLAUDE.md](CLAUDE.md).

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
- [discovery2-diag](https://github.com/Leijoma/discovery2-diag) (Leijoma) provides the Dashboard and
  the K-line library the helpers import. It's cloned to `~/discovery2-diag` on the Pi and isn't
  part of this repo.
- [openhood](https://www.npmjs.com/package/openhood) (tuffjocke) streams engine data for the
  gauges. It's installed with npm into `~/.local`.

## Install

See **[INSTALL.md](INSTALL.md)** for setting up a Pi from a fresh card, deploying a new
`launcher.py`, rolling back and troubleshooting.

## Develop and test

Needs Python 3 and git. Nothing in this section runs on the Pi.

```bash
tools/run-dev.sh            # then open http://127.0.0.1:8000/ in a 1000x600 window
```

The first run clones discovery2-diag into `test/devhome` and puts a simulated K-line with the ABS
unit and the engine ECU in front of it, built from the truck's real answers. Other modes: `refuse`, `moving`,
`wiggle` and `silent`. Files in `test/state` steer the fakes; see CLAUDE.md.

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
  serial port that records every write, then try every forbidden request by every route to the port.
  What reaches the port is checked against `tests/kline_spec.py`, written from the safety rules.
  Every route has to be blocked before the port. The Dashboard gets the same treatment, then every
  write button on its page is pressed.
- **The rest:** decoders, the cable lock and quiet-line timing, the web checks, the page staying in
  sync with `src/`, and no em dashes in the UI.
- **Screens** (`tests/test_screens.py`): Playwright at 1000x600 over every screen, checking nothing
  scrolls or overflows where it mustn't. Skipped if Playwright isn't installed. Screenshots go to
  `test/screens/`.

## Layout

| Path | What it is |
|---|---|
| `launcher.py` | The app. Deployed to `~/td5-launcher/launcher.py`. |
| `src/page.html` | The page source, spliced into `launcher.py` by `tools/splice.py`. |
| `td5-setup.sh` | One-off Pi setup. See INSTALL.md. |
| `tools/run-dev.sh` | Runs the launcher on a dev machine with fakes. Never on the Pi. |
| `test/fakes/` | Fake system tools, a fake openhood and simulated K-lines. |
| `tests/` | The pytest suite. `tests/harness/` is test-only. |
| `reference/truck-2026-12-12/` | Real logs and readings from the truck. |
| `CLAUDE.md` | Hardware, safety rules, what's known about the truck, open work. |

## Status

On 12 Dec 2026 the truck gave its ECU info, brake switch readings, live engine data and ABS faults;
the results are in CLAUDE.md and `reference/truck-2026-12-12/`. Not yet confirmed on the Defender's
Wabco unit: Clear codes, Run pump and the bleeds (proven on a Discovery 2 only), the engine output tests,
some of the ABS scales and the wheel order. See "Not yet confirmed on the truck" and "Open work" in CLAUDE.md.
