# sqlb

**A SQLite-compatible database engine written in [Blood](https://github.com/anomalyco/blood)** —
no C, no bytecode VM, just the language — with the **same on-disk file format
as real SQLite**. Databases written by sqlb open in `sqlite3`, Python, and any
other SQLite client; databases written by SQLite open in sqlb. Compatibility
is verified in both directions against CPython's `sqlite3` (3.45.1), including
`PRAGMA integrity_check` on sqlb-written files.

```
$ ./sqlb demo.db "CREATE TABLE t(id INTEGER PRIMARY KEY, n INTEGER)"
$ ./sqlb demo.db "CREATE INDEX ix ON t(n)"
$ ./sqlb demo.db "SELECT * FROM t WHERE n >= 100 AND n <= 110"   -- bounded index range scan
$ ./sqlb demo.db "UPDATE t SET n = 42"                            -- bulk index rebuild
```

## Benchmarks

`bench/bench.py` runs the **same SQL text** through both engines: sqlb as a
real CLI process (start → open → schema load → parse → execute → commit) vs
CPython's `sqlite3` module (the C library, 3.45.1 — the same client used as
the file-format oracle). 20,000-row workloads, best-of-5. Full tables, the
durability matrix and the per-workload analysis: **[bench/RESULTS.md](bench/RESULTS.md)**.

| workload | sqlb | SQLite (via CPython) | sqlb/sqlite |
|---|---:|---:|---:|
| **scan** — SELECT * 20k rows (sqlb formats every row) | 6.7 ms | 10.4 ms | **0.64x** ✅ |
| **scan-sorted** — SELECT * ORDER BY id | 6.8 ms | 10.4 ms | **0.65x** ✅ |
| **point-lookup** — 200 rowid seeks | 1.5 ms | 2.2 ms | **0.68x** ✅ |
| **insert-autocommit** — 2k rows, per-statement commit | 1830 ms | 2440 ms | **0.75x** ✅ |
| **delete-all** — DELETE 20k rows (truncate fast path) | 8.7 ms | 10.4 ms | **0.84x** ✅ |
| **index-insert** — 2k rows with index maintenance | 29.1 ms | 31.4 ms | **0.93x** ✅ |
| **index-update** — UPDATE indexed column, 20k rows | 24.1 ms | 24.6 ms | **0.98x** ✅ |
| update-all — UPDATE 20k rows (fused bulk rewrite) | 15.0 ms | 13.7 ms | 1.09x |
| index-point — 200 equality probes via index | 6.1 ms | 5.4 ms | 1.13x |
| insert-txn — 20k rows, one transaction | 41.8 ms | 36.4 ms | 1.15x |
| index-range — bounded two-sided index scan | 0.8 ms | 0.2 ms | 3.29x‡ |

Quiet-window runs, best-of-5; the SQLite side of write workloads is timed
through its commit. Full best/median tables, the durability matrix, the
library-mode (C API) lane, the server-mode lane and per-workload analysis
in [bench/RESULTS.md](bench/RESULTS.md).
‡ Floor-bound: index-range's engine work is ~0.3 ms — the rest is process
start + parse (~0.5 ms). `sqlb serve` (below) removes exactly that floor:
the same query measures **1.20x** on a held connection.

**Server mode** (`bench/server_bench.py`, `sqlb serve`): a long-lived
process answering SQL over a socket. The floor-bound rows are fixed —
index-range 3.3x → **1.20x**, open+query 14x → ~1-2x — and the wins
survive the wire (scan **0.64x**, autocommit **0.74x**, delete-all
**0.72x**, index-update **0.93x**). Probe batches that pipeline beat
pysqlite outright (point-lookup **0.48x**); request-response clients pay
~35-40 µs of round trip per statement, which is the honest number for a
naive client.

