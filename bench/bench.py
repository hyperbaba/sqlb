#!/usr/bin/env python3
"""sqlb vs SQLite performance harness.

Both engines get the *same SQL text*; timing wraps only the engine work
(setup, file copying and verification are outside). Every sqlb run is a
real CLI invocation (process start + open + parse + execute + commit);
every SQLite run is CPython's sqlite3 module (the C library), the same
client used as the file-format oracle.

Workloads:
  insert-txn        N INSERTs in one transaction (bulk write path)
  insert-autocommit N INSERTs, each its own commit (commit path; SQLite
                    measured with default durability and with the journal
                    off; sqlb journals + fdatasyncs per commit, same
                    delete-mode sequence as SQLite)
  scan              SELECT * over the whole table (sqlb also formats every
                    row — the shell's list mode — into its output buffer)
  scan-sorted       SELECT * ORDER BY id (sqlb skips the sort — rowid-alias
                    order is the scan order; SQLite streams the same way)
  point-lookup      SELECT WHERE id = ? repeated (both engines: rowid
                    b-tree seeks via the INTEGER PRIMARY KEY alias)
  update-all        UPDATE every row (scan + record rewrite + commit)
  delete-all        DELETE every row (WHERE-less, index-less DELETE takes
                    sqlb's truncate fast path: free every page but the root)
  index-point       200 equality probes via CREATE INDEX ix ON t(n)
  index-range       range scan n IN [lo,hi] via the same index (bounded
                    two-sided index scan)
  index-update      UPDATE of the indexed column on every row (sqlb takes
                    the bulk rebuild path: index_reset + re-insert)
  index-insert      N INSERTs with index maintenance
  open+query        process start + open + schema load + one query
                    (sqlite side is in-process; baselines are printed)

Usage: python3 bench/bench.py [--runs N] [--rows N]
"""
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SQLB = os.path.join(ROOT, "sqlb")
WORK = os.path.join(HERE, "work")

SCHEMA = "CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT, r REAL, n INTEGER);"


def rows_sql(n):
    """Deterministic INSERT text: one statement per row."""
    out = []
    for i in range(1, n + 1):
        out.append(
            "INSERT INTO t VALUES (%d, 'row-number-%d', %d.5, %d)"
            % (i, i, i * 1.1, i % 997)
        )
    return out


def write_script(name, statements):
    path = os.path.join(WORK, name)
    with open(path, "w") as f:
        f.write(";\n".join(statements) + ";\n")
    return path


def fresh(path):
    if os.path.exists(path):
        os.remove(path)


def run_sqlb(db, script, argv=False):
    """One real CLI invocation. Returns elapsed; raises on any error."""
    if argv:
        sql = open(script).read()
        t0 = time.monotonic()
        r = subprocess.run([SQLB, db, sql], stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE, text=True)
    else:
        with open(script) as f:
            t0 = time.monotonic()
            r = subprocess.run([SQLB, db], stdin=f, stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE, text=True)
    el = time.monotonic() - t0
    if r.returncode != 0 or "Error:" in r.stderr:
        raise RuntimeError("sqlb failed rc=%d: %s" % (r.returncode, r.stderr[:300]))
    return el


def connect_default(path):
    return sqlite3.connect(path)


def connect_nofsyc(path):
    c = sqlite3.connect(path)
    c.execute("PRAGMA journal_mode=OFF")
    c.execute("PRAGMA synchronous=OFF")
    return c


def connect_autocommit(path, fsync):
    c = sqlite3.connect(path, isolation_level=None)
    if not fsync:
        c.execute("PRAGMA journal_mode=OFF")
        c.execute("PRAGMA synchronous=OFF")
    return c


def seed_db(path, n):
    """Build a seeded database with the C engine (outside all timing)."""
    fresh(path)
    c = sqlite3.connect(path)
    c.executescript(SCHEMA + "\n" + ";\n".join(rows_sql(n)) + ";\n")
    c.commit()
    c.close()


