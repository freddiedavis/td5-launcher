# Td5 launcher

An in-car diagnostic launcher for Fred's 1999 Land Rover Defender Td5. It runs on a Raspberry Pi behind
the dash and talks to the truck through a KKL cable. The owner is an experienced IT engineer (Linux,
networking): explain car and protocol specifics, not shell basics.

## Hardware and platform

- Raspberry Pi: hostname `td5-diagnostic`, user `td5`, Raspberry Pi OS Trixie 64-bit, labwc. It
  was `MA` / `musicassistant` until Dec 2026, so the logs in `reference/` still show those names.
- Original 7" DSI touchscreen, 800x480. Chromium kiosk with `--force-device-scale-factor=0.8`, so the
  page is **1000x600 CSS px**. Main screens must not scroll.
- KKL 409.1 FTDI cable on the diagnostic socket. K-line (pin 7) is shared by the engine ECU (0x13,
  KWP2000, fast init, seed/key) and the Wabco ABS unit (0x29, fast init, no session or unlock).
- The truck: early Td5 engine ECU (probably MSB), Wabco ABS with traction control, aftermarket Avital
  immobiliser, no air con, no cruise control.

## Files

| Path | What it is |
|---|---|
| `launcher.py` | The whole app, deployed as one file to `~/td5-launcher/launcher.py`. Stdlib-only Python HTTP server on 127.0.0.1:8000; Chromium shows it. The page is embedded as `PAGE_TEMPLATE`. |
| `src/page.html` | The page source (HTML, CSS, plain JS, inline SVG, embedded Fira Sans). Edit here, then run `tools/splice.py`. |
| `td5-setup.sh` | Pi setup: touch fix, openhood, discovery2-diag update (not the first clone), backlight, shutdown button, fallback hotspot. Not the kiosk autostart. |
| `README.md`, `INSTALL.md` | Overview, and setting up, updating and troubleshooting the Pi. |
| `tools/splice.py` | Copies `src/page.html` into `launcher.py`. |
| `tools/run-dev.sh` | Runs the launcher on a dev machine with fakes (see below). Never on the Pi. |
| `test/fakes/` | Fake system tools (nmcli, vcgencmd, npm, systemctl, timedatectl, hostname), a fake openhood, and three stand-ins for pyserial: `serial-wabco` (a simulated K-line with an ABS unit that gives the truck's real answers), `serial-td5` (the same for the engine ECU, used by the guard tests) and `serial-silent`. |
| `tests/` | The pytest suite (see Develop and test). `tests/harness/` is test-only and never deployed. |
| `reference/truck-2026-12-12/` | Real data from the truck: raw K-line logs for the engine ECU and the ABS unit, the Dashboard's and openhood's logs, `ecu-info.json`, and a summary PDF. |

## Outside tools (not ours)

- **discovery2-diag** (Leijoma, Python, `~/discovery2-diag` on the Pi). Its Dashboard runs on
  127.0.0.1:8080 with `--raw-log`. Our helpers import its library (`KLine`, `KWP2000`, `Td5`, `Slabs`).
- **openhood** (tuffjocke, Node, `~/.local/bin/openhood`). `watch` streams engine data over SSE on
  127.0.0.1:4848/events; `request` does one read-only request. Its own allowlist only permits reads.

## Safety rules

The owner's rule: nothing may brick or change the engine ECU. **Ask before adding any new write to
either ECU.**

1. **Engine ECU: read-only, always.** Allowed: 81, 82, 3E, 1A, 21, 20, `10 A0`, `27 01`/`27 02` (the
   session and unlock any Td5 read needs). Never: fault clears, routines (including the immobiliser
   `31 C0`/`33 C0`), output tests, memory reads or writes, coding, programming sessions, flashing.
2. **ABS: two writes only,** each asked for by the owner on 12 Dec 2026 and behind a confirm screen:
   - Clear codes, `14 FF FF`.
   - Pump run, `31 25 08 FA`, and only if 21 43 shows all four wheels still.

   Each is allowed byte for byte and only in its own mode. It's checked twice: on the KWP message
   (`KLine.request`/`converse`) and on the raw frame at `SerialTransport.send`. Never send
   `31 25 02 FA`: the sources disagree on whether it turns the pump off or sounds the SLS buzzer. No
   bleeds, valve tests or lamp tests. The ABS check and the live view are read-only.
3. **Every helper that talks to the cable** runs as a subprocess with a guard. Keep the guards when
   changing helpers. Test that blocked frames never reach the port: `FAKE_SERIAL_LOG` records every
   frame written.
4. **One job on the cable at a time** (`claim_cable`/`free_cable`). openhood and the Dashboard can't
   start while a job holds it.
5. **Quiet line before connecting:**
   - The Td5 keeps a session open until the line has been quiet for a few seconds, and every refused
     connect starts the wait again. So the launcher waits 8 s before openhood connects, and restarts
     openhood after 15 s of quiet if it's refused twice ("last session open").
   - The Wabco unit needs about 25 to 28 s of quiet before it answers a wake-up.
6. **Web:** bound to 127.0.0.1, with a Host header check, and POSTs need `X-Launcher: 1`.

## What we know about the truck (12 Dec 2026)

- **Engine ECU:**
  - Map `sttlp005`, fuel tune `sthle016`, homologation 4143. Land Rover-style names, probably the
    original map.
  - Early-ECU signs: pedal track 3 reads 0 V, and the `21 1B` answer is 8 bytes, with the supply at
    data offset 6 (not 8).
  - The external air sensor isn't fitted: it reads 150 °C, raw `00 04`.
- **Engine faults before they were cleared:**
  - Stored: injector 4 open circuit, fuel pump drive open load, high speed crank.
  - Air con fan and clutch open loads: normal on a Defender, and they always come back.
  - Five Nanocom "invalid" bits.

  After clearing, only the air con ones came back in 20 minutes of idling.
- **Injector balance, cold:** -4, -14, +9, +17, -6. Cylinder 4 is the outlier every time.
- **ABS faults:** current 01-05, pump failure, pump sticking. Stored 01-05 and 01-07, shuttle valve
  switch long-term failure.
- **ABS unit:** software KRDE14A0, EBTE87A0, CDDE86C0, KWDE11A0. It answers `21 11` and `21 42` to
  `21 50`. It refuses `21 3B`, `54`, `56` and `58`, which is why the Dashboard's ABS screen keeps
  dropping its connection.
- **Brake switch test:** passed (`61 1E 03 C2` released, `03 42` pressed).
- **Battery:** the engine ECU read 12.8 V just after a cold start, then 13.4 to 13.7 V. The ABS unit's
  `21 44` byte 12 / 16 gave 12.9 V.

## Not yet confirmed on the truck

- Whether the Defender's Wabco unit accepts `14 FF FF` and `31 25 08 FA` (both proven on a Discovery 2
  only), and whether `FA` makes it a timed run.
