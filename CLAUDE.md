# Td5 launcher

A free (GPL-3.0-or-later) diagnostic tool for the Land Rover Defender Td5 and Discovery 2 Td5. It
runs on a Raspberry Pi with the official touchscreen and talks to the vehicle through a KKL cable.
It's for diagnosis, not an in-car display: reading and clearing fault codes and running checks come
first. The maintainer (freddiedavis) is an experienced IT engineer (Linux, networking): explain car
and protocol specifics, not shell basics. It was built on, and tested against, the maintainer's
1999 Defender: "the reference Defender" below.

## Hardware and platform

- Raspberry Pi: Raspberry Pi OS Trixie 64-bit, labwc. The docs use hostname `td5-diagnostic` and
  user `td5`, but nothing depends on them: the launcher and the setup script work out the user
  and home directory when they run.
- Original 7" DSI touchscreen, 800x480. Chromium kiosk with `--force-device-scale-factor=0.8`, so the
  page is **1000x600 CSS px**. Main screens must not scroll.
- KKL 409.1 FTDI cable on the diagnostic socket. K-line (pin 7) is shared by the engine ECU (0x13,
  KWP2000, fast init, seed/key) and the Wabco ABS unit (0x29, fast init, no session or unlock).
- The reference Defender: early Td5 engine ECU (probably MSB), Wabco ABS with traction control,
  aftermarket immobiliser, no air con, no cruise control, no rev counter.
- **Your vehicle** (`~/td5-launcher/vehicle.json`, `History.vehicle()`/`set_vehicle()`, POST
  `/api/vehicle`): the model (`MODELS`: `defender` or `discovery2`, None until chosen), whether
  air con and a rev counter are fitted (`FITTED`: True, False, or None until chosen) and the reg.
  It changes wording, the report's title, which faults count and which output tests show, never
  what's sent. With the rev counter False, Output tests leaves out `rev_counter` (the page only:
  the backend still accepts it). Air con faults (`kind == "aircon"`) are left out of
  the counts and shown in grey only when air con is False; when it's None they count, with a hint
  to set it. openhood's `--car`, the name its own test history is kept under, follows the model
  (`OPENHOOD_CAR`). Keep new vehicle-specific behaviour behind this setting, not hard-coded.

## Files

