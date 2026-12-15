#!/bin/sh
# Record the online demo in docs/demo: drives the launcher against the simulated vehicle in
# test/fakes through every screen and keeps every answer it gives (tests/record_demo.py, about
# 8 minutes). Needs Playwright and discovery2-diag in test/devhome (run tools/run-dev.sh once),
# and ports 8000 and 4848 free. Then commit docs/demo.
set -e
ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"
python3 tools/splice.py
python3 -m pytest -q -p no:cacheprovider tests/record_demo.py "$@"
echo "recorded docs/demo/recording.js"
