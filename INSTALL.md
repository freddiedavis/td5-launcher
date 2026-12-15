# Installing the Td5 launcher

This sets up a Raspberry Pi for your Defender Td5 or Discovery 2 Td5 from a fresh card, then
covers updating it, rolling back and troubleshooting. Commands run on the Pi unless they say "from
your computer".

When it's done the Pi boots straight into the launcher on its touchscreen, can start openhood or
the discovery2-diag Dashboard on the KKL cable, starts its own Wi-Fi hotspot when it can't find a
network, and shuts down from a button.

## What you need

- A Raspberry Pi with Wi-Fi, and the official 7" DSI touchscreen (800x480).
- A KKL 409.1 USB cable with an FTDI chip, for the vehicle's 16-pin diagnostic socket. The engine
  ECU and the ABS unit share its K-line (pin 7), which is why only one thing may use the cable at
  a time.
- Raspberry Pi OS Trixie 64-bit, with the desktop. The launcher expects labwc, the desktop's default
  Wayland compositor.
- Optional: a momentary push button between GPIO3 (pin 5) and ground (pin 9), for shutting down.
- Another computer for SSH while you set it up. Any with an SSH client will do.

## 1. Flash the card

In Raspberry Pi Imager, pick Raspberry Pi OS (64-bit) with the desktop, then in the OS
customisation settings:

- Hostname `td5-diagnostic` and user `td5`. Nothing in the launcher depends on these names, but
  the examples here use them: change them in the commands if you pick others.
- Your home Wi-Fi, so the first boot is online.
- Your wireless LAN country, and SSH switched on.

Boot it and SSH in. On most home networks the Pi answers to its hostname with `.local` on the end;
if yours doesn't, use the address your router gave it. On the Pi's own hotspot (step 4) it's
always 10.42.0.1.

```bash
ssh td5@td5-diagnostic.local
```

Check you're in the `dialout` group, which owns the cable's serial port. The first user on Pi OS
normally is.

```bash
id -nG | grep -w dialout || sudo usermod -aG dialout "$USER"
```

## 2. Install discovery2-diag

`td5-setup.sh` updates discovery2-diag but doesn't clone it, so clone it first. It runs on the
system Python and needs pyserial from apt (no venv).

```bash
sudo apt install -y git python3-serial
git clone https://github.com/Leijoma/discovery2-diag.git ~/discovery2-diag
```

The launcher's helpers import discovery2-diag's internals, and the setup script and the
**Update tools** button both move it to the latest upstream version. The test suite was last run
against commit `3a6d946` (8 Dec 2026). Pinning a known-good version is on the open work list in
CLAUDE.md.

## 3. Get the launcher

Clone this repo on the Pi, then copy the launcher out of it. The clone is also where updates come
from later (see Updating the launcher).

```bash
mkdir -p ~/td5-launcher
git clone https://github.com/freddiedavis/td5-launcher.git ~/td5-launcher/repo
cp ~/td5-launcher/repo/launcher.py ~/td5-launcher/
```

Only `~/td5-launcher/launcher.py` is needed at run time.

## 4. Run the setup script

On the Pi, as your normal user (not with sudo; it asks for your password when it needs root):

```bash
bash ~/td5-launcher/repo/td5-setup.sh
```

It's safe to run again: each step checks first. It does seven things:

