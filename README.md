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
the file-format oracle). 20,000-row workloads, best-of-3. Full tables, the
durability matrix and the per-workload analysis: **[bench/RESULTS.md](bench/RESULTS.md)**.

| workload | sqlb | SQLite (via CPython) | sqlb/sqlite |
|---|---:|---:|---:|
| **insert-autocommit** — 2k rows, per-statement commit | 752 ms* | 3380 ms* | **0.22x** ✅ |
| **point-lookup** — 200 rowid seeks | 3.6 ms | 4.8 ms | **0.74x** ✅ |
| **index-insert** — 2k rows with index maintenance | 36.0 ms | 38.4 ms | **0.94x** ✅ |
| scan — SELECT * 20k rows (sqlb formats every row) | 30.4 ms | 23.2 ms | 1.31x |
| scan-sorted — SELECT * ORDER BY id | 30.2 ms | 22.1 ms | 1.37x |
| index-point — 200 equality probes via index | 22.1 ms | 13.0 ms | 1.70x |
| insert-txn — 20k rows, one transaction | 179.7 ms* | 72.5 ms* | 1.77x† |
| index-update — UPDATE indexed column, 20k rows | 45.0 ms | 29.5 ms | 1.53x |
| update-all — UPDATE 20k rows (fused bulk rewrite) | 25.3 ms | 6.7 ms | 3.77x |
| delete-all — DELETE 20k rows (truncate fast path) | 6.3 ms | 1.3 ms | 5.01x |
| index-range — bounded two-sided index scan | 2.5 ms | 0.5 ms | 4.59x‡ |

\* This run's window was noisy (both sides inflated ~2×).
† 1.77x in a quiet window; the code path is unchanged — noisy windows move
this ratio most. **Ratios from a quiet window are the ones to trust**;
full tables and per-workload analysis in RESULTS.md.
‡ index-range is process-start + parse floor (~1 ms of the 2.5 ms), not
engine work.

**sqlb beats the SQLite C library through its Python client** on three
workloads — per-statement-commit INSERT (0.22x: one commit `fdatasync` vs
SQLite's journal create/write/fsync/unlink dance), rowid point lookups, and
inserts with index maintenance — and is within 2× on scans, index probes
and indexed-column UPDATEs. The remaining 3.8–5× on UPDATE-all/DELETE is
per-row interpreted overhead on absolute times of 6–26 ms for 20k-row
workloads.

sqlb's process starts in **0.5 ms**; a `python3 -c` invocation pays **8.8 ms**
of interpreter start before its first query.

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
- 108 tests: codec boundary vectors from the C source, randomized b-tree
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
blood test         # 108 tests
python3 bench/bench.py --runs 3 --rows 20000   # reproduce the benchmarks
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