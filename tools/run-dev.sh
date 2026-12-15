#!/bin/sh
# Run the launcher on a dev machine with fake system tools, a fake openhood and a simulated
# Wabco ABS unit and Td5 engine ECU built from the reference Defender's real answers. Never use this on the Pi.
#   tools/run-dev.sh [normal|refuse|moving|wiggle|silent]     then open http://127.0.0.1:8000/
set -e
ROOT=$(cd "$(dirname "$0")/.." && pwd)
DEV="$ROOT/test/devhome"
mkdir -p "$DEV/td5-launcher" "$DEV/td5-logs" "$DEV/.local/bin" "$ROOT/test/state" "$ROOT/test/bl/10-0045"
echo 255 > "$ROOT/test/bl/10-0045/max_brightness"; [ -f "$ROOT/test/bl/10-0045/brightness" ] || echo 255 > "$ROOT/test/bl/10-0045/brightness"
[ -f "$ROOT/test/state/pedal" ] || echo "03 A2" > "$ROOT/test/state/pedal"
ln -sf "$ROOT/test/fakes/bin/openhood" "$DEV/.local/bin/openhood"
if [ ! -d "$DEV/discovery2-diag" ]; then
  git clone https://github.com/Leijoma/discovery2-diag.git "$DEV/discovery2-diag"
fi
# the simulated K-line + ABS unit stands in for pyserial inside the dev copy of discovery2-diag
rm -rf "$DEV/discovery2-diag/src/serial"
cp -r "$ROOT/test/fakes/serial-wabco/serial" "$DEV/discovery2-diag/src/"
export FAKE_WABCO_MODE="${1:-normal}" FAKE_WABCO_STATE="$ROOT/test/state/wabco.json"
export FAKE_SERIAL_LOG="$ROOT/test/state/serial.log" TD5_TEST_STATE="$ROOT/test/state"
export FAKE_TD5_SERIAL="$ROOT/test/fakes/serial-td5/serial/__init__.py"   # the engine ECU on the same line
export TD5_CABLE=/dev/null TD5_BACKLIGHT_GLOB="$ROOT/test/bl/*" HOME="$DEV"
export PATH="$ROOT/test/fakes/bin:$PATH"
cd "$ROOT"
exec python3 launcher.py
