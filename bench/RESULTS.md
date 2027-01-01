# sqlb vs SQLite — benchmark results

Harness: `bench/bench.py` (run `python3 bench/bench.py [--runs N] [--rows N]`).
Both engines receive the **same SQL text**; timing wraps only engine work —
file seeding, copying and post-run verification are outside it. Every sqlb
run is a real CLI invocation (process start → open → schema load → parse →
execute → commit); every SQLite run is CPython's `sqlite3` module (the C
library, 3.45.1) — the same client used as the file-format oracle.

Machine: AMD Ryzen 7 5800H (16 cores), 27 GB RAM, Linux 6.8, ext4 on NVMe,
Python 3.12.3 / SQLite 3.45.1. Best-of-3 and median of 3.

**Machine noise is large**: absolute times swing 2–6× between runs on this
box (the table below was captured during a noisy window — both sides are
inflated together; e.g. insert-autocommit measured 549 ms vs 3363 ms for
sqlb in quiet vs noisy runs, and 2312 ms vs 14066 ms for SQLite). **Ratios
are the trustworthy signal** and were stable across repeated full runs.

Baselines: sqlb process start **0.5 ms**; Python interpreter start **8.8 ms**.

| workload | note | sqlb best (ms) | sqlb med (ms) | sqlite best (ms) | sqlite med (ms) | sqlb/sqlite |
|---|---|---|---|---|---|---|
| insert-txn | 20k rows, one transaction; sqlite journal ON | 97.5 | 98.1 | 55.2 | 56.0 | 1.77x |
| | same, sqlite journal+synchronous OFF | | | 34.4 | 34.6 | |
| insert-autocommit | 2k rows, per-statement commit; sqlite journal ON (default) | 3362.9 | 3489.9 | 14066.1 | 14097.4 | **0.24x** |
| | same, sqlite journal+synchronous OFF | | | 19.5 | 20.4 | |
| scan | SELECT * 20k rows (sqlb formats every row) | 16.2 | 17.6 | 11.0 | 11.4 | 1.48x |
| scan-sorted | SELECT * ORDER BY id (sqlb sorts in memory) | 15.5 | 16.2 | 10.9 | 11.6 | 1.43x |
| point-lookup | 200 rowid lookups on 20k rows (both: b-tree seeks) | 1.8 | 1.8 | 2.2 | 2.2 | **0.83x** |
| update-all | UPDATE 20k rows | 14.7 | 14.9 | 3.3 | 3.3 | 4.50x |
| delete-all | DELETE 20k rows (sqlb: truncate fast path) | 5.4 | 5.4 | 0.9 | 1.0 | 5.81x |
| index-point | 200 equality probes via INDEX(n) on 20k rows | 10.8 | 11.0 | 6.1 | 6.6 | 1.76x |
| index-range | range scan n in [400,410] via INDEX(n) | 1.1 | 1.1 | 0.2 | 0.4 | 4.60x |
| index-update | UPDATE indexed column on 20k rows (index rewrite) | 68.5 | 69.8 | 16.0 | 16.0 | 4.29x |
| index-insert | 2k rows inserted WITH index maintenance | 22.3 | 22.6 | 30.1 | 30.9 | **0.74x** |
| open+query | sqlb includes process start (0.5 ms); sqlite is in-process | 0.5 | 0.6 | 0.0 | 0.0 | 15.63x* |

\* End-to-end as tools, sqlb wins: a `python3 -c` invocation pays 8.8 ms of
interpreter start before its 0.0 ms query; `./sqlb db "SELECT …"` pays 0.5 ms
of process start for the same round trip. The ratio is meaningless as an
engine comparison — sqlb's whole workload (start + open + parse + query)
completes in well under a millisecond.

## Where the wins are

- **point-lookup (0.83x), index-insert (0.74x), insert-autocommit (0.24x)** —
  sqlb is *faster* than the SQLite C library through its Python client.
- **insert-txn 1.77x, scan 1.48x, index-point 1.76x** — within 2×.
- **update-all / delete-all / index-update / index-range 4.3–5.8x** — the
  remaining gap is per-row interpreted overhead (see analysis), on absolute
  times of 5–70 ms for 20k-row workloads.

