#!/usr/bin/env python3
"""Concurrency battery: the -shm wal-index and the live-refresh reader,
across process boundaries. Six lanes, each a separate concern:

  1. sqlb writes, python reads live: the server commits row by row; a
     python connection that never reopens must see every commit.
  2. python writes, sqlb reads live: python commits while the server runs;
     the server's per-statement refresh must see the new frames without
     reopening.
  3. two sqlb servers write the same db in alternation: each must adopt
     the other's commits (the shm write lock serializes them across
     processes — the one thing an in-process test cannot prove).
  4. passive close: python holds a read transaction (an shm read lock);
     a sqlb CLI run must close with a PASSIVE checkpoint — the wal and shm
     survive for the reader, the db file gains the pages, and everything
     stays consistent.
  5. staged transaction vs a foreign full checkpoint: server A holds an
     open transaction while server B connects and disconnects — B's
     close-checkpoint folds the committed frames and unlinks wal+shm; A's
     COMMIT must keep its staged pages (and its allocator state) and
     recreate the wal on top of the checkpointed db file.
  6. auto-checkpoint restarts: 1200 commits cross the 1000-frame
     threshold under a live python reader; every restart must be ridden
     and the wal must stay bounded.

Usage: python3 tests/concurrency_battery.py [path-to-sqlb]
"""
import os
import random
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

SQLB = sys.argv[1] if len(sys.argv) > 1 else "./sqlb"
DBDIR = tempfile.mkdtemp(prefix="sqlb-conc")
FAILURES = []


def check(cond, what):
    if not cond:
        FAILURES.append(what)
        print("FAIL: %s" % what, flush=True)
    return cond


def free_port():
    # Listen ports must stay BELOW the kernel's ephemeral range
    # (ip_local_port_range, typically 32768+): a client socket that used a
    # port as its SOURCE leaves it in TIME_WAIT, and a TIME_WAIT socket
    # blocks a later bind/listen on that port even with SO_REUSEADDR
    # (verified on kernel 6.8 — only the listener-inherited TIME_WAIT case
    # is what reuse handles). Ephemeral-range listen ports collided with
    # client source ports ~2% of server starts (the server died at listen
    # with a bare IoError while clients hung waiting for an answer).
    for _ in range(200):
        p = random.randint(16384, 32700)
        try:
            s = socket.socket()
            s.bind(("127.0.0.1", p))
            s.close()
            return p
        except OSError:
            continue
    raise RuntimeError("no free port below the ephemeral range")


class Client:
    """The server protocol client: send SQL ending in ';', read the answer
    (ROWS <n> + n lines, OK, CHANGED <n>, or ERR <text>)."""

    def __init__(self, port):
        self.s = socket.create_connection(("127.0.0.1", port), timeout=30)
        self.s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._buf = b""

    def _line(self):
        while b"\n" not in self._buf:
            d = self.s.recv(1 << 16)
            if not d:
                raise ConnectionError("server closed mid-answer")
            self._buf += d
        line, self._buf = self._buf.split(b"\n", 1)
        return line.decode()

    def query(self, sql):
        if not sql.rstrip().endswith(";"):
            sql = sql.rstrip() + ";"
        self.s.sendall(sql.encode() + b"\n")
        status = self._line()
        if status.startswith("ROWS "):
            n = int(status[5:])
            return ("rows", [self._line() for _ in range(n)])
        if status.startswith("CHANGED "):
            return ("changed", int(status[8:]))
        if status == "OK":
            return ("ok", None)
        if status.startswith("ERR "):
            return ("err", status[4:])
        raise ValueError("bad status: %r" % status)

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


def start_server(db, port):
    p = subprocess.Popen(
        [SQLB, "serve", db, "--port", str(port)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # Wait for the listener.
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=1)
            s.close()
            return p
        except OSError:
            time.sleep(0.02)
    p.kill()
    raise RuntimeError("server never came up on port %d" % port)


def kill(p):
    p.send_signal(signal.SIGKILL)
    p.wait()


def seed(db, rows):
    c = sqlite3.connect(db)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT)")
    for i in range(1, rows + 1):
        c.execute("INSERT INTO t VALUES (?, ?)", (i, "v%d" % i))
    c.commit()
    c.close()


