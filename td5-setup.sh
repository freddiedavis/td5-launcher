#!/bin/bash
# td5-launcher setup. Copyright (C) 2026 freddiedavis and contributors.
# SPDX-License-Identifier: GPL-3.0-or-later. No warranty: see LICENSE.
# Td5 Pi setup, for the launcher in ~/td5-launcher. Run as your normal user (not with sudo);
# it asks for your password where it needs root. Safe to run again: each step checks first.
#
#  1. Touch fix (labwc mouse emulation off), so swipes scroll.
#  2. openhood installed for your user, so the launcher can update it without sudo.
#  3. discovery2-diag pointed at the original repo (Leijoma) and updated.
#  4. Screen brightness writable by the video group, for the launcher's Screen button.
#  5. Shutdown button: hold a button between GPIO3 (pin 5) and ground (pin 9) for 2 s.
#  6. Fallback Wi-Fi hotspot "Td5-Pi" when no network turns up within a minute of boot.
#  7. Launcher updates from GitHub: a clone in ~/td5-launcher/repo, over HTTPS from the public repo.
#     TD5_REPO and TD5_BRANCH change the repo and the branch the clone first follows; a clone that's
#     there already keeps its own address. For a private fork, set TD5_REPO to
#     git@github.com-td5-launcher:<owner>/<repo>.git and the script makes a read-only deploy key.
#
# TD5_WIFI_COUNTRY sets the Wi-Fi country (two letters, e.g. GB, DE, AU) if it isn't set already:
# the hotspot needs one.
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then
  echo "Run this as your normal user, not with sudo." >&2
  exit 1
fi

ME=$(id -un)
L="$HOME/td5-launcher"
D2="$HOME/discovery2-diag"
CFG=/boot/firmware/config.txt
MODEL=$(tr -d '\0' < /proc/device-tree/model 2>/dev/null || echo "unknown")
PI5=no
case "$MODEL" in *"Pi 5"*) PI5=yes ;; esac

step() { printf '\n== %s\n' "$*"; }
note() { printf '   %s\n' "$*"; }

[ -f "$L/launcher.py" ] || { echo "Put launcher.py in $L first." >&2; exit 1; }
echo "Pi model: $MODEL"
sudo -v

step "1. Touch fix"
RC="$HOME/.config/labwc/rc.xml"
mkdir -p "$(dirname "$RC")"
[ -f "$RC" ] || cp /etc/xdg/labwc/rc.xml "$RC"
sed -i 's/mouseEmulation="yes"/mouseEmulation="no"/' "$RC"
note "touch devices with mouse emulation off: $(grep -c 'mouseEmulation="no"' "$RC" || true)"

step "2. Packages and openhood"
if ! sudo apt-get install -y -qq git openssh-client nodejs npm python3-gpiozero >/dev/null; then
  sudo apt-get update -qq
  sudo apt-get install -y -qq git openssh-client nodejs npm python3-gpiozero >/dev/null
fi
NODE_MAJOR=$(node -v | sed 's/^v\([0-9]*\).*/\1/')
if [ "$NODE_MAJOR" -lt 20 ]; then
  note "WARNING: Node.js $(node -v) is too old for openhood (needs 20 or newer)."
fi
if ! npm install -g --prefix "$HOME/.local" --no-fund --no-audit --loglevel=error openhood@latest; then
  note "WARNING: openhood didn't install. Check the Pi is online, then run this script again."
elif "$HOME/.local/bin/openhood" profiles >/dev/null 2>&1; then
  note "openhood is installed in ~/.local/bin"
else
  note "WARNING: openhood installed but didn't run. Paste the output of: ~/.local/bin/openhood profiles"
fi

step "3. discovery2-diag from the original repo"
if [ -d "$D2/.git" ]; then
  git -C "$D2" remote set-url origin https://github.com/Leijoma/discovery2-diag.git
  if git -C "$D2" fetch -q origin && git -C "$D2" remote set-head origin --auto >/dev/null \
     && git -C "$D2" reset -q --hard origin/HEAD; then
    note "now at $(git -C "$D2" log -1 --format='%h, %cd' --date=format:'%d %b %Y')"
  else
    note "WARNING: couldn't update discovery2-diag. Check the Pi is online, then run this again."
  fi
else
  note "WARNING: $D2 isn't a git checkout, skipped"
fi

step "4. Screen brightness"
sudo tee /etc/udev/rules.d/99-td5-backlight.rules >/dev/null <<'EOF'
# Let the video group set the screen brightness (used by the Td5 launcher's Screen button).
SUBSYSTEM=="backlight", ACTION=="add", RUN+="/bin/chgrp video /sys%p/brightness", RUN+="/bin/chmod g+w /sys%p/brightness"
EOF
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=backlight --action=add
id -nG "$ME" | grep -qw video || { sudo usermod -aG video "$ME"; note "added $ME to the video group"; }
if compgen -G "/sys/class/backlight/*" >/dev/null; then
  note "backlight: $(ls /sys/class/backlight | tr '\n' ' ')"
