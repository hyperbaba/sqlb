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
| **insert-autocommit** — 2k rows, per-statement commit | 3354 ms | 14048 ms | **0.24x** ✅ |
| **index-insert** — 2k rows with index maintenance | 10.2 ms | 32.6 ms | **0.31x** ✅ |
| **delete-all** — DELETE 20k rows (truncate fast path) | 5.2 ms | 10.4 ms | **0.49x** ✅ |
| **update-all** — UPDATE 20k rows (fused bulk rewrite) | 9.4 ms | 12.7 ms | **0.74x** ✅ |
| **point-lookup** — 200 rowid seeks | 1.5 ms | 2.2 ms | **0.68x** ✅ |
| **index-update** — UPDATE indexed column, 20k rows | 18.3 ms | 25.3 ms | **0.72x** ✅ |
| **insert-txn** — 20k rows, one transaction | 40.0 ms | 52.5 ms | **0.76x** ✅ |
| **scan-sorted** — SELECT * ORDER BY id | 9.2 ms | 10.6 ms | **0.87x** ✅ |
| **scan** — SELECT * 20k rows (sqlb formats every row) | 9.6 ms | 10.9 ms | **0.88x** ✅ |
| index-point — 200 equality probes via index | 6.7 ms | 5.5 ms | 1.22x |
| index-range — bounded two-sided index scan | 0.8 ms | 0.2 ms | 3.16x‡ |

Quiet-window run, best-of-5; the SQLite side of write workloads is timed
through its commit (the journal write + fsync is most of a write
transaction's cost). Full best/median tables, the durability matrix and
per-workload analysis in [bench/RESULTS.md](bench/RESULTS.md).
‡ Floor-bound: index-range's engine work is ~0.3 ms — the rest is process
start + parse (~0.5 ms), which a long-lived process would eliminate.

**sqlb beats the SQLite C library through its Python client on nine of
eleven workloads** — per-statement-commit INSERT (0.24x: one commit
`fdatasync` vs SQLite's journal create/write/fsync/unlink dance), inserts
with index maintenance, DELETE-all, UPDATE-all, rowid point lookups,
indexed-column UPDATE, bulk insert-in-transaction, and even full-table
scans (0.87–0.88x — sqlb formats every output row; SQLite's fetchall does
not). The write wins are the durability design paying off: SQLite's journal
+ `synchronous=FULL` commit costs more than sqlb's entire run on those
workloads.

sqlb's process starts in **~0.5 ms**; a `python3 -c` invocation pays **9–19 ms**
of interpreter start before its first query (desktop-session dependent).

## Durability (honest version)

Every commit writes dirty pages and issues one `fdatasync` — committed data
is on disk. There is **no rollback journal** (yet): a crash mid-commit cannot
roll forward or back the way a journaled SQLite can. That single missing
piece is why the autocommit row above is a 4× win over SQLite's default
(journal ON, synchronous FULL ≈ 6.8 ms/commit on the test disk) and a loss
to journal-OFF (which fsyncs nothing). WAL, journal modes and
`PRAGMA synchronous` are roadmap items.

## What works

- `CREATE TABLE` (typed columns, `INTEGER PRIMARY KEY` rowid alias), `DROP TABLE`
- `CREATE INDEX` / `DROP INDEX` — multi-column, ASC/DESC, UNIQUE enforced;
  real SQLite index b-trees in the same file
- `INSERT` / `SELECT` (`WHERE`, `ORDER BY`, `LIMIT`/`OFFSET`) / `UPDATE` / `DELETE`
- Index narrowing: rowid-alias seeks, equality seeks, one-sided range seeks,
  **bounded two-sided range scans**, bulk indexed-column UPDATE via
  index-reset + held-leaf append rebuild (unique indexes keep row-by-row
  semantics so key swaps still fail like SQLite), and the **fused single-walk
  bulk UPDATE rewrite** (WHERE-less literal SETs rewrite the table in one
  tree walk; leaves whose replacement records grew past the free space are
  emptied and repaired through the ordinary insert path)
- Transactions (`BEGIN`/`COMMIT`/`ROLLBACK`), persistent SQLite-format files,
  CLI one-shot + REPL with the sqlite3 shell's list-mode output
- 110 tests: codec boundary vectors from the C source, randomized b-tree
  fuzz against sorted models (including index trees under random
  collation/direction KeyInfos), end-to-end SQL

Not yet: joins, aggregates, `GROUP BY`, WAL, rollback journal, `VACUUM`,
`REINDEX`, `WITHOUT ROWID`, `PRAGMA` statements. The full deviation list is
in [ARCHITECTURE.md](ARCHITECTURE.md) — everything unsupported fails cleanly
with a SQLite-style error, never misexecutes.

## Build & run

Requires the [Blood](https://github.com/anomalyco/blood) toolchain.

```sh
blood build        # produces ./sqlb
scripts/pgo.sh     # optional: profile-guided build, ~10% faster writes
blood test         # 112 tests
python3 bench/bench.py --runs 5 --rows 20000   # reproduce the benchmarks
scripts/test-capi.sh   # build the shared library + run the C API test
```

```sh
./sqlb <database> "<sql>"       # run statements, print results
./sqlb <database>               # interactive REPL
./sqlb <database> < script.sql  # run a script from stdin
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

## C API (shared library)

sqlb builds as a `cdylib` with a generated header — link it from C, C++,
Rust, or anything else with a C ABI:

```sh
blood build --emit cdylib --emit-header sqlb.h -o libsqlb.so
cc app.c -I. -L. -lsqlb -o app
```

The surface mirrors sqlite3.h where it makes sense — an opaque handle,
exec-with-error-message, result-set accessors — without a cursor/step
(sqlb has no VDBE; a statement runs to completion and its result stays
readable until the next exec):

```c
#include "sqlb.h"
uint64_t db = sqlb_open("test.db");                 // 0 = failure
sqlb_exec(db, "CREATE TABLE t(id INTEGER PRIMARY KEY, v INT);");
sqlb_exec(db, "INSERT INTO t VALUES (1, 42);");
sqlb_exec(db, "SELECT id, v FROM t;");
for (int64_t r = 0; r < sqlb_row_count(db); r++) {
    char buf[64];
    sqlb_cell_text(db, r, 0, (uint8_t *)buf, sizeof buf);   // "1"
    sqlb_cell_text(db, r, 1, (uint8_t *)buf, sizeof buf);   // "42"
    sqlb_cell_type(db, r, 0);                                // 1 = integer
}
char err[256];
if (sqlb_exec(db, "SELECT * FROM nosuch") != 0)
    printf("%s\n", (sqlb_errmsg(db, (uint8_t *)err, sizeof err), err));
sqlb_close(db);
```

Strings go out through caller-provided buffers (NUL-terminated, truncated
safely, byte count returned) — every pointer the library hands back lives
in memory the caller owns, so there are no lifetime rules. `sqlb_exec`
runs whole scripts (statements split at top-level semicolons; the first
failure stops the script). Files are fully interchangeable with the
sqlite3 CLI and CPython's `sqlite3` module — same on-disk format, verified
both directions. Known limits: single-threaded per connection (handles are
pinned to the opening thread), no aggregates/EXPLAIN/PRAGMA (the engine's
SQL surface, see ARCHITECTURE.md).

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