def count(db):
    c = sqlite3.connect(db)
    n = c.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    c.close()
    return n


def lane1():
    """sqlb server writes; a python connection reads live."""
    print("lane 1: sqlb writes, python reads live", flush=True)
    db = os.path.join(DBDIR, "lane1.db")
    seed(db, 0)
    port = free_port()
    srv = start_server(db, port)
    cl = Client(port)
    st, rows0 = cl.query("SELECT id FROM t")
    check(st == "rows" and len(rows0) == 0, "lane1 pre-select: %s" % st)
    # python opens BEFORE the first commit: it must ride the wal from nothing.
    py = sqlite3.connect(db)
    for i in range(1, 21):
        st, n = cl.query("INSERT INTO t VALUES (%d, 'v%d')" % (i, i))
        check(st in ("ok", "changed"), "lane1 insert %d: %s" % (i, st))
        got = py.execute("SELECT COUNT(*) FROM t").fetchone()[0]
        check(got == i, "lane1 live count after %d: got %d" % (i, got))
    cl.close()   # the server's per-connection close checkpoints the wal away
    deadline = time.time() + 10
    while time.time() < deadline and os.path.exists(db + "-wal"):
        time.sleep(0.02)
    check(not os.path.exists(db + "-wal"), "lane1 wal removed on server close")
    got = py.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    check(got == 20, "lane1 post-checkpoint count: got %d" % got)
    py.close()
    kill(srv)
    check(count(db) == 20, "lane1 fresh open count")


def lane2():
    """python writes; the sqlb server reads live."""
    print("lane 2: python writes, sqlb reads live", flush=True)
    db = os.path.join(DBDIR, "lane2.db")
    seed(db, 10)
    py = sqlite3.connect(db)   # held open across the server's commits' frames
    port = free_port()
    srv = start_server(db, port)
    cl = Client(port)
    st, rows = cl.query("SELECT id FROM t")
    check(st == "rows" and len(rows) == 10, "lane2 server sees the seed: %s" % st)
    for i in range(11, 21):
        py.execute("INSERT INTO t VALUES (?, ?)", (i, "v%d" % i))
    py.commit()
    st, rows = cl.query("SELECT id FROM t")
    check(st == "rows" and len(rows) == 20,
          "lane2 live count after python batch 2: %s %d" % (st, len(rows) if st == "rows" else -1))
    for i in range(21, 26):
        py.execute("INSERT INTO t VALUES (?, ?)", (i, "v%d" % i))
    py.commit()
    st, rows = cl.query("SELECT id FROM t")
    check(st == "rows" and len(rows) == 25,
          "lane2 live count after python batch 3: %s %d" % (st, len(rows) if st == "rows" else -1))
    cl.close()
    deadline = time.time() + 10
    while time.time() < deadline and os.path.exists(db + "-wal"):
        time.sleep(0.02)
    check(not os.path.exists(db + "-wal"), "lane2 wal removed on server close")
    got = py.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    check(got == 25, "lane2 python post-checkpoint count: got %d" % got)
    py.close()
    kill(srv)
    check(count(db) == 25, "lane2 fresh open count")