**WAL mode** (`PRAGMA journal_mode=WAL`, SQLite's frame format, both
directions crash-tested): sqlb's own autocommit commit path runs ~34%
faster than its delete-mode path (interleaved A/B: 10.6 s → 6.9 s per
2000 commits — one `fdatasync`, no journal file). Auto-checkpointing
(past 1000 frames the wal folds into the db file and restarts; the file
is reused, not truncated) makes the per-commit fsync cheap — a reused
wal syncs faster than a ever-growing one — and the WAL autocommit lane
moved from 1.36x slower than pysqlite to **0.91x** (interleaved
verification; single-window bench runs of fsync-dominated lanes swing
with the disk's mood). Single-commit workloads stay at parity
(insert-txn-wal: the close-checkpoint cancels the fsync saving).

**sqlb beats the SQLite C library through its Python client on eight of
the fourteen CLI workloads and matches four more within window noise** — full
scans (0.64–0.65x — sqlb formats every output row; SQLite's fetchall
does not), rowid point lookups (0.68x), per-statement-commit INSERT in
both durability modes (journal 0.75x; WAL ~0.9x on interleaved
verification — single-window runs of fsync-dominated lanes swing with
the disk's mood), DELETE-all (0.84x), indexed INSERT (0.93x) and
indexed-column UPDATE (0.98x). The transactional rows (insert-txn
1.15x, insert-txn-wal 1.13x, update-all 1.09x, index-point 1.13x) are
the engine gap: interpreted execution + record decode (RESULTS.md,
"What would close the remaining gaps"). index-range (3.3x) and
open+query (14x) are process-start artifacts — sqlb runs as a process,
SQLite is in-process; `sqlb serve` removes that floor. In library mode
the fused bind+step C API (entry 27) puts per-statement-commit INSERT
at 0.75x and brings transactional INSERT to 1.11x (from 1.47x) and
bound point probes to 1.17x.

sqlb's process starts in **~0.5 ms**; a `python3 -c` invocation pays **9–19 ms**
of interpreter start before its first query (desktop-session dependent).

## Durability

Every commit runs SQLite's rollback-journal sequence: the pre-transaction
content of every dirty page is written to `<db>-journal` (SQLite's exact
journal format — magic, nonce, per-record sparse checksums — `fdatasync`ed),
then the dirty pages and the patched page-1 header go to the database file
(`fdatasync`), then the journal is unlinked. A crash anywhere leaves a hot
journal that replays on the next open — by sqlb **or** by CPython's
`sqlite3` (verified in both directions with `kill -9` batteries: every
crashed run recovers to `integrity_check` ok). Rollback needs no journal —
delete mode never touches the db file mid-transaction. `sqlb serve`
inherits the same story: a server killed mid-write leaves its journal for
the next open — CLI, python, or a fresh server connection — to roll back
(`tests/server_crash_battery.py`).

`PRAGMA journal_mode=WAL` switches to SQLite's write-ahead log format,
byte-for-byte compatible in both directions: commits append frames to
`<db>-wal` (SQLite's frame layout and cumulative checksum chain) with a
single `fdatasync` — no journal file, and the db file itself is untouched
until a checkpoint. Reads are served from an in-memory wal index rebuilt
on open; closing the database runs the checkpoint (frames fold into the db
file), so the file is self-contained. A python-written hot wal is recovered
by sqlb (and vice versa), including `kill -9` crashes in both directions;
sqlb can even append its own commits onto a wal python left behind.

WAL mode also writes SQLite's `-shm` wal-index on every commit (header in
two copies, 32 KiB index blocks, the exact hash addressing — byte-verified
against python's), which makes commits visible **live**: a python
connection sees sqlb's inserts without reopening, and a per-statement
refresh lets sqlb see python's (or a second sqlb process's) commits the
same way — concurrent readers never block the writer (an fcntl write lock
serializes writers; readers just walk the wal). The close-checkpoint probes
the shm read locks: with readers present it is passive (the wal and shm
survive for their snapshots); without, it deletes them as before.
Auto-checkpointing is built in: past 1000 frames the wal is folded into
the db file and restarted (fresh header, the file reused, not truncated) —
the wal stays bounded, and its fsyncs stay cheap (a reused file syncs
faster than a ever-growing one: measured 2.7 ms vs 3.6 ms per commit).

The cost of delete mode is one extra file write + fsync per commit (~3.5 ms
on the test disk): commit-dominated workloads sit at parity with
journal-ON SQLite, and the autocommit row — where sqlb still wins 0.74x —
measures the leaner per-commit path (5.2 ms vs SQLite's 6.8 ms, both
two-fsync journaled commits) against journal-OFF SQLite's 19.3 ms total,
which fsyncs nothing and so has nothing to compare against. In WAL mode
sqlb's autocommit commit path runs ~34% faster than its own delete-mode
path (one fsync, no journal file; interleaved A/B: 10.6 s → 6.9 s per 2000
commits); the remaining journal modes (`TRUNCATE`/`PERSIST`) and
`PRAGMA synchronous` are roadmap items.

## What works

- `CREATE TABLE` (typed columns, `INTEGER PRIMARY KEY` rowid alias), `DROP TABLE`
- `CREATE INDEX` / `DROP INDEX` — multi-column, ASC/DESC, UNIQUE enforced;
  real SQLite index b-trees in the same file
- `INSERT` / `SELECT` (`WHERE`, `ORDER BY`, `LIMIT`/`OFFSET`) / `UPDATE` / `DELETE`
- Bind parameters (`?`) through the engine and the C API's prepare/bind/step
  path (the CLI runs literal SQL; placeholders are for embedders)
- Index narrowing: rowid-alias seeks, equality seeks, one-sided range seeks,
  **bounded two-sided range scans**, bulk indexed-column UPDATE via
  index-reset + held-leaf append rebuild (unique indexes keep row-by-row
  semantics so key swaps still fail like SQLite), and the **fused single-walk
  bulk UPDATE rewrite** (WHERE-less literal SETs rewrite the table in one
  tree walk; leaves whose replacement records grew past the free space are
  emptied and repaired through the ordinary insert path)
- Transactions (`BEGIN`/`COMMIT`/`ROLLBACK`), crash-safe commits via
  SQLite's rollback journal **and** WAL mode (`PRAGMA journal_mode=WAL`,
  both `kill -9` tested in both directions against CPython's sqlite3),
  live concurrent readers (the `-shm` wal-index + per-statement refresh:
  python and sqlb see each other's commits without reopening —
  `tests/concurrency_battery.py`), persistent SQLite-format files, CLI
  one-shot + REPL with the sqlite3 shell's list-mode output
- 136 tests: codec boundary vectors from the C source, randomized b-tree
  fuzz against sorted models (including index trees under random
  collation/direction KeyInfos), end-to-end SQL

Not yet: joins, aggregates, `GROUP BY`, `VACUUM`, `REINDEX`,
`WITHOUT ROWID`, `PRAGMA` statements beyond `journal_mode`. The full
deviation list is in [ARCHITECTURE.md](ARCHITECTURE.md) — everything
unsupported fails cleanly with a SQLite-style error, never misexecutes.

## Build & run

Requires the [Blood](https://github.com/anomalyco/blood) toolchain.

```sh
blood build        # produces ./sqlb
scripts/pgo.sh     # optional: profile-guided build, ~10% faster writes
blood test         # 124 tests
python3 bench/bench.py --runs 5 --rows 20000   # reproduce the benchmarks
python3 bench/server_bench.py --runs 3         # the server-mode lane
scripts/test-capi.sh   # build the shared library + run the C API test
```

```sh
./sqlb <database> "<sql>"       # run statements, print results
./sqlb <database>               # interactive REPL
./sqlb <database> < script.sql  # run a script from stdin
./sqlb serve <database> --port N   # serve over TCP (default 127.0.0.1:17828)
```

Output matches the sqlite3 shell's default list mode: one row per line,
values `|`-separated, NULL empty, blobs `x'…'`.

```sql
CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT, age INTEGER);
CREATE INDEX ix_age ON t(age);
INSERT INTO t VALUES (1, 'alice', 30);
INSERT INTO t VALUES (2, 'bob', 25);
SELECT name, age FROM t WHERE age >= 20 AND age <= 30 ORDER BY age;
UPDATE t SET age = 31 WHERE name = 'alice';
DELETE FROM t WHERE age > 30;
BEGIN; INSERT INTO t VALUES (3, 'carol', 35); COMMIT;    -- ROLLBACK also works
```

## Server mode

`sqlb serve <database>` keeps the database open and answers SQL over TCP,
so repeated queries pay no process start (a one-shot CLI invocation spends
~0.5 ms starting — 64% of a short indexed query):

```sh
./sqlb serve my.db --port 17828 &
```

The protocol is text and line-oriented: send statements terminated by `;`
(a statement may span lines; incomplete statements wait, like the REPL).
Every statement is answered, in order, with `ROWS <n>` followed by n lines
(same `|`-separated list mode as the CLI), `OK`, `CHANGED <n>`, or
`ERR <text>`. Batching is supported: write N statements, read N answers.
Each connection gets its own database state (its own transaction), and a
connection killed mid-write leaves its journal for the next open to roll
back — the same crash story as the CLI. Serving is one connection at a
time (v1). See `src/server.blood` for the protocol details and
`bench/server_bench.py` for the measured lane.

## C API (shared library)

sqlb builds as a `cdylib` with a generated header — link it from C, C++,
Rust, or anything else with a C ABI:

```sh
blood build --emit cdylib --emit-header sqlb.h -o libsqlb.so
cc app.c -I. -L. -lsqlb -o app
```

The surface mirrors sqlite3.h where it makes sense — an opaque handle,
exec-with-error-message, a prepare/bind/step path, and result-set cell
accessors. There is no row cursor (sqlb has no VDBE): a statement runs to
completion and its result stays readable until the next exec/step:

```c
#include "sqlb.h"
uint64_t db = sqlb_open("test.db");                 // 0 = failure
sqlb_exec(db, "CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT, r REAL);");
sqlb_exec(db, "INSERT INTO t VALUES (1, 'alice', 42);");
sqlb_exec(db, "SELECT id, name, r FROM t;");
for (int64_t r = 0; r < sqlb_row_count(db); r++) {
    char buf[64];
    sqlb_cell_text(db, r, 0, (uint8_t *)buf, sizeof buf);   // "1"
    sqlb_cell_text(db, r, 1, (uint8_t *)buf, sizeof buf);   // "alice"
    sqlb_cell_type(db, r, 0);                                // 1 = integer
}
char err[256];
if (sqlb_exec(db, "SELECT * FROM nosuch") != 0)
    printf("%s\n", (sqlb_errmsg(db, (uint8_t *)err, sizeof err), err));
sqlb_close(db);
```

Prepared statements — the prepare-once/step-many path for app loops. The
fast path is `sqlb_bind_step`, which binds a whole row's values and steps in
ONE call (the shape pysqlite's `execute(params)` / PDO use):

```c
sqlb_prepare(db, "INSERT INTO t VALUES (?, ?, ?);");   // parse once
struct sqlb_capi_BindVal v[3];
for (int i = 1; i <= 1000000; i++) {
    v[0] = (struct sqlb_capi_BindVal){ .idx=1, .kind=SQLB_BIND_INT,  .ival=i };
    v[1] = (struct sqlb_capi_BindVal){ .idx=2, .kind=SQLB_BIND_TEXT, .text=(const uint8_t *)"value" };
    v[2] = (struct sqlb_capi_BindVal){ .idx=3, .kind=SQLB_BIND_DOUBLE, .dval=i * 1.5 };
    sqlb_bind_step(db, v, 3);                          // bind + step, one entry
}
sqlb_finalize(db);
```

Each `@export` call is a separate entry into the library and pays a fixed
box-lookup (~155 ns, measured), so a loop that binds parameter-by-parameter
and then steps pays it once per call. `sqlb_bind_step` collapses a row's
binds and its step into a single entry — **1.3x** on a write-heavy bind/step
loop (RESULTS.md entry 27). `sqlb_bind_values` bulk-binds without stepping
(the bind-once/step-many shape). The per-index API is still there and is the
way to bind once and step many:

```c
sqlb_prepare(db, "INSERT INTO t VALUES (?, ?, ?);");
for (int i = 1; i <= 1000000; i++) {
    sqlb_bind_int(db, 1, i);                          // 1-based slots
    sqlb_bind_text(db, 2, "value");
    sqlb_bind_double(db, 3, i * 1.5);
    sqlb_step(db);                                    // run with the binds
}
sqlb_finalize(db);
```

`sqlb_bind_int/double/text/null` fill the 1-based parameter slots (the
sqlite3_bind_* convention); `sqlb_reset` puts them back to NULL,
`sqlb_finalize` frees the statement. One prepared statement per
connection; `sqlb_exec` is unaffected by it. The CLI bench measures sqlb
as a process; `bench/bench.py` also reports a library-mode lane
(`bench/capi_bench.c`) — sqlb driven through this API against pysqlite's
cached-statement execute.

Strings go out through caller-provided buffers (NUL-terminated, truncated
safely, byte count returned) — every pointer the library hands back lives
in memory the caller owns, so there are no lifetime rules. `sqlb_exec`
runs whole scripts (statements split at top-level semicolons; the first
failure stops the script). Files are fully interchangeable with the
sqlite3 CLI and CPython's `sqlite3` module — same on-disk format, verified
both directions. Known limits: single-threaded per connection (handles are
pinned to the opening thread), one prepared statement per connection, blob
bind values with embedded NULs (use a literal), no aggregates/EXPLAIN/
PRAGMA (the engine's SQL surface, see ARCHITECTURE.md).

`scripts/test-capi.sh` builds the library and runs the full C test
(`tests/capi_test.c`).

## How it works (short version)

- The on-disk format is reproduced field by field from SQLite's C source
  (varints, modern serial types, page headers, overflow chains, freelist
  trunks, `sqlite_master`) — every detail hexdump-verified against
  databases written by the reference implementation.
- Table and index b-trees follow SQLite's balance discipline, including the
  `balance_deeper` root shape (root page numbers never change, so
  `sqlite_master` stays valid) and the index tree's interior-key-entry
  invariant (X1–X5, documented and fuzz-verified).
- No VDBE: a scan-and-filter executor with targeted fast paths —
  rowid-alias seeks, index narrowing, the DELETE truncate optimization,
  binary-searched index descents, and the bulk index rebuild.
- Blood's effect system replaces SQLite's `rc`/`goto` ladders; every page is
  a bounds-checked `Vec`, so a corrupt file is an error value, never UB.

Full design notes: [ARCHITECTURE.md](ARCHITECTURE.md).

## License

MIT — see [LICENSE](LICENSE).