| Step | What it does | Where |
|---|---|---|
| 1. Touch fix | Turns off labwc's mouse emulation for touch, so a swipe scrolls instead of selecting. | `~/.config/labwc/rc.xml` |
| 2. Packages and openhood | Installs git, openssh-client, nodejs, npm and python3-gpiozero, then openhood into your home so the launcher can update it without sudo. openhood needs Node 20 or newer; it warns if yours is older. | `~/.local/bin/openhood` |
| 3. discovery2-diag | Points the clone at Leijoma's repo and resets it to the latest version. Skipped with a warning if `~/discovery2-diag` isn't a git checkout. | `~/discovery2-diag` |
| 4. Screen brightness | A udev rule that lets the `video` group set the backlight, and adds you to that group. Without a backlight the launcher hides its brightness button. | `/etc/udev/rules.d/99-td5-backlight.rules` |
| 5. Shutdown button | A service that powers off when GPIO3 is held to ground for 2 s. Skipped if I2C is on in `/boot/firmware/config.txt`, because I2C uses GPIO3. | `td5-button.service` |
| 6. Fallback hotspot | A NetworkManager hotspot called `Td5-Pi` with a random 12-character password, and a service that starts it if no network turns up within 60 s of boot. Sets the Wi-Fi country to GB if it's unset: run the script with `TD5_WIFI_COUNTRY=DE` (or your country's two letters) in front to pick another. | `td5-hotspot-fallback.service`, `~/td5-launcher/hotspot.txt` |
| 7. Launcher updates | Checks the clone from step 3 can reach GitHub, or makes it if it isn't there. For a private fork it makes a read-only deploy key instead; see Updating the launcher. | `~/td5-launcher/repo` |

The hotspot password is printed at the end, kept in `~/td5-launcher/hotspot.txt` (readable only by
you), and shown on the launcher's **Network and SSH** screen. Running the script again keeps the
same password.

On a Pi 5 the end of the output also covers the clock battery: if it's the official rechargeable
one, add `dtparam=rtc_bbat_vchg=3000000` to `/boot/firmware/config.txt`. On a Pi 5 the button only
shuts down; wake it with the power button. On older Pis the same button wakes it.

## 5. Start the launcher and the kiosk at login

`td5-setup.sh` doesn't do this part. The launcher runs as your user from labwc's autostart file, and
Chromium shows it full screen at a scale of 0.8, which makes the 800x480 screen a 1000x600 page.
The layout is built for exactly that size.

If your Pi already has `~/.config/labwc/autostart`, check it against this rather than replacing it.
If you're starting fresh, this is a working starting point:

```bash
mkdir -p ~/.config/labwc
cat > ~/.config/labwc/autostart <<'EOF'
python3 "$HOME/td5-launcher/launcher.py" &
sh -c 'sleep 3; exec chromium --kiosk --force-device-scale-factor=0.8 --noerrdialogs --disable-infobars --no-first-run http://127.0.0.1:8000/' &
EOF
```

- A user autostart file is used instead of the system one in `/etc/xdg/labwc/autostart`, so the
  desktop panel and wallpaper don't start. For a kiosk that's what you want.
- On some images the browser is `chromium-browser`. Check with `command -v chromium chromium-browser`.
- Keep a copy of the file somewhere, so a rebuilt Pi gets the same thing.

## 6. Reboot and check

```bash
sudo reboot
```

On the Pi's screen:

- The launcher's home screen appears full screen, with no scroll bars.
- With the KKL cable plugged in, the top bar shows **Cable** with a green dot.
- The brightness button is there and changes the screen.
- **Network and SSH** shows the address, the SSH command and the hotspot details.
- Holding the shutdown button for 2 s powers the Pi off.

To check the hotspot, boot it away from your home Wi-Fi. `Td5-Pi` appears about a minute after
boot. Join it from your computer or phone and SSH in:

```bash
ssh td5@10.42.0.1
```

On the hotspot the Pi has no time source, so the clock and log timestamps can be days out until it's
next online.

## 7. First run in the vehicle

First, on Home, open **Your vehicle** and choose your model and whether air con is fitted. Without
air con, the engine ECU always reports the air con fan and clutch drives as faults; with **Not
fitted** chosen, they show in grey and don't count. You can add the reg here too, for the reports.

Then ignition on, engine off, cable in. These only read:

1. **ECU info.** Reads the map and tune names once and keeps them in
   `~/td5-launcher/ecu-info.json`.
2. **Quick check** or **Fault codes**, **Read both.** Both units' faults.
3. **Brake switch test.** Follow the four prompts. Each read waits for a quiet line first, so it's
   not instant.
4. **ABS check.** Can take up to two minutes: the Wabco unit only answers a wake-up after about
   25 to 28 s of quiet on the K-line, and it shares the line with the engine ECU.
5. **Gauges.** Starts openhood after 8 s of quiet, then shows live data.

