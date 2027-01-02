#!/bin/sh
# Build the C ABI shared library and run the C API test against it.
#
# The test exercises the full surface (open/create/insert/select/error
# codes/errmsg/truncation/transactions/close/reopen, plus a python-written
# database in the reverse direction) and needs a C compiler.
set -e
cd "$(dirname "$0")/.."
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

blood build --emit cdylib --emit-header "$WORK/sqlb.h" -o "$WORK/libsqlb.so" >/dev/null

# The fixture the reverse-direction test reads: written by CPython sqlite3.
python3 - "$WORK/capirev.db" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute("CREATE TABLE t2(id INTEGER PRIMARY KEY, s TEXT, f REAL)")
c.executemany("INSERT INTO t2 VALUES (?, ?, ?)",
              [(1, "alpha", 1.5), (2, None, -0.5), (3, "gamma", 123456.789)])
c.execute("CREATE INDEX ix2 ON t2(s)")
c.commit()
c.close()
PY

cc tests/capi_test.c -I"$WORK" -L"$WORK" -lsqlb -o "$WORK/capi_test" \
    -Wl,-rpath,"$WORK"
cd "$WORK"
./capi_test

# The C-API-written database (prepared/bound inserts included) must satisfy
# python: integrity ok, and the exact rows the C test left behind.
python3 - "$WORK/capi_test.db" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "integrity_check"
rows = c.execute("SELECT id, name FROM t ORDER BY id").fetchall()
assert [r[0] for r in rows] == [1, 2, 3, 5, 11, 12, 13], rows
assert rows[0][1] == "dup" and rows[1][1] == "bob", rows
assert rows[2][1] is None and rows[3][1] is None, rows
# the bulk-path rows: fused bind_step, bind_values+step, bind_values+empty-step
assert rows[4][1] == "bulk-one", rows       # SQLB_BIND_TEXT
assert rows[5][1] is None, rows             # SQLB_BIND_NULL
assert rows[6][1] == "130", rows            # SQLB_BIND_INT into a TEXT column (affinity)
c.close()
print("capi db: python cross-check ok")
PY