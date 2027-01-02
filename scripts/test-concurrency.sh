#!/bin/sh
# Cross-process concurrency regression: the -shm wal-index and the live
# refresh, across process boundaries (sqlb server + python, two sqlb
# servers, passive close under a reader). In-process fcntl locks never
# conflict, so only separate processes can prove the lock lanes.
set -e
cd "$(dirname "$0")/.."
[ -x ./sqlb ] || blood build >/dev/null
python3 tests/concurrency_battery.py ./sqlb