else
  note "no adjustable backlight found, so the launcher will hide its Screen button"
fi

step "5. Shutdown button (GPIO3)"
if grep -Eq '^[[:space:]]*dtparam=i2c_arm=on' "$CFG" 2>/dev/null; then
  note "SKIPPED: I2C is switched on in $CFG and uses GPIO3. Turn it off, or wire the button to another pin."
else
  sudo tee /usr/local/bin/td5-button.py >/dev/null <<'EOF'
#!/usr/bin/env python3
"""Hold a button between GPIO3 (pin 5) and ground (pin 9) for 2 seconds to shut the Pi down."""
import subprocess
from signal import pause

from gpiozero import Button

button = Button(3, hold_time=2)
button.when_held = lambda: subprocess.run(["systemctl", "poweroff"])
pause()
EOF
  sudo chmod 755 /usr/local/bin/td5-button.py
  sudo tee /etc/systemd/system/td5-button.service >/dev/null <<'EOF'
[Unit]
Description=Td5 Pi shutdown button on GPIO3

[Service]
ExecStart=/usr/bin/python3 /usr/local/bin/td5-button.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable --now td5-button >/dev/null 2>&1 || true
  sleep 2
  if systemctl is-active --quiet td5-button; then
    note "running: hold the button for 2 seconds to shut down"
  else
    note "WARNING: the button service didn't start. Paste: journalctl -u td5-button -n 20 --no-pager"
  fi
fi

step "6. Fallback hotspot"
WIFI_DEV=$(nmcli -t -f DEVICE,TYPE device 2>/dev/null | awk -F: '$2=="wifi"{print $1; exit}' || true)
if ! command -v nmcli >/dev/null || [ -z "$WIFI_DEV" ]; then
  note "SKIPPED: no NetworkManager Wi-Fi device found"
else
  if [ -z "$(sudo raspi-config nonint get_wifi_country 2>/dev/null || true)" ]; then
    COUNTRY=${TD5_WIFI_COUNTRY:-GB}
    sudo raspi-config nonint do_wifi_country "$COUNTRY"
    note "Wi-Fi country set to $COUNTRY (needed for a hotspot). Set TD5_WIFI_COUNTRY to change it."
  fi
  SSID="Td5-Pi"
  PASS=""
  [ -f "$L/hotspot.txt" ] && PASS=$(sed -n 's/^PASSWORD=//p' "$L/hotspot.txt")
  if [ -z "$PASS" ]; then
    PASS=$(python3 -c 'import secrets, string; a = string.ascii_letters + string.digits; print("".join(secrets.choice(a) for _ in range(12)))')
  fi
  sudo nmcli connection delete td5-hotspot >/dev/null 2>&1 || true
  if ! sudo nmcli connection add type wifi ifname "$WIFI_DEV" con-name td5-hotspot autoconnect no \
      ssid "$SSID" 802-11-wireless.mode ap 802-11-wireless.band bg ipv4.method shared \
      wifi-sec.key-mgmt wpa-psk wifi-sec.proto rsn wifi-sec.pairwise ccmp wifi-sec.group ccmp \
      wifi-sec.psk "$PASS" >/dev/null; then
    echo "Couldn't create the hotspot connection: see the error above." >&2
    exit 1
  fi
  ( umask 077; printf 'SSID=%s\nPASSWORD=%s\n' "$SSID" "$PASS" > "$L/hotspot.txt" )

  sudo tee /usr/local/bin/td5-hotspot-fallback >/dev/null <<'EOF'
#!/bin/sh
# At boot: if no network connection turns up within 60 seconds, start the td5-hotspot.
i=0
while [ "$i" -lt 30 ]; do
  case "$(nmcli -t -f STATE general 2>/dev/null)" in connected*) exit 0 ;; esac
  sleep 2
  i=$((i + 1))
done
exec nmcli connection up td5-hotspot
EOF
  sudo chmod 755 /usr/local/bin/td5-hotspot-fallback
  sudo tee /etc/systemd/system/td5-hotspot-fallback.service >/dev/null <<'EOF'
[Unit]
Description=Start the Td5 hotspot when no network turns up at boot
After=NetworkManager.service
Wants=NetworkManager.service

[Service]
ExecStart=/usr/local/bin/td5-hotspot-fallback

[Install]
WantedBy=multi-user.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable td5-hotspot-fallback >/dev/null 2>&1 || true
  note "hotspot $SSID ready on $WIFI_DEV (starts by itself only when there's no network)"
fi