| Path | What it is |
|---|---|
| `launcher.py` | The whole app, deployed as one file to `~/td5-launcher/launcher.py`. Stdlib-only Python HTTP server on 127.0.0.1:8000; Chromium shows it. The page is embedded as `PAGE_TEMPLATE`. |
| `src/page.html` | The page source (HTML, CSS, plain JS, inline SVG, embedded Fira Sans). Edit here, then run `tools/splice.py`. |
| `td5-setup.sh` | Pi setup: touch fix, openhood, discovery2-diag update (not the first clone), backlight, shutdown button, fallback hotspot, and the clone the launcher updates from (public HTTPS by default; a read-only deploy key for a private fork's SSH address in `TD5_REPO`). Not the kiosk autostart. |
| `README.md`, `INSTALL.md` | The public page (features, supported vehicles, safety, credits), and setting up, updating and troubleshooting the Pi. |
| `LICENSE`, `LICENSES/` | GPL-3.0 for the project; the SIL OFL 1.1 for the embedded Fira Sans. New source files get the same SPDX header as `launcher.py`. |
| `tools/splice.py` | Copies `src/page.html` into `launcher.py`, and refreshes the online demo's copy of the page. |
| `tools/run-dev.sh` | Runs the launcher on a dev machine with fakes (see below). Never on the Pi. |
| `test/fakes/` | Fake system tools (nmcli, vcgencmd, npm, systemctl, timedatectl, hostname), a fake openhood, and three stand-ins for pyserial: `serial-wabco` (a simulated K-line with an ABS unit that gives the reference Defender's real answers), `serial-td5` (the same for the engine ECU; `serial-wabco` hands it the engine's frames when `FAKE_TD5_SERIAL` points at it, as `run-dev.sh` does) and `serial-silent`. |
| `tests/` | The pytest suite (see Develop and test). `tests/harness/` is test-only and never deployed. |
| `docs/demo/` | The online demo on GitHub Pages (Pages serves `docs/` from `main`). `app.html` is the page plus `demo.js` (from `src/demo.js`), which answers every `/api` call in the browser from `recording.js`: a recording of the dev launcher, on the simulated vehicle, driven through every screen by `tests/record_demo.py` (`tools/record-demo.sh`). Pressing a button replays what the launcher answered to the same press, sped up to 12 s at most (only presses that finished by themselves are kept, so a press cut short by Stop never spins for ever); Your vehicle, brightness, the history list and Record with Mark are kept by `demo.js` itself; power off, the Dashboard and installing say it's a demo. `tools/demo_build.py` builds both files and scrubs the recording's temporary paths. |
| `reference/defender-1999/` | Real data from the reference Defender: raw K-line logs for the engine ECU and the ABS unit, the Dashboard's and openhood's logs and `ecu-info.json`. No VIN or reg; the username in the logs is anonymised. `reference/README.md` describes it. |

## Outside tools (not ours)

- **discovery2-diag** (Leijoma, Python, `~/discovery2-diag` on the Pi). Its Dashboard runs on
  127.0.0.1:8080 with `--raw-log`, started through `DASHBOARD_GUARD` so it can only read (safety
  rule 4). Our helpers import its library (`KLine`, `KWP2000`, `Td5`, `Slabs`).
- **openhood** (tuffjocke, Node, `~/.local/bin/openhood`). `watch` streams engine data over SSE on
  127.0.0.1:4848/events; `request` does one read-only request. Its own allowlist only permits reads.
  `GaugeFeed` also decodes some of openhood's raw `traffic` lines itself, for values openhood
  doesn't name: `61 1B` (pedal tracks), `61 1C` (manifold pressure, word 0 / 100 kPa, and the air
  mass sensor voltage, word 6 / 1000 V) and `61 1D` (wastegate control, byte 17 as a percentage of
  255). New values go at the end of `RECORD_KEYS`, so older CSVs keep their columns, and each needs
  a `PLAUSIBLE` range.