def lane3():
    """two sqlb servers write the same db in alternation."""
    print("lane 3: two sqlb writers", flush=True)
    db = os.path.join(DBDIR, "lane3.db")
    seed(db, 0)
    pa, pb = free_port(), free_port()
    sa = start_server(db, pa)
    sb = start_server(db, pb)
    ca = Client(pa)
    cb = Client(pb)
    for i in range(1, 6):
        st, _ = ca.query("INSERT INTO t VALUES (%d, 'a%d')" % (i, i))
        check(st in ("ok", "changed"), "lane3 A insert %d: %s" % (i, st))
    st, rows = cb.query("SELECT id FROM t")
    check(st == "rows" and len(rows) == 5,
          "lane3 B sees A's rows: %s %d" % (st, len(rows) if st == "rows" else -1))
    for i in range(6, 11):
        st, _ = cb.query("INSERT INTO t VALUES (%d, 'b%d')" % (i, i))
        check(st in ("ok", "changed"), "lane3 B insert %d: %s" % (i, st))
    st, rows = ca.query("SELECT id FROM t")
    check(st == "rows" and len(rows) == 10,
          "lane3 A sees B's rows: %s %d" % (st, len(rows) if st == "rows" else -1))
    st, rows = cb.query("SELECT id FROM t")
    check(st == "rows" and len(rows) == 10,
          "lane3 B sees its own plus A's: %s %d" % (st, len(rows) if st == "rows" else -1))
    ca.close()
    cb.close()
    deadline = time.time() + 10
    while time.time() < deadline and os.path.exists(db + "-wal"):
        time.sleep(0.02)
    kill(sa)
    kill(sb)
    check(count(db) == 10, "lane3 fresh open count")
    c = sqlite3.connect(db)
    ids = sorted(r[0] for r in c.execute("SELECT id FROM t"))
    c.close()
    check(ids == list(range(1, 11)), "lane3 ids: %s" % ids)


def lane4():
    """python holds a read transaction; the sqlb CLI must close passively."""
    print("lane 4: passive close under a reader", flush=True)
    db = os.path.join(DBDIR, "lane4.db")
    # Seed WITHOUT closing: the wal stays uncheckpointed, so the CLI's
    # passive checkpoint has real pages to fold into the db file.
    py = sqlite3.connect(db)
    py.execute("PRAGMA journal_mode=WAL")
    py.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT)")
    for i in range(1, 6):
        py.execute("INSERT INTO t VALUES (?, ?)", (i, "v%d" % i))
    py.commit()
    py.execute("BEGIN")
    got = py.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    check(got == 5, "lane4 seed count: got %d" % got)
    size_before = os.path.getsize(db)
    out = subprocess.run([SQLB, db, "SELECT v FROM t"],
                         capture_output=True, text=True, timeout=30)
    check(out.returncode == 0, "lane4 cli exit: %d %s" % (out.returncode, out.stderr))
    lines = [l for l in out.stdout.splitlines() if l.strip()]
    check(len(lines) == 5, "lane4 cli rows: %d" % len(lines))
    check(os.path.exists(db + "-wal"), "lane4 wal kept (passive checkpoint)")
    check(os.path.exists(db + "-shm"), "lane4 shm kept (passive checkpoint)")
    size_after = os.path.getsize(db)
    check(size_after > size_before,
          "lane4 db file grew: %d -> %d" % (size_before, size_after))
    py.execute("ROLLBACK")
    got = py.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    check(got == 5, "lane4 count after rollback: got %d" % got)
    py.execute("INSERT INTO t VALUES (6, 'v6')")
    py.commit()
    py.close()
    deadline = time.time() + 10
    while time.time() < deadline and os.path.exists(db + "-wal"):
        time.sleep(0.02)
    check(not os.path.exists(db + "-wal"), "lane4 wal removed on last close")
    check(count(db) == 6, "lane4 fresh open count")


