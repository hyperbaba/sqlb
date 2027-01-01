#!/bin/sh
# Crash-recovery regression: kill -9 the engine mid-run at random points;
# the other implementation must always open a consistent database and
# consume any hot journal. Both directions:
#   sqlb crashes  -> CPython sqlite3 replays the journal
#   python crashes -> sqlb replays the journal
# Plus the server mode: kill -9 the server mid-run; the next open (CLI,
# server, or python) recovers.
set -e
cd "$(dirname "$0")/.."
[ -x ./sqlb ] || blood build >/dev/null
python3 tests/crash_battery.py ./sqlb
python3 tests/pycrash_battery.py ./sqlb
python3 tests/server_crash_battery.py ./sqlb