- **Recording:** Record asks what to record. A drive log is `drive-<stamp>.csv`, with a `mark`
  column at the end. Diagnostic data adds `drive-<stamp>-diagnostic.txt`: a `#` header saying it's
  test data, then every openhood traffic line as it came, after the seconds since Record was
  pressed. It starts with `GaugeFeed.recent` (openhood's last 500 lines, with negative seconds),
  and after a reconnect it writes only the backlog lines newer than the last one (openhood's clock
  is `performance.now()`, so it goes back to 0 when openhood restarts). Mark (`MARKS`) writes a
  numbered note to both files. It sends nothing to the ECU. Send these files to work out new
  values: the raw answers can be decoded again later.

## Safety rules

The maintainer's rule: nothing may brick or change the engine ECU. **Ask the maintainer before adding
any new write to either ECU,** and only with exact bytes captured from a real tool, never guessed.

1. **Engine ECU: reads, plus the writes the maintainer asked for.** Allowed reads: 81, 82, 3E, 1A, 21,
   20, `10 A0`, `27 01`/`27 02` (the session and unlock any Td5 read needs). The writes, all asked
   for by the maintainer on 12 Dec 2026:
   - The fault clear, `31 DD` followed by 18 `00` bytes, only in the Fault codes screen's clear
     mode, behind a confirm. It's the same clear the Dashboard sent on the reference Defender,
     and the ECU answered `71 DD`.
   - Output tests, only in the Output tests bench, and only when `21 09` reads 0 rpm right before:
     fuel pump `30 A1 FF`, warning lamp `30 A2 FF`, glow plugs `30 B3 FF`, rev counter `30 B7 FF`,
     temp gauge `30 BA FF`, and the injector click `31 C2 01` to `31 C2 05`.

   Never: the immobiliser routines `31 C0`/`33 C0` (the maintainer ruled out even the status read), the
   A/C, EGR and wastegate outputs, any other routine, memory reads or writes, coding, programming
   sessions, flashing.
2. **ABS: reads, plus the writes the maintainer asked for,** all on 12 Dec 2026:
   - Clear codes, `14 FF FF`, behind a confirm.
   - Pump run, `31 25 08 FA`, behind a confirm, and only if 21 43 shows all four wheels still.
   - In the Bleed bench, and only with all four wheels still: power bleed start
     `31 22 04 00 49 C4` + 8 x `00`, power bleed stop `31 22 04 00 40 00` + 8 x `00`, and the four
     modulator bleed steps `31 22 11`..`14 00 C0 7D 00 BB` + 6 x `00`, 2.3 s apart. The stop
     always follows a start, after 10 s at most, on Stop, on disconnect and on SIGTERM.

   Never send `31 25 02 FA`: the sources disagree on whether it turns the pump off or sounds the
   SLS buzzer. No wheel valve tests (`31 22 10`..`13` with a valve mask), SLS routines or lamp
   tests. The ABS check and the live view are read-only.
3. **Every helper that talks to the cable** runs as a subprocess and starts with `PORT_GUARD`. Each
   write is allowed byte for byte and only in its own mode, and it's checked twice:
   - On the KWP message (`KLine.request`/`converse`).
   - On the bytes handed to pyserial's `Serial.write`: every frame in a write is checked, a frame
     with an address must be addressed to a unit the helper talks to, and anything that isn't whole
     frames with a good checksum is refused. The only exception is the single `00` byte of a fast
     init.

   Only the wake-up (`81`) carries an address. The frames after it don't, and every unit with a
   link open takes them as its own (discovery2-diag's notes: a Td5 left in session answers the
   ABS unit's wake-up). So the port guard keeps the units that may be listening: an addressed frame
   adds its unit, and an unaddressed `82` (stop communication) ends every link. A frame must pass
   the rule of every unit that may hear it; with nobody listening, every unit's rule.

   Keep the guards when changing helpers. Test that blocked frames never reach the port:
   `FAKE_SERIAL_LOG` records every frame written.
4. **discovery2-diag's Dashboard can only read.** Asked for by the maintainer on 12 Dec 2026. Its page
   has no gate on `/command`, which can clear codes, run output tests, injector clicks, SLS
   routines, the pump, valve tests and bleeds. The launcher starts it through `DASHBOARD_GUARD`:
   the port guard with the engine ECU's reads (rule 1) and the ABS unit's reads (rule 2), then
   `tools/dashboard.py` run in the same process. Its write buttons answer "Blocked: blocked a frame
   on the wire", and frames to any other address (airbag, BCU, the V8's OBD) are blocked too. The
   one gap: a unit that ignored the `82` and kept its link open could still hear the engine's
   session and unlock requests (`10 A0`, `27 01`, `27 02`), which aren't writes.
5. **One job on the cable at a time** (`claim_cable`/`free_cable`). openhood and the Dashboard can't
   start while a job holds it. A bench (Output tests, Bleed) holds the cable while it's connected:
   it lets go when you leave its screen, after 20 s unseen or 5 minutes without a test, and another
   job can take the cable from it only when no test is running.
6. **Quiet line before connecting:**
   - The Td5 keeps a session open until the line has been quiet for a few seconds, and every refused
     connect starts the wait again. So the launcher waits 8 s before openhood connects, and restarts
     openhood after 15 s of quiet if it's refused twice ("last session open").
   - The Wabco unit needs about 25 to 28 s of quiet before it answers a wake-up.
7. **Web:** bound to 127.0.0.1, with a Host header check, and POSTs need `X-Launcher: 1`.

## What we know about the reference Defender (12 Dec 2026)

- **Engine ECU:**
  - Map `sttlp005`, fuel tune `sthle016`, homologation 4143. Land Rover-style names, probably the
    original map.
  - Early-ECU signs: pedal track 3 reads 0 V, and the `21 1B` answer is 8 bytes, with the supply at
    data offset 6 (not 8).
  - The external air sensor isn't fitted: it reads 150 °C, raw `00 04`.
- **Engine faults before the Dashboard cleared them:**
  - Stored: injector 4 open circuit, fuel pump drive open load, high speed crank.
  - Air con fan and clutch open loads: normal with no air con fitted, and they always come back.
  - Five Nanocom "invalid" bits.

  After clearing, only the air con ones (and one unnamed bit, byte 25 bit 5) came back in 20 minutes
  of idling. With Your vehicle set to no air con, the Fault codes screen lists them in grey and
  doesn't count them. In a later session the fuel pump drive open load was stored again, so it
  comes and goes; injector 4 and high speed crank hadn't come back.
- **Injector balance, cold:** -4, -14, +9, +17, -6. Cylinder 4 is the outlier every time.
- **ABS faults:** current 01-05, pump failure, pump sticking. Stored 01-05 and 01-07, shuttle valve
  switch long-term failure.
- **ABS clear (a later session in Dec 2026):** the launcher's Clear codes, `14 FF FF`, worked on
  this Wabco unit. It wasn't refused, and both memories read all zero straight after (current
  01-05 and stored 01-05 and 01-07 before). The traction control light stayed off for about 5
  minutes of driving, then was on from the next start, which fits an intermittent pump fault. The
  codes weren't read after that restart.
- **ABS unit:** software KRDE14A0, EBTE87A0, CDDE86C0, KWDE11A0. It answers `21 11` and `21 42` to
  `21 50`. It refuses `21 3B`, `54`, `56` and `58`, which is why the Dashboard's ABS screen keeps
  dropping its connection.
- **Brake switch test:** passed (`61 1E 03 C2` released, `03 42` pressed).
- **Battery:** the engine ECU read 12.8 V just after a cold start, then 13.4 to 13.7 V. The ABS unit's
  `21 44` byte 12 / 16 gave 12.9 V.
- **`21 1C` and `21 1D` at idle** (200 and 198 answers in the Dashboard's raw logs):
  - `61 1C` word 0 is manifold pressure, 97.9 to 99.4 kPa at idle. Word 6 follows the air mass:
    about 1.75 to 2.0 V at idle, 0.06 V with the key on.
  - In `61 1D`, the word at offset 14 equals the injected fuel (offset 6) in 197 of 198 answers. So
    byte 15 isn't EGR, as discovery2-diag's map guesses, and the launcher doesn't show EGR.
  - `61 1D` byte 17 fell from 41 to 20 as the engine warmed, which fits the wastegate control.

## Not yet confirmed

- Whether a Defender's Wabco unit accepts `31 25 08 FA` (proven on a Discovery 2 only), and whether
  `FA` makes it a timed run. `14 FF FF` is now proven on the reference Defender too.
- The engine output tests, the injector click and both bleeds: the bytes are discovery2-diag's
  captures from the factory tool on a Discovery 2 Td5 and its Wabco unit. How long each output
  runs, and whether `49 C4` in the power bleed is a 2.5 s run time (`0x9C4` = 2500), aren't known.
- Scales and order:
  - `21 50` at ×0.019 V.
  - `21 44` byte 12 at ×1/16 for the battery.
  - `21 43` wheel speeds: `7C 00` means still.
  - Wheel order assumed FR, FL, RR, RL, from Discovery 2 notes.
- Which bit of `21 42`/`21 48` is the shuttle valve switch.
- That `61 1D` byte 17 is the wastegate control and `61 1C` word 6 is the air mass sensor voltage.
  The page marks both as unconfirmed. Only idle data exists so far.

## Conventions

- UI copy: plain English, sentence case. Say "the vehicle", not "the truck" or "the car", and don't
  assume a model: use Your vehicle where it matters. **No em dashes anywhere, in the UI, the docs or
  in replies to the maintainer:** use commas or hyphens.
- Temperatures in °C.

## Develop and test

- **Run it:** `tools/run-dev.sh [normal|refuse|moving|wiggle|silent]`, then open
  http://127.0.0.1:8000/ in a 1000x600 window. It clones discovery2-diag into `test/devhome` the
  first time and puts the simulated K-line, with the ABS unit and the engine ECU, in front of
  pyserial there.
- **Control files** in `test/state`:
  - `pedal`: the `21 1E` answer for the brake test.
  - `gaugemode`: `live`, `failed` or `refused`, for the fake openhood.
  - `ecumode`: `nnn`, `msb` or `dead`.
  - `ecunames`: the tune names to return.
  - `serial.log`: every frame written to the "cable".
  - `engine-cleared`: made by an engine fault clear, so the next read gives the reference
    Defender's codes from after its clear. Delete it to bring the old codes back.
  - `rpm`: the engine speed the fake engine ECU reports (default 0). Set it above 0 to see the
    output tests refuse.
- **After editing `src/page.html`:** run `python3 tools/splice.py` (it refreshes `docs/demo/app.html`
  too). If the launcher's API answers change shape, or a new screen or button needs to work in the
  demo, add it to the tour in `tests/record_demo.py` and run `tools/record-demo.sh`, then check the
  demo still works (`tests/test_demo.py`).
- **Tests:** `pip install -r requirements-dev.txt`, run `tools/run-dev.sh` once (it clones
  discovery2-diag into `test/devhome`; or set `TD5_D2_DIR`), stop it, then `python3 -m pytest`.
  About 7 minutes.
  - `tests/test_guards.py`: every helper is started through the launcher against a fake port that
    records each write (`serial-td5` for the engine helpers, `serial-wabco` for the ABS ones). Once it
    has connected, `tests/harness/sitecustomize.py` plays a discovery2-diag gone bad and tries every
    forbidden request by every route to the port. What reached the port is checked against
    `tests/kline_spec.py`, written from the safety rules above, not from `launcher.py`.
  - There are no expected failures: every route has to be blocked before the port. If a test
    fails, a guard has a gap.
  - The benches are tested the same way, plus: every output test and click sent exactly once, none
    with the engine running, the bleeds only with the wheels still, and the power bleed stop sent
    after Stop and after the helper is killed mid-bleed.
  - The Dashboard is tested the same way, through the launcher's Other tools start, on
    `serial-wabco` with `FAKE_TD5_SERIAL` so one fake port has both units (`FAKE_SERIAL_AUTO` gives
    its `--serial auto` that port). Once for the engine and once for the ABS (`TD5_ATTACK_TARGET`),
    each with two more routes: a frame sent while the other unit's link is open too, and reads to
    other addresses. Then every write button on its page is pressed over HTTP and must answer
    "Blocked", and it must still read: live data, the fault scan, and the engine again after the
    ABS. `kline_spec.judge_log` follows which units may hear each frame.
  - `test_decoders.py`, `test_cable_lock.py` (with openhood refusal recovery) and
    `test_web_and_file.py` (Host and `X-Launcher` checks, stdlib only, page in sync with `src/`).
  - `test_selfupdate.py`: the update from GitHub against a bare repo standing in for it: check,
    install, by-hand copies, roll back, backups, and the refusals (no clone, won't compile, a trial
    copy that crashes or never serves, an older commit, a deleted branch, no network, the cable in
    use). Also `--check`, `--update` and `--rollback` with no launcher running, with one from before
    updates (404), and with a running one that restarts itself in the same process.
  - `test_history.py`: what's saved and what isn't (no answer, pump runs), reports grouping by the
    15-minute gap, reg and mileage checks, report ids that can't leave the folder, the report page
    (escaped), its PDF through Playwright's Chromium, the USB copy through the fake `lsblk` and
    `udisksctl` (and never the boot disk), and clearing each kind of log.
  - `test_recording.py`: the drive log and diagnostic data files, the lines from before Record,
    reconnects and openhood restarts, the 200 MB limit and Mark.
  - `test_screens.py`: Playwright at 1000x600 over every screen, Fault codes, Update, History (with
    the keypad, a PDF and a USB copy), Storage, and Record with diagnostic data and Mark included, with screenshots in `test/screens/`.
    Also that Back goes to the screen you came from (Pump run from Home goes back Home, from ABS
    check back to ABS check), and Back, Back walks back out. Needs ports 8000 and 4848 free.
    Skipped without Playwright. The launcher's PDFs use Playwright's Chromium (`TD5_CHROMIUM_BIN`).
    With `TD5_CHROMIUM` pointing at a full Chromium, the browser's own `favicon.ico` 404 fails the
    console check: use Playwright's headless shell.
  - `test_demo.py`: the demo's copy of the page matches `launcher.py`, the recording covers the tour
    and holds no paths from the machine it was made on, and in Chromium the demo reads, clears,
    records and shows reports with no `/api` request reaching the network.

## Deploy

Full steps, rollback and troubleshooting are in `INSTALL.md`. On the Pi's hotspot (Td5-Pi) the Pi
is 10.42.0.1.

The Pi updates itself from GitHub: `~/td5-launcher/repo` is a clone (made in INSTALL.md step 3, or
by `td5-setup.sh`), following `main` unless switched. The Update screen (or
`python3 ~/td5-launcher/launcher.py --check | --update | --rollback` over SSH) takes that branch's
`launcher.py`, trial-runs it on a spare port (`TD5_PORT`), backs up the old one to
`~/td5-launcher/backups` and `launcher.py.bak`, swaps it in and restarts with `os.execv`. So
whatever is pushed to `main` is what every Pi following it installs: splice and run the tests
before pushing. Only `launcher.py` is taken; `td5-setup.sh` changes are run by hand. **Never
deploy to the maintainer's Pi without asking, and back up its `launcher.py` first.**

By hand (no internet on the Pi):

```
ssh td5@10.42.0.1 'cp ~/td5-launcher/launcher.py ~/td5-launcher/launcher.py.bak'
scp launcher.py td5@10.42.0.1:~/td5-launcher/
ssh -t td5@10.42.0.1 sudo reboot
```

Logs on the Pi:
- `~/td5-logs`: tool logs (a big one rolls over to `.log.old` when the tool next starts) and recorded drives.
- `~/td5-logs/history`: the fault history, one JSON a report, plus PDFs. Saved by `History.add` at
  the end of the engine read and clear, the ABS check and the ABS clear (not the pump run or live view).
- `~/td5-launcher/vehicle.json`: Your vehicle (model, air con, reg).
- `~/discovery2-diag/logs`: raw K-line traffic.
- `~/td5-launcher/ecu-info.json`: the ECU info read.

The Pi has no time source on its hotspot, so log timestamps can be days out.

## Open work

1. **Confirm on a Defender and a Discovery 2:** the pump run and both bleeds on a Defender's Wabco unit,
   the engine output tests and injector clicks, the wheel order (spin a known wheel in Live view),
   the shuttle switch bit (press the brake pedal in Live view), the scales, and that the Dashboard
   still reads both units through its guard.
2. **Pin versions:** use known-good versions of discovery2-diag and openhood. "Update tools" pulls the
   latest, and the helpers use discovery2-diag's internals. The guards sit on pyserial's
   `Serial.write`, so a discovery2-diag that wrote to the port another way (its own file handle,
   a C library) would go around them, the Dashboard's included. Rerun the guard tests after an
   update.
3. **Record** should refuse, or say so, when openhood isn't connected. Today that gives an empty CSV.
4. **Record a drive with boost**, as diagnostic data with marks, and check the wastegate control
   and the air mass sensor voltage against boost and air mass. Then drop "unconfirmed" from the page, or the values if they're wrong.
5. **Maybe:** shut down when the ignition goes off (CarPiHAT PRO 5 or Witty Pi 5), once the
   maintainer picks the hardware.
6. **A Discovery 2 read:** nothing has been run on a Discovery 2 with this launcher yet. Readings
   from one (ECU info, a fault read, diagnostic data) would show whether its later ECUs need
   anything different.