step "7. Launcher updates from GitHub"
REPO="$L/repo"
REPO_URL=${TD5_REPO:-https://github.com/freddiedavis/td5-launcher.git}
BRANCH=${TD5_BRANCH:-main}
KEY="$HOME/.ssh/td5_launcher_deploy"
UPDATES="not set up (see step 7)"
rgit() { GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=15" git "$@"; }
reach() { rgit ls-remote "$REPO_URL" HEAD >/dev/null 2>&1; }
if [ -z "${TD5_REPO:-}" ] && [ -d "$REPO/.git" ]; then
  # A clone made already (by hand, or by an earlier run) keeps the address it was made from.
  REPO_URL=$(git -C "$REPO" remote get-url origin 2>/dev/null || echo "$REPO_URL")
fi
REACHED=no
case "$REPO_URL" in
  git@*|ssh://*)
    # A private fork: a read-only deploy key, added to the repo by hand.
    install -d -m 700 "$HOME/.ssh"
    if [ ! -f "$KEY" ]; then
      ssh-keygen -q -t ed25519 -N "" -C "td5-launcher updates, $(hostname)" -f "$KEY"
      note "made a deploy key: $KEY"
    fi
    if ! grep -qx 'Host github.com-td5-launcher' "$HOME/.ssh/config" 2>/dev/null; then
      printf '\n# Td5 launcher updates: a read-only deploy key for its GitHub repo\nHost github.com-td5-launcher\n  HostName github.com\n  User git\n  IdentityFile %s\n  IdentitiesOnly yes\n' \
        "$KEY" >> "$HOME/.ssh/config"
      chmod 600 "$HOME/.ssh/config"
      note "added github.com-td5-launcher to ~/.ssh/config (use it as the host in TD5_REPO)"
    fi
    if ! ssh-keygen -F github.com -f "$HOME/.ssh/known_hosts" >/dev/null 2>&1; then
      # GitHub's host keys from its API over HTTPS, rather than trusting whatever answers first.
      if GH_KEYS=$(python3 -c 'import json, urllib.request
meta = json.load(urllib.request.urlopen("https://api.github.com/meta", timeout=20))
print("\n".join("github.com " + k for k in meta["ssh_keys"]))' 2>/dev/null) && [ -n "$GH_KEYS" ]; then
        printf '%s\n' "$GH_KEYS" >> "$HOME/.ssh/known_hosts"
        note "added GitHub's host keys to ~/.ssh/known_hosts"
      fi
    fi
    if ! ssh-keygen -F github.com -f "$HOME/.ssh/known_hosts" >/dev/null 2>&1; then
      note "WARNING: couldn't get GitHub's host keys. Check the Pi is online (home Wi-Fi, not the"
      note "hotspot), then run this again."
    elif reach; then
      REACHED=yes
    else
      note "GitHub doesn't know this Pi's key yet. Add it to your repo, read-only:"
      note "  github.com, your repo, Settings, Deploy keys, Add deploy key."
      note "  Title: $(hostname). Leave \"Allow write access\" off. The key is this one line:"
      echo
      cat "$KEY.pub"
      echo
      while [ -t 0 ]; do
        read -r -p "   Press Enter once it's added, or type s and Enter to skip: " ANS || break
        [ "$ANS" = s ] && break
        if reach; then REACHED=yes; break; fi
        note "still no access. Check the key went on the right repo, then try again."
      done
    fi
    ;;
  *)
    if reach; then
      REACHED=yes
    else
      note "WARNING: couldn't reach $REPO_URL. Check the Pi is online (home Wi-Fi, not the"
      note "hotspot), then run this again. For a private fork, set TD5_REPO to its SSH address."
    fi
    ;;
esac
if [ "$REACHED" = yes ]; then
  if [ -d "$REPO/.git" ]; then
    git -C "$REPO" remote set-url origin "$REPO_URL"
    UPDATES="ready, following $(git -C "$REPO" rev-parse --abbrev-ref HEAD)"
  elif rgit clone -q --branch "$BRANCH" "$REPO_URL" "$REPO"; then
    UPDATES="ready, following $BRANCH"
  else
    note "WARNING: the clone failed: see the error above."
  fi
  note "updates: $UPDATES"
else
  note "SKIPPED: no access to the repo yet. Run this script again once it can be reached."
fi

step "Done"
note "Hotspot:   Td5-Pi, password ${PASS:-not set up}"
note "SSH there: ssh $ME@10.42.0.1"
note "Button:    GPIO3 is pin 5, ground is pin 9 (pin 6 is often used by the screen's power)"
note "Updates:   $UPDATES"
case "$UPDATES" in ready*)
  note "           Update on the Home screen, or over SSH: python3 ~/td5-launcher/launcher.py --update" ;;
esac
if [ "$PI5" = yes ]; then
  note "Clock:     a Pi 5 keeps time with the RTC battery on its BAT connector. If it's the"
  note "           rechargeable official one, add dtparam=rtc_bbat_vchg=3000000 to $CFG"
  note "Wake:      on a Pi 5 the GPIO3 button only shuts down; wake it with the power button"
else
  note "Clock:     no built-in clock, so offline the time starts from the last shutdown."
  note "           It corrects itself next time the Pi is online."
  note "Wake:      the same button wakes the Pi after a shutdown"
fi
echo
echo "Now run: sudo reboot"