- Scales and order:
  - `21 50` at ×0.019 V.
  - `21 44` byte 12 at ×1/16 for the battery.
  - `21 43` wheel speeds: `7C 00` means still.
  - Wheel order assumed FR, FL, RR, RL, from Discovery 2 notes.
- Which bit of `21 42`/`21 48` is the shuttle valve switch.

## Conventions

- UI copy: plain English, sentence case. **No em dashes anywhere, in the UI or in replies to the
  owner:** use commas or hyphens.
- Temperatures in °C.

## Develop and test

- **Run it:** `tools/run-dev.sh [normal|refuse|moving|wiggle|silent]`, then open
  http://127.0.0.1:8000/ in a 1000x600 window. It clones discovery2-diag into `test/devhome` the
  first time and puts the simulated ABS unit in front of pyserial there.
- **Control files** in `test/state`:
  - `pedal`: the `21 1E` answer for the brake test.
  - `gaugemode`: `live`, `failed` or `refused`, for the fake openhood.
  - `ecumode`: `nnn`, `msb` or `dead`.
  - `ecunames`: the tune names to return.
  - `serial.log`: every frame written to the "cable".
- **After editing `src/page.html`:** run `python3 tools/splice.py`.
- **Tests:** `pip install -r requirements-dev.txt`, run `tools/run-dev.sh` once (it clones
  discovery2-diag into `test/devhome`; or set `TD5_D2_DIR`), stop it, then `python3 -m pytest`.
  About 90 s.
  - `tests/test_guards.py`: every helper is started through the launcher against a fake port that
    records each write (`serial-td5` for the engine helpers, `serial-wabco` for the ABS ones). Once it
    has connected, `tests/harness/sitecustomize.py` plays a discovery2-diag gone bad and tries every
    forbidden request by every route to the port. What reached the port is checked against
    `tests/kline_spec.py`, written from the safety rules above, not from `launcher.py`.
  - The `xfail(strict=True)` guard tests are real gaps, not flaky tests. When a guard closes one,
    the test passes, strict turns that into a failure, and the mark has to come off.
  - `test_decoders.py`, `test_cable_lock.py` (with openhood refusal recovery) and
    `test_web_and_file.py` (Host and `X-Launcher` checks, stdlib only, page in sync with `src/`).
  - `test_screens.py`: Playwright at 1000x600 over every screen, screenshots in `test/screens/`.
    Needs ports 8000 and 4848 free. Skipped without Playwright.