def lane5():
    """a staged transaction survives a foreign connection's full close-checkpoint."""
    print("lane 5: staged transaction vs foreign full checkpoint", flush=True)
    db = os.path.join(DBDIR, "lane5.db")
    seed(db, 0)
    pa, pb = free_port(), free_port()
    sa = start_server(db, pa)
    ca = Client(pa)
    st, _ = ca.query("INSERT INTO t VALUES (1, 'a1')")
    check(st in ("ok", "changed"), "lane5 seed insert: %s" % st)
    st, _ = ca.query("BEGIN")
    check(st in ("ok", "changed"), "lane5 begin: %s" % st)
    for i in range(2, 32):
        st, _ = ca.query("INSERT INTO t VALUES (%d, 'x%d')" % (i, i))
        check(st in ("ok", "changed"), "lane5 staged insert %d: %s" % (i, st))
    # Server B opens (its readiness probe connection already close-checkpoints
    # once — that alone is the foreign full checkpoint under test), reads, and
    # disconnects: the wal must be folded into the db file and unlinked.
    sb = start_server(db, pb)
    cb = Client(pb)
    st, rows = cb.query("SELECT id FROM t")
    check(st == "rows" and len(rows) == 1,
          "lane5 B sees only committed rows: %s %d" % (st, len(rows) if st == "rows" else -1))
    cb.close()
    deadline = time.time() + 10
    while time.time() < deadline and os.path.exists(db + "-wal"):
        time.sleep(0.02)
    check(not os.path.exists(db + "-wal"), "lane5 wal unlinked by B's close")
    kill(sb)
    # A's COMMIT now recreates the wal on top of the checkpointed db file —
    # its staged pages must have survived the reset the refresh performs.
    st, _ = ca.query("COMMIT")
    check(st in ("ok", "changed"), "lane5 commit: %s" % st)
    st, rows = ca.query("SELECT id FROM t")
    check(st == "rows" and len(rows) == 31,
          "lane5 A sees its staged rows: %s %d" % (st, len(rows) if st == "rows" else -1))
    ca.close()
    deadline = time.time() + 10
    while time.time() < deadline and os.path.exists(db + "-wal"):
        time.sleep(0.02)
    kill(sa)
    check(count(db) == 31, "lane5 fresh open count")
    c = sqlite3.connect(db)
    ids = sorted(r[0] for r in c.execute("SELECT id FROM t"))
    c.close()
    check(ids == list(range(1, 32)), "lane5 ids: %s" % ids[:5])


def lane6():
    """auto-checkpoint: 1200 commits cross the 1000-frame restart threshold
    under a live python reader — every restart must be ridden (salt change
    -> python re-recovery; the db file grows under it), and the wal must
    stay bounded instead of growing one frame per commit forever."""
    print("lane 6: auto-checkpoint restarts under a live reader", flush=True)
    db = os.path.join(DBDIR, "lane6.db")
    seed(db, 0)
    port = free_port()
    srv = start_server(db, port)
    cl = Client(port)
    py = sqlite3.connect(db)
    max_wal = 0
    for i in range(1, 1201):
        st, n = cl.query("INSERT INTO t VALUES (%d, 'v%d')" % (i, i))
        check(st in ("ok", "changed"), "lane6 insert %d: %s" % (i, st))
        if i % 100 == 0:
            ws = os.path.getsize(db + "-wal") if os.path.exists(db + "-wal") else 0
            if ws > max_wal:
                max_wal = ws
            got = py.execute("SELECT COUNT(*) FROM t").fetchone()[0]
            check(got == i, "lane6 live count after %d: got %d" % (i, got))
    # Without the auto-checkpoint the wal would hold 2400 frames (~9.9 MB).
    check(max_wal <= 32 + 1002 * 4120, "lane6 wal bounded: %d" % max_wal)
    cl.close()
    deadline = time.time() + 10
    while time.time() < deadline and os.path.exists(db + "-wal"):
        time.sleep(0.02)
    check(not os.path.exists(db + "-wal"), "lane6 wal removed on server close")
    py.close()
    kill(srv)
    check(count(db) == 1200, "lane6 fresh open count")
    c = sqlite3.connect(db)
    ids = sorted(r[0] for r in c.execute("SELECT id FROM t"))
    c.close()
    check(ids == list(range(1, 1201)), "lane6 ids intact")


for lane in (lane1, lane2, lane3, lane4, lane5, lane6):
    try:
        lane()
    except Exception as e:
        FAILURES.append("%s raised: %r" % (lane.__name__, e))
        print("FAIL: %s raised: %r" % (lane.__name__, e), flush=True)

if FAILURES:
    print("\n%d FAILURE(S):" % len(FAILURES))
    for f in FAILURES:
        print("  - %s" % f)
    sys.exit(1)
print("\nconcurrency battery: all lanes passed")
sys.exit(0)