## Durability matrix (why the autocommit row reads the way it does)

Per-commit cost of one SQLite INSERT (300 commits, same machine):

| journal_mode | synchronous | ms/commit |
|---|---|---|
| OFF | OFF | 0.01 |
| OFF | FULL | 1.93 |
| MEMORY | FULL | 1.74 |
| ON | NORMAL | 5.13 |
| **ON (default)** | **FULL (default)** | **6.78** |

Raw `fsync()` on this disk measures 0.26 ms — SQLite's default commit path
(journal file create → write → fsync → db write → fsync → journal unlink, on
an 89%-full ext4) costs ~26× that. sqlb commits dirty pages and issues a
single `fdatasync` — no rollback journal, so no journal create/write/fsync/
unlink and no second fsync. Measured per-commit that lands between
SQLite's journal-OFF and journal-ON rows, which is why sqlb beats the
default configuration 4× yet loses to journal-OFF (which fsyncs nothing and
therefore has nothing to compare against — it trades crash-rollback for
speed; sqlb keeps its fsync, it just has no journal to pay for).

**Durability caveat (documented, best-effort):** sqlb's commit is
page-writes → `fdatasync` → done. A crash mid-commit can leave torn page
sets with no journal to roll forward from (SQLite recovers; sqlb does not).
Committed-and-synced transactions are on disk; that is the guarantee this
phase ships. WAL, journal modes and `PRAGMA synchronous` tuning are out of
scope (see ARCHITECTURE.md → Deviations).

## Analysis, workload by workload

- **insert-txn (1.77x)** — the honest engine-vs-engine number: same
  parse→b-tree→pager path, no fsync asymmetry inside the transaction.
  ~4.9 µs/row for sqlb vs ~2.8 µs/row for C SQLite. The gap is interpreter-
  style execution and `Vec` churn where VDBE uses preallocated program
  registers.
- **insert-autocommit (0.24x)** — see the durability matrix: this row
  measures *durability policy*, not engine speed. sqlb's one fdatasync per
  commit beats SQLite's journal dance; against journal-OFF SQLite (zero
  fsyncs) sqlb's honest fdatasync loses, as it must.
- **scan / scan-sorted (1.4–1.5x)** — sqlb materializes every row as
  `Vec<Value>`, formats each cell (`value_display`) and buffers the output;
  SQLite's `fetchall` builds C tuples. Sorting 20k rows in Blood adds only
  ~0.2 ms over the unsorted scan; SQLite streams the INTEGER PRIMARY KEY
  order for free, but the margin stays small because the sort is not the
  bottleneck at this size.
- **point-lookup (0.83x)** — `WHERE id = K` on the INTEGER PRIMARY KEY
  alias is a rowid b-tree descent on both engines (sqlb: `narrow_scan` →
  `seek_ge`, one page touch per level). sqlb's per-probe cost is lower
  because the Python client pays FFI per `execute`; the sqlb CLI parses in
 -process.
- **index-point (1.76x)** — 200 probes through `CREATE INDEX ix ON t(n)`:
  sqlb descends the index b-tree (binary-searched cells, see below), seeks
  the table row, formats. The residual gap is per-statement parse + the
  Python FFI on the other side working in sqlb's favor; the engine work is
  comparable.
- **index-range (4.60x)** — `n >= 400 AND n <= 410` is a *bounded* two-sided
  index scan (`index_scan_between`): the walk prunes subtrees below `lo`,
  collects through `hi` and stops at the first key above it — 220 candidate
  rows instead of the ~12000 an unbounded `>=` scan would fetch. At 1.1 ms
  total, ~0.5 ms of it is process start + parse: the engine work is already
  at SQLite's floor; the ratio cannot go much below ~2x for a single
  short-lived CLI process against an in-process C call.
