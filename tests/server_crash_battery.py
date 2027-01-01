#!/usr/bin/env python3
"""Server crash battery: kill -9 the SERVER mid-run at random points; both
implementations must always find a consistent database afterwards. The kill
lands while a connection's Db is open, so the recovery path under test is
the next open (CLI, server, or python) replaying/discarding the hot journal
the dead server left behind."""
import subprocess, time, random, os, sqlite3, sys, socket

SQLB = sys.argv[1] if len(sys.argv) > 1 else "./sqlb"
DB = os.path.join("/tmp", "sqlb-srv-crash-%d.db" % os.getpid())
PORT = 18700 + (os.getpid() % 500)

def make_script(kind):
    if kind == "autocommit":
        lines = ["CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT);"]
        lines += [f"INSERT INTO t VALUES ({i}, 'row-{i}');" for i in range(2000)]
        return "\n".join(lines) + "\n"
    if kind == "txn":
        lines = ["CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT);"]
        for b in range(200):
            lines.append("BEGIN;")
            lines += [f"INSERT INTO t VALUES ({b*100+i}, 'row-{b*100+i}');" for i in range(100)]
            lines.append("COMMIT;")
        return "\n".join(lines) + "\n"
    lines = ["CREATE TABLE t(id INTEGER PRIMARY KEY, v TEXT);", "BEGIN;"]
    lines += [f"INSERT INTO t VALUES ({i}, 'row-{i}');" for i in range(20000)]
    lines.append("COMMIT;")
    return "\n".join(lines) + "\n"

def trial(kind, seed):
    random.seed(seed)
    for f in (DB, DB + "-journal"):
        if os.path.exists(f):
            os.remove(f)
    script = make_script(kind)
    srv = subprocess.Popen([SQLB, "serve", DB, "--port", str(PORT)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           stdin=subprocess.DEVNULL)
    time.sleep(0.15)  # let it bind
    try:
        sock = socket.create_connection(("127.0.0.1", PORT), timeout=10)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        # give the server a moment to be in the middle of the run
        time.sleep(random.uniform(0.0, 0.05))
        # send in chunks so the kill can land mid-stream too
        sock.sendall(script[: len(script) // 2].encode())
        time.sleep(random.uniform(0.001, 0.2))
        srv.kill()
        srv.wait()
        try:
            sock.close()
        except OSError:
            pass
    except (ConnectionError, OSError):
        srv.kill()
        srv.wait()
    j_before = os.path.exists(DB + "-journal")
    # 1. the CLI must recover what the dead server left (no aggregates in
    # sqlb's SQL surface: count the row lines of a full scan)
    r = subprocess.run([SQLB, DB, "SELECT id FROM t"],
                       capture_output=True, text=True)
    cli_rows = r.stdout.count("\n")
    # 2. python must too (its open replays/discards the journal)
    try:
        c = sqlite3.connect(DB)
        rows = c.execute("SELECT count(*) FROM t").fetchone()[0]
        integ = c.execute("PRAGMA integrity_check").fetchone()[0]
        c.close()
        has_table = True
    except sqlite3.OperationalError:
        rows, integ, has_table = 0, "ok", False
    j_after = os.path.exists(DB + "-journal")
    # killed before the CREATE TABLE commit is legitimate: no table, no rows
    ok = integ == "ok" and (r.returncode == 0 or "no such table" in r.stderr)
    if r.returncode == 0 and has_table:
        ok = ok and cli_rows == rows  # CLI and python agree on the state
    if j_before:
        ok = ok and not j_after
    if has_table and kind == "txn" and rows % 100 != 0:
        ok = False
    if has_table and kind == "huge" and rows % 20000 != 0:
        ok = False
    # 3. a fresh server connection must see the recovered state
    srv2 = subprocess.Popen([SQLB, "serve", DB, "--port", str(PORT)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL)
    time.sleep(0.15)
    try:
        s2 = socket.create_connection(("127.0.0.1", PORT), timeout=10)
        s2.settimeout(10)
        s2.sendall(b"SELECT id FROM t;\n")
        buf = b""
        def readline2():
            nonlocal buf
            while b"\n" not in buf:
                d = s2.recv(1 << 20)
                if not d:
                    return None
                buf += d
            line, buf = buf.split(b"\n", 1)
            return line.decode()
        status = readline2()
        if status is not None and status.startswith("ROWS "):
            for _ in range(int(status[5:])):
                readline2()
        recovered = status == f"ROWS {rows}"
        never_created = status is not None and status.startswith("ERR no such table") and not has_table
        ok = ok and (recovered or never_created)
        s2.close()
    except (ConnectionError, OSError):
        ok = False
    finally:
        srv2.kill()
        srv2.wait()
    return ok, rows, j_before, j_after, integ, cli_rows

fails = 0
seen_journal = 0
for kind in ("autocommit", "txn", "huge"):
    for seed in range(5):
        ok, rows, jb, ja, integ, cli_rows = trial(kind, seed * 977 + hash(kind) % 1000)
        if jb:
            seen_journal += 1
        status = "ok " if ok else "FAIL"
        if not ok or jb or seed == 0:
            print(f"{status} {kind:10s} seed={seed}: rows={rows} cli={cli_rows!r} "
                  f"journal_before={jb} after={ja} integrity={integ}")
        if not ok:
            fails += 1
print(f"server crash battery: {fails} failures, {seen_journal} trials left a hot journal")
sys.exit(1 if fails else 0)