The writes are the engine fault clear, the engine output tests and injector clicks, and the ABS
clear codes, pump run and bleeds. Each has its own confirm or its own screen, the output tests
refuse with the engine running, and the pump run and bleeds refuse unless all four wheels read
still. README.md lists which have been tried on which model.

## Updating the launcher

The Pi fetches new versions of the launcher from GitHub itself, through the clone in
`~/td5-launcher/repo`. It needs the internet, so do it on home Wi-Fi, not the hotspot.

On the Pi: **Update** at the bottom of Home, **Check GitHub**, then **Install**. Check lists the
changes to the launcher since the one installed. Or over SSH:

```bash
ssh td5@td5-diagnostic.local python3 td5-launcher/launcher.py --update
```

`--check` only looks. Install:

- won't start while the cable is in use (a check, a test, a drive being recorded);
- won't go back to an older version than the one installed (that's what Roll back is for);
- checks the new `launcher.py` compiles, then starts a trial copy on a spare port that has to serve
  the page and its status. If either fails, nothing is changed;
- backs up the old one to `~/td5-launcher/backups` (the last 10) and `launcher.py.bak`, then puts
  the new one in place;
- restarts the launcher, in the same process so the kiosk carries on, and the page reloads. If a
  job took the cable meanwhile, it waits for that to finish first.

**Roll back** on the Update screen, or `--rollback` over SSH, puts back the launcher from before
the last change, the same way. Doing it again undoes the roll back.

Only `launcher.py` comes from GitHub. When `td5-setup.sh` changes, run the copy in the clone:
`bash ~/td5-launcher/repo/td5-setup.sh`.

### Following another branch or a fork

The clone follows `main`. To try a branch before it's merged, point the clone at it, then Check and
Install as usual:

```bash
git -C ~/td5-launcher/repo fetch -q && git -C ~/td5-launcher/repo switch the-branch
```

Switch back with `git -C ~/td5-launcher/repo switch main`. If the branch you were following is
merged and deleted, Check says so. Install won't go back to an older version, so if `main` is
behind the launcher installed, Check says there's nothing newer until it catches up.

To follow your own fork, make the clone from it in step 3, or point the clone at it later with
`git -C ~/td5-launcher/repo remote set-url origin <your fork's address>`. Push only what you've
tested: whatever is on the branch the Pi follows is what it installs. Before pushing, splice and
run the tests (see Develop and test in README.md).

**A private fork** needs a key. Run the setup script with its SSH address, using the host name
`github.com-td5-launcher` so the script's key is used:

```bash
TD5_REPO=git@github.com-td5-launcher:<owner>/<repo>.git bash ~/td5-launcher/repo/td5-setup.sh
```

Step 7 then makes the Pi a key and prints it as one line starting `ssh-ed25519`. On GitHub, open
your repo, then **Settings**, **Deploy keys**, **Add deploy key**. Paste the line, name it after
the Pi, and leave **Allow write access** off. Back on the Pi, press Enter: it checks the key works
and points the clone at the fork. A deploy key opens that one repo and nothing else, read-only.
To take its access away, delete the key on GitHub.

### By hand

With no internet on the Pi, copy a `launcher.py` across from your computer instead. Back up,
copy, reboot:

```bash
ssh td5@10.42.0.1 'cp ~/td5-launcher/launcher.py ~/td5-launcher/launcher.py.bak'
```

```bash
scp launcher.py td5@10.42.0.1:~/td5-launcher/
```

```bash
ssh -t td5@10.42.0.1 sudo reboot
```

The Update screen then calls it a copy put there by hand until the next install from GitHub. If a
launcher won't start at all, so neither Roll back nor `--rollback` can run, put the backup back by
hand:

```bash
ssh td5@10.42.0.1 'cp ~/td5-launcher/launcher.py.bak ~/td5-launcher/launcher.py'
```

```bash
ssh -t td5@10.42.0.1 sudo reboot
```

## Updating discovery2-diag and openhood

**Update tools** on the Update screen stops any running tool, resets discovery2-diag to
the latest upstream version and installs the latest openhood. It needs the internet, so use it on
home Wi-Fi, not the hotspot.