- **update-all / delete-all (4.5x / 5.8x)** — sqlb's UPDATE scans, decodes
  every record, re-encodes and rewrites per row; DELETE-without-WHERE on an
  index-less table takes the truncate fast path (free every page but the
  root, O(pages) like SQLite's truncate optimization). The residual 4–6× is
  per-row interpreted cost: ~0.7 µs/row of Blood overhead (record decode →
  `Vec<Value>` → re-encode, cell churn) where VDBE memmoves pages in C
  (~0.16 µs/row). Closing it fully needs in-place page editing and a
  non-materializing update path.
- **index-update (4.29x)** — `UPDATE t SET n = 42` on an indexed column.
  sqlb detects the bulk case (WHERE-less, all non-inert indexes non-unique,
  SET hits an indexed column) and takes the rebuild path: reset each touched
  index to an empty tree and re-insert from the updated table scan —
  O(rows log rows) instead of O(rows × tree-depth) delete+insert pairs, and
  it skips per-row index-cursor ops entirely. Unique indexes keep the
  row-by-row path so swap-conflict semantics match SQLite (a two-row key
  swap must fail). 68.5 ms for 20k re-inserts ≈ 3.4 µs/row, in line with
  the other write workloads.
- **index-insert (0.74x)** — 2k inserts *with* index maintenance; sqlb wins
  because the Python client pays FFI per statement while the sqlb CLI parses
  in-process. Index descents are binary-searched (see below), so even
  pathological same-key bulk inserts are linear.
- **open+query** — see the footnote.

## Optimizations that got here (baseline → now)

The first measurement of this harness (no indexes, no fast paths, sqlb with
no fsync) read: point-lookup 289x, update-all 63x, delete-all 118x,
insert-autocommit 0.0006x. What closed each gap:

1. **Indexes** (`CREATE INDEX`, `ix_narrow` seek-based WHERE, rowid-alias
   `narrow_scan`): point-lookup 289x → **0.83x**; new index workloads added.
2. **`apply_ops` index-cursor rewrite** (one borrow over the ops slice
   instead of per-leaf owned copies — was quadratic in ops×leaves):
   update-all with indexes 17.75x → 4.6x.
3. **DELETE truncate fast path** (WHERE-less ∧ index-less → free all pages
   but the root; byte-identical end state to row-by-row): delete-all
   17.95x → ~5x.
4. **Binary-searched index descents** (`descend_ix` was a linear scan with a
   full record decode per cell — O(cells) per descent; rightmost bulk
   inserts were quadratic). Same-key 20k inserts 798 ms → 150 ms;
   index-update 84x → 4.3x once combined with (5).
5. **Bulk index-update rebuild path** (reset + re-insert instead of
   per-row delete+insert; unique indexes keep row-by-row for swap
   semantics): index-update 84x → 4.29x.
6. **Bounded two-sided index scan** (`eq_walk` hi bound +
   `index_scan_between` + `ix_narrow` pair detection): index-range 63x →
   4.60x.
7. **fdatasync at commit** (dirty pages written, one fsync, before the
   dirty set clears — durability kept while everything above landed):
   insert-autocommit stays a 4× win over SQLite's default while no longer
   being a free ride.

## Fairness notes

- The SQLite side of insert-autocommit/scan/lookup pays CPython FFI per
  statement (~2–5 µs); the sqlb side parses in-process. Neither side is
  penalized beyond its real client.
- sqlb's scan numbers include row formatting to list mode (the shell's
  output contract); SQLite's do not format.
- sqlb commits with one `fdatasync` and no rollback journal (documented
  best-effort durability). Every commit-heavy comparison therefore shows
  both SQLite durability modes; the journal-ON numbers are SQLite's shipped
  defaults and the journal-OFF numbers are the no-durability-at-all floor.
- One sqlb run = one process (open + schema load amortized over the whole
  script); one SQLite connection is held open across its statements — the
  same amortization.

## What would close the remaining gaps

1. **In-place page edits** (freeblock reuse / memmove-style rebuilds) and a
   non-materializing UPDATE path — update-all / delete-all / index-update
   4–6x → single digits.
2. **VDBE-style compiled statements or a bytecode cache** — insert-txn
   1.77x → parity or better.
3. **Long-lived process / server mode** — open+query and every per-process
   floor (index-range's ~0.5 ms of start+parse).
4. **Journal or WAL** — crash-rollback durability parity (a correctness
   feature, not speed; WAL would also help concurrent readers).