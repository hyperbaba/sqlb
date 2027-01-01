#!/usr/bin/env python3
"""sqlb server-mode lane: the same workloads as bench.py, but sqlb runs as
a long-lived server (`sqlb serve`) and the client holds ONE connection —
no process start per measurement. This is the lane that removes the ~0.5 ms
process floor the CLI table carries (it dominated index-range and
open+query); what remains is round-trip + engine per statement.

Client model (honest, not cherry-picked):
  - every workload sends one statement and waits for its answer, EXCEPT
    the bulk rows (insert-txn, insert-autocommit, point-lookup-pipe,
    index-point-pipe), which pipeline: the client writes the whole batch,
    then reads the answers. Pysqlite cannot pipeline (its "wire" is a
    function call), so batching is sqlb's structural option here — the
    request-response rows show what a naive client pays per statement.

The sqlb side of each run includes what the CLI side includes: a fresh
copy of the seed file and a fresh connection (the server opens the Db per
connection). The pysqlite side is in-process from a held connection — the
same asymmetry the main harness notes for open+query.

Usage: python3 bench/server_bench.py [--runs N] [--rows N]
"""
import os
import random
from collections import deque
import shutil
import socket
import sqlite3
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SQLB = os.path.join(ROOT, "sqlb")
WORK = os.path.join(HERE, "srv-work")
PORT = 18432

SCHEMA = "CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT, r REAL, n INTEGER);"


def rows_sql(n):
    out = []
    for i in range(1, n + 1):
        out.append(
            "INSERT INTO t VALUES (%d, 'row-number-%d', %d.5, %d)"
            % (i, i, i * 1.1, i % 997)
        )
    return out


def fresh(path):
    if os.path.exists(path):
        os.remove(path)
    for suffix in ("-journal", "-wal"):
        p = path + suffix
        if os.path.exists(p):
            os.remove(p)


def seed_db(path, n, ix):
    fresh(path)
    c = sqlite3.connect(path)
    c.executescript(SCHEMA + ("\nCREATE INDEX ix ON t(n);\n" if ix else "")
                    + ";\n".join(rows_sql(n)) + ";\n")
    c.commit()
    c.close()


def verify(db, n):
    c = sqlite3.connect(db)
    got = c.execute("SELECT count(*), coalesce(sum(id), 0) FROM t").fetchone()
    assert got[0] == n, "count %r != %d" % (got, n)
    if n > 0:
        assert got[1] == n * (n + 1) // 2, "sum(id) %r" % (got,)
    integ = c.execute("PRAGMA integrity_check").fetchone()[0]
    assert integ == "ok", "integrity %r" % (integ,)
    c.close()