It isn't pinned, and the helpers rely on discovery2-diag's internals. Before updating the Pi, you
can run the tests against the new version on your computer, in a clone of this repo:

```bash
git -C test/devhome/discovery2-diag pull
python3 -m pytest
```

## Troubleshooting

**"No USB cable found."** The launcher looks in `/dev/serial/by-id/` and prefers an FTDI device,
then falls back to `/dev/ttyUSB*`. Check what the Pi sees:

```bash
ls -l /dev/serial/by-id/ /dev/ttyUSB*
```

**Permission denied on the cable.** You're not in `dialout`, or you were added and haven't logged
in again since. See step 1.

**openhood says "last session open".** The Td5 keeps a diagnostic session open until the line has
been quiet for a few seconds, and every refused connect starts that wait again. The launcher
restarts openhood after 15 s of quiet if it's refused twice. If it keeps happening, stop
everything, wait half a minute and try again.

**The ABS check gets no answer.** The Wabco unit needs 25 to 28 s of quiet on the K-line before it
answers. Make sure the Dashboard and openhood are stopped (one job holds the cable at a time), then
run it again.

**Connects are unreliable on Linux.** discovery2-diag recommends setting the FTDI latency timer to
1 ms for better K-line timing. `td5-setup.sh` doesn't set it. To try it until the next reboot:

```bash
echo 1 | sudo tee /sys/bus/usb-serial/devices/ttyUSB0/latency_timer
```

**The brightness button is missing.** The launcher didn't find a backlight in
`/sys/class/backlight`, or you haven't rebooted since setup added you to `video`.

**Swipes select text instead of scrolling.** The touch fix (step 1 of the setup script) needs a
fresh login to take effect. Reboot.

**The shutdown button does nothing.** Check the setup output: it skips the button if I2C is on.
Otherwise:

```bash
journalctl -u td5-button -n 20 --no-pager
```

**The hotspot doesn't appear.** It only starts when there's no other network 60 s after boot. To
start it by hand, or to see why it didn't:

```bash
nmcli connection up td5-hotspot
journalctl -u td5-hotspot-fallback -b --no-pager
```

**The screen is blank or shows a Chromium error.** The launcher probably isn't running. Check it
answers:

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/
```

If that fails, run `python3 ~/td5-launcher/launcher.py` in a terminal to see why. It only listens
on 127.0.0.1, so to see the page from your computer, use an SSH tunnel and open
http://127.0.0.1:8000/ there. Keep it on port 8000: the launcher refuses any other Host header.

```bash
ssh -L 8000:127.0.0.1:8000 td5@10.42.0.1
```

## Logs on the Pi

| Path | What's in it |
|---|---|
| `~/td5-logs` | Each tool's output, and recorded drives (`drive-*.csv`, with `drive-*-diagnostic.txt` when Record was set to diagnostic data). A tool log over 5 MB is moved to `<tool>.log.old` the next time the tool starts. |
| `~/td5-logs/history` | The fault history: a JSON file a report, and its PDF once made. |
| `~/td5-launcher/vehicle.json` | Your vehicle: the model, air con fitted or not, and the reg. |
| `~/discovery2-diag/logs` | Raw K-line traffic from the Dashboard (`--raw-log`). |
| `~/td5-launcher/ecu-info.json` | The last ECU info read. |

History, then **Storage**, shows how much each takes and clears it after a confirm. The tool logs are
emptied rather than deleted, so a tool that's running keeps writing. The Dashboard's raw logs can't
be cleared while it runs, and a drive that's being recorded is kept. A drive's diagnostic data file
is copied and deleted with it.

**Copy to USB** looks for a USB stick (FAT, exFAT, NTFS or ext), never the disk the Pi boots from,
mounts it with `udisksctl` if the desktop hasn't, copies into `td5-reports/` and unmounts it again.
**Save PDF** runs Chromium headless (`chromium` or `chromium-browser`) with a profile of its own, so
the screen's browser isn't disturbed. It takes a few seconds on a Pi.