## Deploy

Full steps, rollback and troubleshooting are in `INSTALL.md`. From the owner's Mac. On the Pi's hotspot (Td5-Pi) the Pi is 10.42.0.1; on home Wi-Fi it's 10.12.0.24.

```
ssh td5@10.42.0.1 'cp ~/td5-launcher/launcher.py ~/td5-launcher/launcher.py.bak'
scp launcher.py td5@10.42.0.1:~/td5-launcher/
ssh -t td5@10.42.0.1 sudo reboot
```

Logs on the Pi:
- `~/td5-logs`: tool logs and recorded drives.
- `~/discovery2-diag/logs`: raw K-line traffic.
- `~/td5-launcher/ecu-info.json`: the ECU info read.

The Pi has no time source on its hotspot, so log timestamps can be days out.

## Open work

1. **Confirm on the truck:** the pump run and the clear on the Defender's Wabco unit, the wheel order
   (spin a known wheel in Live view), the shuttle switch bit (press the brake pedal in Live view), and
   the scales.
2. **Guard gaps the tests found** (the xfails in `tests/test_guards.py`): the brake read, ECU info
   and ABS check helpers only guard `KLine.request`/`converse`, so a frame sent any lower down
   reaches the port. The ABS tool's wire guard only checks the first frame of a write. Nothing
   guards the pyserial object itself.
3. **Pin versions:** use known-good versions of discovery2-diag and openhood. "Update tools" pulls the
   latest, and the helpers use discovery2-diag's internals.
4. **The Dashboard has no guard.** One tap from Home, it can clear engine faults (`31 DD`, sent three
   times in the raw logs in `reference/`), run engine output tests (`30 xx`) and injector pulses
   (`31 C2`), which discovery2-diag marks experimental, and run ABS bleeds, valve tests and the
   pump. Its `--public` flag doesn't help: at `3a6d946` only the old v1 page reads it, and the
   launcher shows the v2 page. The fix is the same port-level guard as the helpers, run around
   `tools/dashboard.py`. Which writes it keeps is the owner's decision.
5. **Record** should refuse, or say so, when openhood isn't connected. Today that gives an empty CSV.
6. **Tidy-up:** `LOG_DIR` is defined twice in `launcher.py`. The second one wins (`~/td5-logs`).
7. **Maybe:** shut down when the ignition goes off (CarPiHAT PRO 5 or Witty Pi 5), once the owner
   picks the hardware.
