# Installing the Td5 launcher

This sets up a Raspberry Pi in the truck from a fresh card, then covers updating it, rolling back
and troubleshooting. Commands run on the Pi unless they say "from the Mac".

When it's done the Pi boots straight into the launcher on its touchscreen, can start openhood or
the discovery2-diag Dashboard on the KKL cable, starts its own Wi-Fi hotspot when it can't find a
network, and shuts down from a button.

## What you need

- A Raspberry Pi with Wi-Fi, and the official 7" DSI touchscreen (800x480).
- A KKL 409.1 cable with an FTDI chip, on the truck's 16-pin diagnostic socket. The engine ECU and
  the ABS unit share its K-line (pin 7), which is why only one thing may use the cable at a time.
- Raspberry Pi OS Trixie 64-bit, with the desktop. The launcher expects labwc, the desktop's default
  Wayland compositor.
- Optional: a momentary push button between GPIO3 (pin 5) and ground (pin 9), for shutting down.
- Another computer for SSH. The examples use a Mac.

## 1. Flash the card

In Raspberry Pi Imager, pick Raspberry Pi OS (64-bit) with the desktop, then in the OS
customisation settings:

- Hostname `td5-diagnostic` and user `td5`. Nothing in the launcher depends on these names, but
  the docs use them.
- Your home Wi-Fi, so the first boot is online.
- Wireless LAN country GB, and SSH switched on.

Boot it and SSH in. The examples below use the Pi's home Wi-Fi address; on the hotspot it's
10.42.0.1.

