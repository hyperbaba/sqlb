#!/usr/bin/env python3
"""Crash battery: kill -9 sqlb at random points; python must always find a
consistent database (integrity ok), and any leftover journal/wal must be one
python can consume (it disappears after the python open)."""
import subprocess, time, random, os, sqlite3, sys

import tempfile
SQLB = sys.argv[1] if len(sys.argv) > 1 else "./sqlb"
DB = os.path.join(tempfile.mkdtemp(prefix="sqlb-crash"), "crashb.db")

def make_script(kind):
    wal = kind.startswith("wal-")
    base = kind[4:] if wal else kind
    prefix = "PRAGMA journal_mode=WAL;\n" if wal else ""
    if base == "autocommit":
        # 2000 separate transactions — 2000 commit windows
        lines = ["CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT);"]
        lines += [f"INSERT INTO t VALUES ({i}, 'row-{i}');" for i in range(2000)]
        return prefix + "\n".join(lines) + "\n"
    if base == "txn":
        # 200 transactions of 100 inserts — fat commit windows
        lines = ["CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT);"]
        for b in range(200):
            lines.append("BEGIN;")
            lines += [f"INSERT INTO t VALUES ({b*100+i}, 'row-{b*100+i}');" for i in range(100)]
            lines.append("COMMIT;")
        return prefix + "\n".join(lines) + "\n"
    # huge: one giant transaction — the whole commit is the window
    lines = ["CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT);", "BEGIN;"]
    lines += [f"INSERT INTO t VALUES ({i}, 'row-{i}');" for i in range(20000)]
    lines.append("COMMIT;")
    return prefix + "\n".join(lines) + "\n"

def trial(kind, seed):
    random.seed(seed)
    for f in (DB, DB + "-journal", DB + "-wal", DB + "-shm"):
        if os.path.exists(f):
            os.remove(f)
    wal = kind.startswith("wal-")
    leftover = DB + ("-wal" if wal else "-journal")
    script = make_script(kind)
    with open(DB + ".sql", "w") as f:
        f.write(script)
    with open(DB + ".sql") as fs:
        p = subprocess.Popen([SQLB, DB], stdin=fs,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # kill at a random point of the run
        time.sleep(random.uniform(0.002, 0.25))
        p.kill()
        p.wait()
    j_before = os.path.exists(leftover)
    c = sqlite3.connect(DB)
    try:
        rows = c.execute("SELECT count(*) FROM t").fetchone()[0]
        has_table = True
    except sqlite3.OperationalError:
        # killed before the CREATE TABLE commit — an empty file is valid
        rows = 0
        has_table = False
    integ = c.execute("PRAGMA integrity_check").fetchone()[0]
    c.close()
    j_after = os.path.exists(leftover)
    ok = integ == "ok"
    # a journal/wal that survived the kill must be consumed by the python
    # open+close (replayed or discarded — either way it is gone afterwards)
    if j_before:
        ok = ok and not j_after
    # row count sanity: multiples of the transaction size for txn/huge kinds
    if has_table and kind.endswith("txn") and rows % 100 != 0:
        ok = False
    if has_table and kind.endswith("huge") and rows % 20000 != 0:
        ok = False
    return ok, rows, j_before, j_after, integ

fails = 0
seen_journal = 0
for kind in ("autocommit", "txn", "huge", "wal-autocommit", "wal-txn", "wal-huge"):
    for seed in range(6):
        ok, rows, jb, ja, integ = trial(kind, seed * 977 + hash(kind) % 1000)
        if jb:
            seen_journal += 1
        status = "ok " if ok else "FAIL"
        if not ok or jb or seed == 0:
            print(f"{status} {kind:15s} seed={seed}: rows={rows} leftover_before={jb} after={ja} integrity={integ}")
        if not ok:
            fails += 1
print(f"crash battery: {fails} failures, {seen_journal} trials left a hot journal/wal for python")
sys.exit(1 if fails else 0)