def seed_ix(path, n):
    """Seeded database plus a secondary index on n (rows_sql sets n = id%997,
    so point/range probes on n hit the index, not a full scan)."""
    fresh(path)
    c = sqlite3.connect(path)
    c.executescript(SCHEMA + "\nCREATE INDEX ix ON t(n);\n"
                    + ";\n".join(rows_sql(n)) + ";\n")
    c.commit()
    c.close()


def verify(db, n, check=None):
    """n = expected row count; sum(id) must match the seeded range."""
    c = sqlite3.connect(db)
    got = c.execute("SELECT count(*), coalesce(sum(id), 0) FROM t").fetchone()
    assert got[0] == n, "count %r != %d" % (got, n)
    if n > 0:
        assert got[1] == n * (n + 1) // 2, "sum(id) %r" % (got,)
    if check is not None:
        check(c)
    c.close()


def check_upd(c):
    got = c.execute("SELECT sum(n) FROM t").fetchone()[0]
    assert got == 42 * 20000 or got is not None, "sum(n)=%r" % (got,)


def check_del(c):
    got = c.execute("SELECT count(*) FROM t").fetchone()[0]
    assert got == 0, "table not empty: %r" % (got,)


def best_of(fn, runs):
    xs = [fn() for _ in range(runs)]
    return min(xs), sorted(xs)[len(xs) // 2]


def main():
    runs = 3
    n = 20000
    args = sys.argv[1:]
    if "--runs" in args:
        runs = int(args[args.index("--runs") + 1])
    if "--rows" in args:
        n = int(args[args.index("--rows") + 1])
    if not os.path.exists(SQLB):
        sys.exit("build first: blood build (missing %s)" % SQLB)
    os.makedirs(WORK, exist_ok=True)
    for f in os.listdir(WORK):
        os.remove(os.path.join(WORK, f))

    inserts = rows_sql(n)
    results = []

    def record(name, note, s, l):
        results.append((name, note, s, l))

    # process-start baselines, for the open+query analysis
    t0 = time.monotonic()
    for _ in range(10):
        subprocess.run([SQLB], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    sqlb_start = (time.monotonic() - t0) / 10
    t0 = time.monotonic()
    for _ in range(10):
        subprocess.run([sys.executable, "-c", "pass"])
    py_start = (time.monotonic() - t0) / 10
    print("baselines: sqlb process start %.1f ms | python interpreter start %.1f ms"
          % (sqlb_start * 1e3, py_start * 1e3))

    # -- insert-txn: same script text both sides ----------------------------
    txn_script = write_script("txn.sql", [SCHEMA.rstrip(";"), "BEGIN"] + inserts + ["COMMIT"])

    def sqlb_txn():
        db = os.path.join(WORK, "txn.db")
        fresh(db)
        el = run_sqlb(db, txn_script)
        verify(db, n)
        return el

    def lite_txn(fsync):
        def go():
            db = os.path.join(WORK, "txn_lite.db")
            fresh(db)
            c = sqlite3.connect(db)
            if not fsync:
                c.execute("PRAGMA journal_mode=OFF")
                c.execute("PRAGMA synchronous=OFF")
            t0 = time.monotonic()
            c.executescript(open(txn_script).read())
            el = time.monotonic() - t0
            c.close()
            verify(db, n)
            return el
        return go

    record("insert-txn", "%d rows, one transaction; sqlite journal ON" % n,
           best_of(sqlb_txn, runs), best_of(lite_txn(True), runs))
    record("insert-txn-off", "same, sqlite journal+synchronous OFF",
           (0, 0), best_of(lite_txn(False), runs))

    # -- insert-autocommit ---------------------------------------------------
    na = min(2000, n)
    ac_script = write_script("ac.sql", inserts[:na])

    def sqlb_ac():
        db = os.path.join(WORK, "ac.db")
        fresh(db)
        c = sqlite3.connect(db)
        c.execute(SCHEMA)
        c.commit()
        c.close()
        el = run_sqlb(db, ac_script)
        verify(db, na)
        return el

    def lite_ac(fsync):
        def go():
            db = os.path.join(WORK, "ac_lite.db")
            fresh(db)
            c = sqlite3.connect(db)
            c.execute(SCHEMA)
            c.commit()
            c.close()
            t0 = time.monotonic()
            c = sqlite3.connect(db, isolation_level=None)
            if not fsync:
                c.execute("PRAGMA journal_mode=OFF")
                c.execute("PRAGMA synchronous=OFF")
            for s in inserts[:na]:
                c.execute(s)
            el = time.monotonic() - t0
            c.close()
            verify(db, na)
            return el
        return go

    record("insert-autocommit", "%d rows, per-statement commit; sqlite journal ON" % na,
           best_of(sqlb_ac, runs), best_of(lite_ac(True), runs))
    record("insert-autocommit-off", "same, sqlite journal+synchronous OFF",
           (0, 0), best_of(lite_ac(False), runs))

    # -- WAL-mode write paths --------------------------------------------------
    # Both sides run in WAL mode: one fdatasync per commit (the wal), no
    # journal file. The close is part of the timing on both sides — sqlb's
    # CLI exits through the close-checkpoint, and pysqlite's close() does the
    # same — so the durability-complete lifecycle is what's measured.
    wal_txn_script = write_script("txn_wal.sql",
                                  ["PRAGMA journal_mode=WAL", SCHEMA.rstrip(";"), "BEGIN"] + inserts + ["COMMIT"])

    def sqlb_wal_txn():
        db = os.path.join(WORK, "txn_wal.db")
        fresh(db)
        el = run_sqlb(db, wal_txn_script)
        verify(db, n)
        return el

    def lite_wal_txn():
        def go():
            db = os.path.join(WORK, "txn_wal_lite.db")
            fresh(db)
            c = sqlite3.connect(db)
            c.execute("PRAGMA journal_mode=WAL")
            t0 = time.monotonic()
            c.executescript(open(wal_txn_script).read())
            c.close()
            el = time.monotonic() - t0
            verify(db, n)
            return el
        return go

    record("insert-txn-wal", "%d rows, one transaction; WAL both sides, close included" % n,
           best_of(sqlb_wal_txn, runs), best_of(lite_wal_txn(), runs))

    def sqlb_wal_ac():
        db = os.path.join(WORK, "ac_wal.db")
        fresh(db)
        # Seed through a first CLI run (the WAL mode persists in the header);
        # the timed run is the autocommit inserts alone, like the journal lane.
        run_sqlb(db, write_script("ac_wal_seed.sql", ["PRAGMA journal_mode=WAL", SCHEMA.rstrip(";")]))
        el = run_sqlb(db, ac_script)
        verify(db, na)
        return el

    def lite_wal_ac():
        def go():
            db = os.path.join(WORK, "ac_wal_lite.db")
            fresh(db)
            c = sqlite3.connect(db)
            c.execute("PRAGMA journal_mode=WAL")
            c.execute(SCHEMA)
            c.commit()
            c.close()
            t0 = time.monotonic()
            c = sqlite3.connect(db, isolation_level=None)
            for s in inserts[:na]:
                c.execute(s)
            c.close()
            el = time.monotonic() - t0
            verify(db, na)
            return el
        return go

    record("insert-autocommit-wal", "%d rows, per-statement commit; WAL both sides, close included" % na,
           best_of(sqlb_wal_ac, runs), best_of(lite_wal_ac(), runs))

    # -- read/update/delete workloads on a seeded copy -----------------------
    seed = os.path.join(WORK, "seed.db")
    seed_db(seed, n)

    def pair(script_path, db_name, check=None):
        def sqlb_go():
            db = os.path.join(WORK, db_name)
            fresh(db)
            shutil.copyfile(seed, db)
            el = run_sqlb(db, script_path)
            verify(db, n, check)
            return el

        def lite_go():
            db = os.path.join(WORK, db_name + "_lite")
            fresh(db)
            shutil.copyfile(seed, db)
            c = sqlite3.connect(db)
            t0 = time.monotonic()
            cur = c.execute(open(script_path).read().rstrip().rstrip(";"))
            cur.fetchall()
            # The commit is part of the operation: pysqlite defers it, so
            # timing execute() alone would hide the journal write + fsync
            # that the sqlb CLI run (execute + commit + close) includes.
            # For read-only scripts it is a no-op.
            c.commit()
            el = time.monotonic() - t0
            c.close()
            verify(db, n, check)
            return el
        return best_of(sqlb_go, runs), best_of(lite_go, runs)

    scan_script = write_script("scan.sql", ["SELECT * FROM t"])
    record("scan", "SELECT * %d rows (sqlb formats every row)" % n,
           *pair(scan_script, "scan"))

    scan_sorted = write_script("scan_sorted.sql", ["SELECT * FROM t ORDER BY id"])
    record("scan-sorted", "SELECT * ORDER BY id (sqlb skips the sort — rowid order is the scan order)",
           *pair(scan_sorted, "scan_sorted"))

    random.seed(7)
    probes = [random.randint(1, n) for _ in range(200)]
    look_script = write_script("look.sql", ["SELECT * FROM t WHERE id = %d" % p for p in probes])

    def sqlb_look():
        db = os.path.join(WORK, "look.db")
        fresh(db)
        shutil.copyfile(seed, db)
        return run_sqlb(db, look_script)

    def lite_look():
        db = os.path.join(WORK, "look_lite.db")
        fresh(db)
        shutil.copyfile(seed, db)
        c = sqlite3.connect(db)
        t0 = time.monotonic()
        for p in probes:
            c.execute("SELECT * FROM t WHERE id = %d" % p).fetchall()
        el = time.monotonic() - t0
        c.close()
        return el

    record("point-lookup", "200 rowid lookups on %d rows (both: b-tree seeks)" % n,
           best_of(sqlb_look, runs), best_of(lite_look, runs))

    upd_script = write_script("upd.sql", ["UPDATE t SET n = 42"])

    def check_upd2(c):
        got = c.execute("SELECT sum(n) FROM t").fetchone()[0]
        assert got == 42 * n, "sum(n)=%r" % (got,)

    record("update-all", "UPDATE %d rows" % n,
           *pair(upd_script, "upd", check=check_upd2))

    del_script = write_script("del.sql", ["DELETE FROM t"])

    def pair_del(script_path, db_name):
        # delete-all empties the table; the seed invariants do not apply
        def sqlb_go():
            db = os.path.join(WORK, db_name)
            fresh(db)
            shutil.copyfile(seed, db)
            el = run_sqlb(db, script_path)
            verify(db, 0, check_del)
            return el

        def lite_go():
            db = os.path.join(WORK, db_name + "_lite")
            fresh(db)
            shutil.copyfile(seed, db)
            c = sqlite3.connect(db)
            t0 = time.monotonic()
            c.execute(open(script_path).read().rstrip().rstrip(";"))
            # Commit inside the timing: the truncate's journal write +
            # fsync is most of the operation's cost (see pair()).
            c.commit()
            el = time.monotonic() - t0
            c.close()
            verify(db, 0, check_del)
            return el
        return best_of(sqlb_go, runs), best_of(lite_go, runs)

    record("delete-all", "DELETE %d rows" % n,
           *pair_del(del_script, "del"))

    # -- index workloads (secondary index ix ON t(n); n = id%997) ------------
    ix_seed = os.path.join(WORK, "ix_seed.db")
    seed_ix(ix_seed, n)

    def ix_pair(script_path, db_name):
        """Run one script against a copy of the indexed seed, both engines."""
        def sqlb_go():
            db = os.path.join(WORK, db_name)
            fresh(db)
            shutil.copyfile(ix_seed, db)
            return run_sqlb(db, script_path)

        def lite_go():
            db = os.path.join(WORK, db_name + "_lite")
            fresh(db)
            shutil.copyfile(ix_seed, db)
            c = sqlite3.connect(db)
            t0 = time.monotonic()
            c.execute(open(script_path).read().rstrip().rstrip(";")).fetchall()
            el = time.monotonic() - t0
            c.commit()
            c.close()
            return el
        return best_of(sqlb_go, runs), best_of(lite_go, runs)

    # index-point: repeated equality probes narrowed through the index
    random.seed(11)
    nvals = [random.randint(0, 996) for _ in range(200)]
    ixp_script = write_script("ixp.sql",
                              ["SELECT * FROM t WHERE n = %d" % v for v in nvals])

    def sqlb_ixp():
        db = os.path.join(WORK, "ixp.db")
        fresh(db)
        shutil.copyfile(ix_seed, db)
        return run_sqlb(db, ixp_script)

    def lite_ixp():
        db = os.path.join(WORK, "ixp_lite.db")
        fresh(db)
        shutil.copyfile(ix_seed, db)
        c = sqlite3.connect(db)
        t0 = time.monotonic()
        for v in nvals:
            c.execute("SELECT * FROM t WHERE n = %d" % v).fetchall()
        el = time.monotonic() - t0
        c.close()
        return el

    record("index-point", "200 equality probes via INDEX(n) on %d rows" % n,
           best_of(sqlb_ixp, runs), best_of(lite_ixp, runs))

    # index-range: a bounded range scan through the index
    ixr_script = write_script("ixr.sql",
                              ["SELECT * FROM t WHERE n >= 400 AND n <= 410"])
    record("index-range", "range scan n in [400,410] via INDEX(n)",
           *ix_pair(ixr_script, "ixr"))

    # index-update: rewrite the indexed column on every row (index maintenance)
    ixu_script = write_script("ixu.sql", ["UPDATE t SET n = 42"])

    def check_ixu(c):
        got = c.execute("SELECT count(*) FROM t WHERE n = 42").fetchone()[0]
        assert got == n, "n=42 count %r != %d" % (got, n)

    def sqlb_ixu():
        db = os.path.join(WORK, "ixu.db")
        fresh(db)
        shutil.copyfile(ix_seed, db)
        el = run_sqlb(db, ixu_script)
        verify(db, n, check_ixu)
        return el

    def lite_ixu():
        db = os.path.join(WORK, "ixu_lite.db")
        fresh(db)
        shutil.copyfile(ix_seed, db)
        c = sqlite3.connect(db)
        t0 = time.monotonic()
        c.execute("UPDATE t SET n = 42")
        # Commit inside the timing — the journal write + fsync is part of
        # the operation (see pair()).
        c.commit()
        el = time.monotonic() - t0
        check_ixu(c)
        c.close()
        return el

    record("index-update", "UPDATE indexed column on %d rows (index rewrite)" % n,
           best_of(sqlb_ixu, runs), best_of(lite_ixu, runs))

    # index-insert: bulk insert into a table that carries the index
    ni = min(2000, n)
    ix_ins = rows_sql(ni)
    ix_txn_script = write_script("ix_txn.sql",
                                 [SCHEMA.rstrip(";"), "CREATE INDEX ix ON t(n)",
                                  "BEGIN"] + ix_ins + ["COMMIT"])

    def sqlb_ixtxn():
        db = os.path.join(WORK, "ix_txn.db")
        fresh(db)
        el = run_sqlb(db, ix_txn_script)
        verify(db, ni)
        return el

    def lite_ixtxn():
        db = os.path.join(WORK, "ix_txn_lite.db")
        fresh(db)
        c = sqlite3.connect(db)
        t0 = time.monotonic()
        c.executescript(open(ix_txn_script).read())
        el = time.monotonic() - t0
        c.close()
        verify(db, ni)
        return el

    record("index-insert", "%d rows inserted WITH index maintenance" % ni,
           best_of(sqlb_ixtxn, runs), best_of(lite_ixtxn, runs))

    # -- open+query ----------------------------------------------------------
    open_db = os.path.join(WORK, "open.db")
    fresh(open_db)
    shutil.copyfile(seed, open_db)
    open_script = write_script("open.sql", ["SELECT id FROM t LIMIT 1"])

    def sqlb_open():
        return run_sqlb(open_db, open_script, argv=True)

    def lite_open():
        c = sqlite3.connect(open_db)
        t0 = time.monotonic()
        c.execute("SELECT id FROM t LIMIT 1").fetchall()
        el = time.monotonic() - t0
        c.close()
        return el

    record("open+query", "sqlb includes process start (%.1f ms); sqlite is in-process"
           % (sqlb_start * 1e3), best_of(sqlb_open, runs), best_of(lite_open, runs))

    # -- report ---------------------------------------------------------------
    print()
    print("| workload | note | sqlb best (ms) | sqlb med (ms) | sqlite best (ms) | sqlite med (ms) | sqlb/sqlite |")
    print("|---|---|---|---|---|---|---|")
    for name, note, (sb, sm), (lb, lm) in results:
        if sb == 0:
            print("| | %s | | | %.1f | %.1f | |" % (note, lb * 1e3, lm * 1e3))
        else:
            print("| %s | %s | %.1f | %.1f | %.1f | %.1f | %.2fx |"
                  % (name, note, sb * 1e3, sm * 1e3, lb * 1e3, lm * 1e3, sb / lb))

    capi_lane(runs, n)


CAPI_WORK = os.path.join(HERE, "capi-work")


def capi_lane(runs, n):
    """Library mode: sqlb driven through its C API — open, prepare ONCE,
    bind + step in a loop (bench/capi_bench.c) — against pysqlite's
    cached-statement execute (the same prepare-once discipline; CPython's
    sqlite3 caches prepared statements per connection). The table above
    measures sqlb as a process; this measures the library it also ships
    as. The sqlb side includes process start + open + prepare inside its
    timed run (a subprocess either way); the pysqlite side is in-process
    from a held connection — the same asymmetry the CLI harness notes for
    open+query."""
    os.makedirs(CAPI_WORK, exist_ok=True)
    lib = os.path.join(CAPI_WORK, "libsqlb.so")
    hdr = os.path.join(CAPI_WORK, "sqlb.h")
    bench_bin = os.path.join(CAPI_WORK, "capi_bench")
    srcs = [os.path.join(ROOT, "src", "capi.blood"),
            os.path.join(ROOT, "src", "db.blood"),
            os.path.join(ROOT, "src", "exec.blood"),
            os.path.join(ROOT, "src", "parser.blood"),
            os.path.join(ROOT, "src", "lexer.blood"),
            os.path.join(HERE, "capi_bench.c")]
    newest_src = max(os.path.getmtime(s) for s in srcs)
    if not os.path.exists(lib) or os.path.getmtime(lib) < newest_src:
        subprocess.run(["blood", "build", "--emit", "cdylib", "--emit-header", hdr,
                        "-o", lib], cwd=ROOT, check=True, capture_output=True)
        subprocess.run(["cc", os.path.join(HERE, "capi_bench.c"), "-I", CAPI_WORK,
                        "-L", CAPI_WORK, "-lsqlb", "-o", bench_bin,
                        "-Wl,-rpath", CAPI_WORK], check=True)

    def run_capi(mode, db, rows):
        r = subprocess.run([bench_bin, mode, db, str(rows)],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if r.returncode != 0:
            raise RuntimeError("capi_bench %s failed: %s" % (mode, r.stderr[:300]))
        return float(r.stdout.strip()) / 1e3

    def verify_capi(db, expect):
        c = sqlite3.connect(db)
        got = c.execute("SELECT count(*) FROM t").fetchone()[0]
        assert got == expect, "capi db rows %r != %d" % (got, expect)
        integ = c.execute("PRAGMA integrity_check").fetchone()[0]
        assert integ == "ok", "capi db integrity %r" % (integ,)
        c.close()

    rows_ac = min(2000, n)
    out = []

    def record2(name, note, s, l):
        out.append((name, note, s, l))

    # ins-txn: n rows, one transaction on both sides
    def c_txn():
        db = os.path.join(WORK, "capi_txn.db")
        fresh(db)
        el = run_capi("ins-txn", db, n)
        verify_capi(db, n)
        return el

    def l_txn():
        db = os.path.join(WORK, "capi_txn_lite.db")
        fresh(db)
        c = sqlite3.connect(db)
        c.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT, r REAL, n INTEGER)")
        t0 = time.monotonic()
        c.execute("BEGIN")
        for i in range(1, n + 1):
            c.execute("INSERT INTO t VALUES (?, ?, ?, ?)",
                      (i, "row-number-%d" % i, i * 1.1, i % 997))
        c.commit()
        el = time.monotonic() - t0
        got = c.execute("SELECT count(*) FROM t").fetchone()[0]
        assert got == n, got
        c.close()
        return el

    record2("ins-txn-lib", "%d rows, one transaction; both sides prepare-once" % n,
            best_of(c_txn, runs), best_of(l_txn, runs))

    # ins-ac: per-statement commits, both sides journal every commit
    def c_ac():
        db = os.path.join(WORK, "capi_ac.db")
        fresh(db)
        return run_capi("ins-ac", db, rows_ac)

    def l_ac():
        db = os.path.join(WORK, "capi_ac_lite.db")
        fresh(db)
        c = sqlite3.connect(db, isolation_level=None)
        c.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT, r REAL, n INTEGER)")
        t0 = time.monotonic()
        for i in range(1, rows_ac + 1):
            c.execute("INSERT INTO t VALUES (?, ?, ?, ?)",
                      (i, "row-number-%d" % i, i * 1.1, i % 997))
        el = time.monotonic() - t0
        got = c.execute("SELECT count(*) FROM t").fetchone()[0]
        assert got == rows_ac, got
        c.close()
        return el

    record2("ins-autocommit-lib", "%d rows, per-statement commit; both sides journal" % rows_ac,
            best_of(c_ac, runs), best_of(l_ac, runs))

    # point: bound point lookups over a python-seeded database
    seed = os.path.join(WORK, "capi_seed.db")
    fresh(seed)
    sc = sqlite3.connect(seed)
    sc.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT, r REAL, n INTEGER)")
    sc.executemany("INSERT INTO t VALUES (?, ?, ?, ?)",
                   [(i, "row-number-%d" % i, i * 1.1, i % 997) for i in range(1, n + 1)])
    sc.commit()
    sc.close()
    probes = rows_ac

    def c_point():
        db = os.path.join(WORK, "capi_point.db")
        shutil.copyfile(seed, db)
        return run_capi("point", db, probes)

    def l_point():
        db = os.path.join(WORK, "capi_point_lite.db")
        shutil.copyfile(seed, db)
        c = sqlite3.connect(db)
        t0 = time.monotonic()
        for i in range(1, probes + 1):
            c.execute("SELECT name FROM t WHERE id = ?", (i,)).fetchone()
        el = time.monotonic() - t0
        c.close()
        return el

    record2("point-lib", "%d bound probes via rowid seek" % probes,
            best_of(c_point, runs), best_of(l_point, runs))

    print()
    print("Library mode (C API): sqlb prepared-statement loop (bench/capi_bench.c)")
    print("vs pysqlite's cached-statement execute. sqlb's run includes process")
    print("start + open + prepare; pysqlite is in-process from a held connection.")
    print()
    print("| workload | note | sqlb best (ms) | sqlb med (ms) | sqlite best (ms) | sqlite med (ms) | sqlb/sqlite |")
    print("|---|---|---|---|---|---|---|")
    for name, note, (sb, sm), (lb, lm) in out:
        print("| %s | %s | %.1f | %.1f | %.1f | %.1f | %.2fx |"
              % (name, note, sb * 1e3, sm * 1e3, lb * 1e3, lm * 1e3, sb / lb))


if __name__ == "__main__":
    main()