def best_of(fn, runs):
    xs = [fn() for _ in range(runs)]
    return min(xs), sorted(xs)[len(xs) // 2]


class SqlbConn:
    """The server protocol client: send SQL ending in ';', read the answer
    (ROWS <n> + n lines, OK, CHANGED <n>, or ERR <text>). Reads arrive in
    big chunks and are split in bulk — per-line splitting of a shrinking
    buffer made big answer sets quadratic."""

    def __init__(self, port):
        self.s = socket.create_connection(("127.0.0.1", port), timeout=30)
        self.s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
        self._lines = deque()
        self._raw = b""
        self._eof = False

    def _next_line(self):
        while not self._lines:
            if self._eof:
                if self._raw:
                    line = self._raw
                    self._raw = b""
                    return line.decode()
                raise ConnectionError("server closed mid-answer")
            d = self.s.recv(1 << 20)
            if not d:
                self._eof = True
                continue
            self._raw += d
            parts = self._raw.split(b"\n")
            self._raw = parts.pop()  # the incomplete tail stays
            self._lines.extend(parts)
        return self._lines.popleft().decode()

    def query(self, sql):
        if not sql.rstrip().endswith(";"):
            sql = sql.rstrip() + ";"
        self.s.sendall(sql.encode() + b"\n")
        status = self._next_line()
        if status.startswith("ROWS "):
            n = int(status[5:])
            return ("rows", [self._next_line() for _ in range(n)])
        if status.startswith("CHANGED "):
            return ("changed", int(status[8:]))
        if status == "OK":
            return ("ok", None)
        if status.startswith("ERR "):
            return ("err", status[4:])
        raise ValueError("bad status: %r" % status)

    def send_batch(self, statements):
        """Pipeline: write every statement in one go (the server answers
        each, in order)."""
        blob = "".join(s if s.rstrip().endswith(";") else s.rstrip() + ";\n"
                       for s in statements)
        self.s.sendall(blob.encode())

    def read_answers(self, count):
        """Read `count` answers; returns (rows_seen, changed_sum, errs)."""
        rows_seen = 0
        changed_sum = 0
        errs = 0
        for _ in range(count):
            status = self._next_line()
            if status.startswith("ROWS "):
                n = int(status[5:])
                rows_seen += n
                for _ in range(n):
                    self._next_line()
            elif status.startswith("CHANGED "):
                changed_sum += int(status[8:])
            elif status == "OK":
                pass
            elif status.startswith("ERR "):
                errs += 1
            else:
                raise ValueError("bad status: %r" % status)
        return rows_seen, changed_sum, errs

    def close(self):
        self.s.close()


def start_server(db, port):
    p = subprocess.Popen([SQLB, "serve", db, "--port", str(port)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                         stdin=subprocess.DEVNULL)
    for _ in range(100):
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=1)
            s.close()
            return p
        except OSError:
            if p.poll() is not None:
                sys.exit("server died: %s" % p.stderr.read().decode()[:300])
            time.sleep(0.05)
    sys.exit("server did not come up on port %d" % port)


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
    seed = os.path.join(WORK, "seed.db")
    seed_db(seed, n, False)
    ix_seed = os.path.join(WORK, "ix_seed.db")
    seed_db(ix_seed, n, True)

    # one server for the whole lane; each run takes a fresh connection
    srv_db = os.path.join(WORK, "served.db")
    shutil.copyfile(seed, srv_db)
    server = start_server(srv_db, PORT)

    results = []

    def record(name, note, s, l):
        results.append((name, note, s, l))

    # The server holds one path open per connection (opened at accept), so
    # a per-run reset is: overwrite srv_db's file contents, then connect.
    # (The listener stays; each connection re-opens the file.)
    def reset_served(src_seed):
        fresh(srv_db)
        if src_seed is not None:
            shutil.copyfile(src_seed, srv_db)

    def conn():
        return SqlbConn(PORT)

    # -- index-range: the floor-bound headline row ---------------------------
    ixr = "SELECT * FROM t WHERE n >= 400 AND n <= 410"

    def s_ixr():
        reset_served(ix_seed)
        c = conn()
        t0 = time.monotonic()
        kind, rows = c.query(ixr)
        el = time.monotonic() - t0
        c.close()
        assert kind == "rows" and len(rows) > 0, kind
        return el

    def l_ixr():
        db = os.path.join(WORK, "ixr_lite.db")
        fresh(db)
        shutil.copyfile(ix_seed, db)
        c = sqlite3.connect(db)
        t0 = time.monotonic()
        c.execute(ixr).fetchall()
        el = time.monotonic() - t0
        c.commit()
        c.close()
        return el

    record("index-range", "range scan n in [400,410] via INDEX(n) — one query, one connection",
           best_of(s_ixr, runs), best_of(l_ixr, runs))

    # -- scan: 20k formatted rows over the wire -------------------------------
    scan = "SELECT * FROM t"

    def s_scan():
        reset_served(seed)
        c = conn()
        t0 = time.monotonic()
        kind, rows = c.query(scan)
        el = time.monotonic() - t0
        c.close()
        assert kind == "rows" and len(rows) == n
        return el

    def l_scan():
        db = os.path.join(WORK, "scan_lite.db")
        fresh(db)
        shutil.copyfile(seed, db)
        c = sqlite3.connect(db)
        t0 = time.monotonic()
        c.execute(scan).fetchall()
        el = time.monotonic() - t0
        c.commit()
        c.close()
        return el

    record("scan", "SELECT * %d rows — sqlb formats AND ships every row over TCP" % n,
           best_of(s_scan, runs), best_of(l_scan, runs))

    # -- point-lookup: 200 probes, request-response ----------------------------
    random.seed(7)
    probes = [random.randint(1, n) for _ in range(200)]

    def s_look():
        reset_served(seed)
        c = conn()
        t0 = time.monotonic()
        for p in probes:
            kind, rows = c.query("SELECT * FROM t WHERE id = %d" % p)
            assert kind == "rows"
        el = time.monotonic() - t0
        c.close()
        return el

    def l_look():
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

    record("point-lookup", "200 rowid lookups, one statement per round trip",
           best_of(s_look, runs), best_of(l_look, runs))

    # -- point-lookup, pipelined: the batched-I/O upside -----------------------
    def s_look_pipe():
        reset_served(seed)
        c = conn()
        t0 = time.monotonic()
        c.send_batch(["SELECT * FROM t WHERE id = %d" % p for p in probes])
        rows_seen, _, errs = c.read_answers(200)
        el = time.monotonic() - t0
        c.close()
        assert errs == 0, errs
        return el

    record("point-lookup-pipe", "same 200 probes pipelined: one write, one read burst",
           best_of(s_look_pipe, runs), (0, 0))

    # -- index-point: 200 probes through the index -----------------------------
    random.seed(11)
    nvals = [random.randint(0, 996) for _ in range(200)]

    def s_ixp():
        reset_served(ix_seed)
        c = conn()
        t0 = time.monotonic()
        for v in nvals:
            kind, rows = c.query("SELECT * FROM t WHERE n = %d" % v)
            assert kind == "rows"
        el = time.monotonic() - t0
        c.close()
        return el

    def l_ixp():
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

    record("index-point", "200 equality probes via INDEX(n), request-response",
           best_of(s_ixp, runs), best_of(l_ixp, runs))

    # -- index-point, pipelined --------------------------------------------------
    def s_ixp_pipe():
        reset_served(ix_seed)
        c = conn()
        t0 = time.monotonic()
        c.send_batch(["SELECT * FROM t WHERE n = %d" % v for v in nvals])
        rows_seen, _, errs = c.read_answers(200)
        el = time.monotonic() - t0
        c.close()
        assert errs == 0, errs
        return el

    record("index-point-pipe", "same 200 probes pipelined",
           best_of(s_ixp_pipe, runs), (0, 0))

    # -- insert-txn: pipelined bulk write --------------------------------------
    def s_txn():
        reset_served(None)  # no seed: the server creates a fresh database
        c = conn()
        t0 = time.monotonic()
        c.send_batch([SCHEMA.rstrip(";"), "BEGIN"] + inserts + ["COMMIT"])
        _, _, errs = c.read_answers(len(inserts) + 3)
        el = time.monotonic() - t0
        c.close()
        assert errs == 0, errs
        verify(srv_db, n)
        return el

    def l_txn():
        db = os.path.join(WORK, "txn_lite.db")
        fresh(db)
        c = sqlite3.connect(db)
        t0 = time.monotonic()
        c.executescript(SCHEMA + "\nBEGIN;\n" + ";\n".join(inserts) + ";\nCOMMIT;\n")
        el = time.monotonic() - t0
        c.close()
        verify(db, n)
        return el

    record("insert-txn", "%d rows, one transaction, pipelined" % n,
           best_of(s_txn, runs), best_of(l_txn, runs))

    # -- insert-autocommit: per-statement commits, pipelined writes -------------
    na = min(2000, n)

    def s_ac():
        reset_served(None)  # no seed: python creates the file, then the server
        c = sqlite3.connect(srv_db)
        c.execute(SCHEMA)
        c.commit()
        c.close()
        c = conn()
        t0 = time.monotonic()
        c.send_batch(inserts[:na])
        _, changed, errs = c.read_answers(na)
        el = time.monotonic() - t0
        c.close()
        assert errs == 0 and changed == na, (errs, changed)
        verify(srv_db, na)
        return el

    def l_ac():
        db = os.path.join(WORK, "ac_lite.db")
        fresh(db)
        c = sqlite3.connect(db)
        c.execute(SCHEMA)
        c.commit()
        c.close()
        c = sqlite3.connect(db, isolation_level=None)
        t0 = time.monotonic()
        for s in inserts[:na]:
            c.execute(s)
        el = time.monotonic() - t0
        c.close()
        verify(db, na)
        return el

    record("insert-autocommit", "%d rows, per-statement commit (fsync each), pipelined writes" % na,
           best_of(s_ac, runs), best_of(l_ac, runs))

    # -- update-all --------------------------------------------------------------
    def s_upd():
        reset_served(seed)
        c = conn()
        t0 = time.monotonic()
        kind, v = c.query("UPDATE t SET n = 42")
        el = time.monotonic() - t0
        c.close()
        assert kind == "changed" and v == n, (kind, v)
        return el

    def l_upd():
        db = os.path.join(WORK, "upd_lite.db")
        fresh(db)
        shutil.copyfile(seed, db)
        c = sqlite3.connect(db)
        t0 = time.monotonic()
        c.execute("UPDATE t SET n = 42")
        c.commit()
        el = time.monotonic() - t0
        c.close()
        return el

    record("update-all", "UPDATE %d rows" % n,
           best_of(s_upd, runs), best_of(l_upd, runs))

    # -- delete-all ----------------------------------------------------------------
    def s_del():
        reset_served(seed)
        c = conn()
        t0 = time.monotonic()
        kind, v = c.query("DELETE FROM t")
        el = time.monotonic() - t0
        c.close()
        assert kind == "changed" and v == n, (kind, v)
        return el

    def l_del():
        db = os.path.join(WORK, "del_lite.db")
        fresh(db)
        shutil.copyfile(seed, db)
        c = sqlite3.connect(db)
        t0 = time.monotonic()
        c.execute("DELETE FROM t")
        c.commit()
        el = time.monotonic() - t0
        c.close()
        return el

    record("delete-all", "DELETE %d rows (truncate fast path)" % n,
           best_of(s_del, runs), best_of(l_del, runs))

    # -- index-update -----------------------------------------------------------------
    def check_ixu(db):
        c = sqlite3.connect(db)
        got = c.execute("SELECT count(*) FROM t WHERE n = 42").fetchone()[0]
        c.close()
        assert got == n, got

    def s_ixu():
        reset_served(ix_seed)
        c = conn()
        t0 = time.monotonic()
        kind, v = c.query("UPDATE t SET n = 42")
        el = time.monotonic() - t0
        c.close()
        assert kind == "changed" and v == n, (kind, v)
        check_ixu(srv_db)
        return el

    def l_ixu():
        db = os.path.join(WORK, "ixu_lite.db")
        fresh(db)
        shutil.copyfile(ix_seed, db)
        c = sqlite3.connect(db)
        t0 = time.monotonic()
        c.execute("UPDATE t SET n = 42")
        c.commit()
        el = time.monotonic() - t0
        c.close()
        check_ixu(db)
        return el

    record("index-update", "UPDATE indexed column on %d rows (index rebuild)" % n,
           best_of(s_ixu, runs), best_of(l_ixu, runs))

    # -- index-insert ------------------------------------------------------------------
    ni = min(2000, n)

    def s_ixins():
        reset_served(None)  # no seed: the server creates a fresh database
        c = conn()
        t0 = time.monotonic()
        c.send_batch([SCHEMA.rstrip(";"), "CREATE INDEX ix ON t(n)", "BEGIN"]
                     + inserts[:ni] + ["COMMIT"])
        _, _, errs = c.read_answers(ni + 4)
        el = time.monotonic() - t0
        c.close()
        assert errs == 0, errs
        verify(srv_db, ni)
        return el

    def l_ixins():
        db = os.path.join(WORK, "ixins_lite.db")
        fresh(db)
        c = sqlite3.connect(db)
        t0 = time.monotonic()
        c.executescript(SCHEMA + "\nCREATE INDEX ix ON t(n);\nBEGIN;\n"
                        + ";\n".join(inserts[:ni]) + ";\nCOMMIT;\n")
        el = time.monotonic() - t0
        c.close()
        verify(db, ni)
        return el

    record("index-insert", "%d rows inserted WITH index maintenance, pipelined" % ni,
           best_of(s_ixins, runs), best_of(l_ixins, runs))

    # -- connect+query: the per-connection cost (open+query's server analog) --------
    def s_connect():
        reset_served(seed)
        t0 = time.monotonic()
        c = conn()
        kind, rows = c.query("SELECT id FROM t LIMIT 1")
        el = time.monotonic() - t0
        c.close()
        assert kind == "rows" and len(rows) == 1
        return el

    def l_connect():
        db = os.path.join(WORK, "conn_lite.db")
        fresh(db)
        shutil.copyfile(seed, db)
        t0 = time.monotonic()
        c = sqlite3.connect(db)
        c.execute("SELECT id FROM t LIMIT 1").fetchall()
        el = time.monotonic() - t0
        c.close()
        return el

    record("connect+query", "connect + open + schema + one query (CLI pays process start too)",
           best_of(s_connect, runs), best_of(l_connect, runs))

    # -- report -------------------------------------------------------------------------
    server.kill()
    server.wait()
    print()
    print("Server mode: sqlb serve + one persistent connection vs pysqlite in-process.")
    print("Bulk-write rows pipeline (the client's structural option); the rest are")
    print("one statement per round trip. The sqlb side includes a fresh connection")
    print("(the server opens the Db per connection); pysqlite is in-process.")
    print()
    print("| workload | note | sqlb best (ms) | sqlb med (ms) | sqlite best (ms) | sqlite med (ms) | sqlb/sqlite |")
    print("|---|---|---|---|---|---|---|")
    for name, note, (sb, sm), (lb, lm) in results:
        if lb == 0:
            print("| %s | %s | %.2f | %.2f | | | |" % (name, note, sb * 1e3, sm * 1e3))
        else:
            print("| %s | %s | %.2f | %.2f | %.2f | %.2f | %.2fx |"
                  % (name, note, sb * 1e3, sm * 1e3, lb * 1e3, lm * 1e3, sb / lb))


if __name__ == "__main__":
    main()