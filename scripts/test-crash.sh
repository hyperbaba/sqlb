#!/bin/sh
# Crash-recovery regression: kill -9 the engine mid-run at random points;
# the other implementation must always open a consistent database and
# consume any hot journal. Both directions:
#   sqlb crashes  -> CPython sqlite3 replays the journal
#   python crashes -> sqlb replays the journal
set -e
cd "$(dirname "$0")/.."
[ -x ./sqlb ] || blood build >/dev/null
python3 tests/crash_battery.py ./sqlb
python3 tests/pycrash_battery.py ./sqlb