```bash
ssh td5@10.12.0.24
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

## 3. Copy the launcher across

From the Mac, in this repo:

```bash
ssh td5@10.12.0.24 'mkdir -p ~/td5-launcher'
scp launcher.py td5-setup.sh td5@10.12.0.24:~/td5-launcher/
```

Only `launcher.py` is needed at run time. Everything else in the repo stays on the Mac.

## 4. Run the setup script

On the Pi, as your normal user (not with sudo; it asks for your password when it needs root):

```bash
bash ~/td5-launcher/td5-setup.sh
```

It's safe to run again: each step checks first. It does seven things:

| Step | What it does | Where |
|---|---|---|
| 1. Touch fix | Turns off labwc's mouse emulation for touch, so a swipe scrolls instead of selecting. | `~/.config/labwc/rc.xml` |
| 2. Packages and openhood | Installs git, openssh-client, nodejs, npm and python3-gpiozero, then openhood into your home so the launcher can update it without sudo. openhood needs Node 20 or newer; it warns if yours is older. | `~/.local/bin/openhood` |
| 3. discovery2-diag | Points the clone at Leijoma's repo and resets it to the latest version. Skipped with a warning if `~/discovery2-diag` isn't a git checkout. | `~/discovery2-diag` |
| 4. Screen brightness | A udev rule that lets the `video` group set the backlight, and adds you to that group. Without a backlight the launcher hides its brightness button. | `/etc/udev/rules.d/99-td5-backlight.rules` |
| 5. Shutdown button | A service that powers off when GPIO3 is held to ground for 2 s. Skipped if I2C is on in `/boot/firmware/config.txt`, because I2C uses GPIO3. | `td5-button.service` |
| 6. Fallback hotspot | A NetworkManager hotspot called `Td5-Pi` with a random 12-character password, and a service that starts it if no network turns up within 60 s of boot. Sets the Wi-Fi country to GB if it's unset. | `td5-hotspot-fallback.service`, `~/td5-launcher/hotspot.txt` |
| 7. Launcher updates | A read-only deploy key for the launcher's GitHub repo, GitHub's host keys (from its API, over HTTPS), and a clone of the repo for the launcher to update from. Prints the key and waits while you add it on GitHub; see Updating the launcher. | `~/.ssh/td5_launcher_deploy`, `~/td5-launcher/repo` |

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
- Once it's working, copy the file into this repo, so a rebuilt Pi gets the same thing.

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
boot. Join it from the Mac and SSH in:

```bash
ssh td5@10.42.0.1
```

On the hotspot the Pi has no time source, so the clock and log timestamps can be days out until it's
next online.

## 7. First run on the truck

Ignition on, engine off, cable in. These only read:

1. **ECU info.** Reads the map and tune names once and keeps them in
   `~/td5-launcher/ecu-info.json`.
2. **Brake switch test.** Follow the four prompts. Each read waits for a quiet line first, so it's
   not instant.
3. **ABS check.** Can take up to two minutes: the Wabco unit only answers a wake-up after about
   25 to 28 s of quiet on the K-line, and it shares the line with the engine ECU.
4. **Gauges.** Starts openhood after 8 s of quiet, then shows live data.

**Clear codes** and **Run pump** on the ABS screen are the only writes the launcher can send. Each
has its own confirm screen, and Run pump refuses unless all four wheels read still.

## Updating the launcher

The Pi fetches the launcher from GitHub itself, so after the setup below there's no more `scp`.

### Set it up once

The first launcher that can update itself still goes across by hand, with the setup script that
gives the Pi its key. On home Wi-Fi (the hotspot has no internet), from the Mac:

```bash
ssh td5@10.12.0.24 'cp ~/td5-launcher/launcher.py ~/td5-launcher/launcher.py.bak'
```

```bash
scp launcher.py td5-setup.sh td5@10.12.0.24:~/td5-launcher/
```

Then on the Pi:

```bash
bash ~/td5-launcher/td5-setup.sh
```

Step 7 makes the Pi a key and prints it as one line starting `ssh-ed25519`. On GitHub, open the
td5-launcher repo, then **Settings**, **Deploy keys**, **Add deploy key**. Paste the line, call it
`td5-diagnostic`, and leave **Allow write access** off. Back on the Pi, press Enter: it checks the
key works and clones the repo into `~/td5-launcher/repo`. Then `sudo reboot` to start the new
launcher.

A deploy key opens this one repo and nothing else, read-only, so the Pi can't change anything on
GitHub. To take its access away, delete the key on GitHub.

The clone follows `main`. To follow another branch from the start, run the setup with
`TD5_BRANCH=the-branch bash ~/td5-launcher/td5-setup.sh`.

### Each update

On the Mac, splice, run the tests, then commit and push to the branch the Pi follows:

```bash
python3 tools/splice.py
```

```bash
python3 -m pytest
```

On the Pi, on home Wi-Fi: **Update** at the bottom of Home, **Check GitHub**, then **Install**.
Check lists the commits that changed the launcher since the one installed. Or over SSH:

```bash
ssh td5@10.12.0.24 python3 td5-launcher/launcher.py --update
```

`--check` only looks. Install:

- won't start while the cable is in use (a check, a test, a drive being recorded);
- won't go back to an older commit than the one installed (that's what Roll back is for);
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

### Following another branch

To try a branch before it's merged, point the clone at it, then Check and Install as usual:

```bash
ssh td5@10.12.0.24 'git -C td5-launcher/repo fetch -q && git -C td5-launcher/repo switch the-branch'
```

Switch back with `git -C td5-launcher/repo switch main`. If the branch you were following is
merged and deleted, Check says so. Install won't go back to an older version, so if `main` is
behind the launcher installed, Check says there's nothing newer until it catches up.

### By hand

The old way still works, for example when the Pi has no internet. Back up, copy, reboot:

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
can run the tests against the new version on the Mac:

```bash
git -C test/devhome/discovery2-diag pull
python3 -m pytest
```

## Renaming the Pi from MA / musicassistant

The Pi in the truck was set up as hostname `MA`, user `musicassistant`. There are two ways to move it
to `td5-diagnostic` / `td5`.

**A fresh card (simplest).** Follow this guide on a new card, then copy across anything you want to
keep: `~/td5-logs`, `~/td5-launcher/ecu-info.json`, `~/td5-launcher/vehicle.json` and, to keep the same hotspot password,
`~/td5-launcher/hotspot.txt` (copy it before running the setup script). The old card stays as it is,
so going back is a card swap.

**In place.** Do this at home on Wi-Fi, with the Pi's screen to hand. You can't rename a user while
it's logged in, and the desktop logs `musicassistant` in automatically, so the rename runs from a
temporary admin account.

1. As `musicassistant`, make the temporary account:

   ```bash
   sudo adduser tmpadmin
   sudo usermod -aG sudo tmpadmin
   ```

2. Log out, SSH back in as `tmpadmin`, stop the desktop and rename the user and its group:

   ```bash
   sudo systemctl stop lightdm
   sudo loginctl terminate-user musicassistant
   sudo pkill -u musicassistant
   sudo usermod -l td5 -d /home/td5 -m musicassistant
   sudo groupmod -n td5 musicassistant
   ```

3. Find the settings that still name the old user. Expect the desktop's autologin
   (`/etc/lightdm/lightdm.conf`) and the passwordless sudo rule in `/etc/sudoers.d/`:

   ```bash
   sudo grep -rl musicassistant /etc /home/td5/.config 2>/dev/null
   ```

   Change `musicassistant` to `td5` in each file it lists, with `sudo sed -i 's/musicassistant/td5/g' <file>`.
   After touching anything in `/etc/sudoers.d/`, check it with `sudo visudo -c`.

4. Chromium refuses to open a profile last used under another hostname, which would stop the kiosk.
   Clear its lock, then set the hostname and reboot:

   ```bash
   sudo rm -f /home/td5/.config/chromium/Singleton*
   sudo raspi-config nonint do_hostname td5-diagnostic
   sudo reboot
   ```

5. Check the launcher comes up on the screen, then SSH in as `td5` and remove the temporary account:

   ```bash
   ssh td5@10.12.0.24
   sudo deluser --remove-home tmpadmin
   ```

The setup script, the services it installed and the launcher all work out the user and home directory
when they run, so nothing else needs changing.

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
on 127.0.0.1, so to see the page from the Mac, use an SSH tunnel and open http://127.0.0.1:8000/
there. Keep it on port 8000: the launcher refuses any other Host header.

```bash
ssh -L 8000:127.0.0.1:8000 td5@10.42.0.1
```

## Logs on the Pi

| Path | What's in it |
|---|---|
| `~/td5-logs` | Each tool's output, and recorded drives (`drive-*.csv`, with `drive-*-diagnostic.txt` when Record was set to diagnostic data). A tool log over 5 MB is moved to `<tool>.log.old` the next time the tool starts. |
| `~/td5-logs/history` | The fault history: a JSON file a report, and its PDF once made. |
| `~/td5-launcher/vehicle.json` | The reg typed on the History screen. |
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
