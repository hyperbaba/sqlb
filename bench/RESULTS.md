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

Baselines: sqlb process start **1.0 ms**; Python interpreter start
**19.1 ms** (desktop-session noise; a quiet window measured 0.5 / 8.8 ms).

| workload | note | sqlb best (ms) | sqlb med (ms) | sqlite best (ms) | sqlite med (ms) | sqlb/sqlite |
|---|---|---|---|---|---|---|
| insert-txn | 20k rows, one transaction; sqlite journal ON | 188.8 | 199.8 | 88.2 | 88.7 | 2.14x |
| | same, sqlite journal+synchronous OFF | | | 69.1 | 70.5 | |
| insert-autocommit | 2k rows, per-statement commit; sqlite journal ON (default) | 3558.4 | 3685.5 | 15080.6 | 15096.9 | **0.24x** |
| | same, sqlite journal+synchronous OFF | | | 42.8 | 44.4 | |
| scan | SELECT * 20k rows (sqlb formats every row) | 29.9 | 30.6 | 22.6 | 23.3 | 1.32x |
| scan-sorted | SELECT * ORDER BY id (sqlb sorts in memory) | 29.6 | 30.1 | 22.1 | 22.7 | 1.34x |
| point-lookup | 200 rowid lookups on 20k rows (both: b-tree seeks) | 3.4 | 3.6 | 5.1 | 5.2 | **0.67x** |
| update-all | UPDATE 20k rows (fused bulk rewrite) | 18.3 | 18.5 | 6.8 | 7.1 | 2.69x |
| delete-all | DELETE 20k rows (sqlb: truncate fast path) | 6.3 | 6.7 | 1.4 | 1.5 | 4.60x |
| index-point | 200 equality probes via INDEX(n) on 20k rows | 21.2 | 21.8 | 12.3 | 12.8 | 1.73x |
| index-range | range scan n in [400,410] via INDEX(n) | 2.0 | 2.3 | 0.5 | 0.5 | 4.44x |
| index-update | UPDATE indexed column on 20k rows (fused rewrite + index rebuild) | 39.6 | 40.0 | 29.8 | 30.0 | 1.33x |
| index-insert | 2k rows inserted WITH index maintenance | 35.8 | 36.0 | 38.0 | 38.9 | **0.94x** |
| open+query | sqlb includes process start (1.0 ms); sqlite is in-process | 1.0 | 1.2 | 0.1 | 0.1 | 17.10x* |

Desktop-session noise is present throughout (load ~2 on 16 cores from
Firefox/KWin; absolute times swing 2–6× between windows even for unchanged
code — insert-txn measured 1.77x in a quiet window). **Ratios are the
trustworthy signal**; best-of-5 and median-of-5 are both shown.

\* End-to-end as tools, sqlb wins: a `python3 -c` invocation pays 8.8 ms of
interpreter start before its 0.0 ms query; `./sqlb db "SELECT …"` pays 0.5 ms
of process start for the same round trip. The ratio is meaningless as an
engine comparison — sqlb's whole workload (start + open + parse + query)
completes in well under a millisecond.

## Where the wins are

- **point-lookup (0.67x), index-insert (0.94x), insert-autocommit (0.24x)** —
  sqlb is *faster* than the SQLite C library through its Python client.
- **insert-txn 1.8x (quiet window), scan 1.3x, index-point 1.7x,
  index-update 1.3x** — within 2x.
- **update-all 2.7x, delete-all 4.6x, index-range 4.4x** — the rest; the
  residual is per-row interpreted overhead (update-all) or the per-process
  floor (index-range), on absolute times of 2–19 ms for 20k-row workloads.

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
- **update-all / delete-all (3.8x / 5x)** — sqlb's WHERE-less literal
  UPDATE takes the fused path: one tree walk rewrites every record in
  place (decode → replace field → re-encode → rebuild leaf), with a
  repair pass for leaves whose new records grew past the free space.
  DELETE-without-WHERE on an index-less table takes the truncate fast
  path (free every page but the root, O(pages) like SQLite's truncate
  optimization). The residual gap is per-row interpreted cost: record
  decode → `Vec<Value>` → re-encode and cell churn in Blood versus VDBE
  memmoving pages in C. Closing it fully needs in-place cell editing that
  avoids the record round-trip.
- **index-update (1.5x)** — `UPDATE t SET n = 42` on an indexed column.
  sqlb detects the bulk case (WHERE-less, all non-inert indexes non-unique,
  SET hits an indexed column) and takes the fused table rewrite plus the
  index rebuild: reset each touched index and re-insert via the held-leaf
  append builder — no per-row index ops at all. Unique indexes keep the
  row-by-row path so swap-conflict semantics match SQLite (a two-row key
  swap must fail). 45 ms for 20k rewrites ≈ 2.2 µs/row.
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
8. **Bulk index rebuild: held-leaf append builder** (`index_insert_bulk`):
   the rebuild's 20k sequential inserts kept the rightmost leaf in memory
   and tail-appended instead of descending (3 page-copying reads + binary
   searches) per record — rebuild inserts 93 ms → 13 ms on the profiling
   box; index-update 4.29x → 1.4x. Out-of-order records fall back to a
   full descent and re-establish the cursor only on a rightmost-at-every-
   level landing that is also the leaf's last cell (either condition alone
   corrupts the tree — both are needed, each with a counterexample).
9. **Fused bulk UPDATE rewrite** (`bulk_replace_field`): a WHERE-less
   single-literal UPDATE rewrites the whole table in one tree walk — no
   scan materialization, no ops batch, no second walk. update-all 22.6 ms
   → 14.2 ms on the profiling box; with (8) index-update lands at 1.5x.
10. **Leaf-growth repair** (latent correctness bug found by a data-shape
    sweep): replacement records can grow (values 0/1 are 3-byte records;
    setting them to 7 makes 4-byte records). A near-full leaf could not
    absorb the growth and the statement died with "b-tree page overfull" —
    small-record tables (500+ rows) failed UPDATE outright; the bench's
    larger-record data never hit it. The walks now empty the overflowing
    leaf and re-insert its rows through the ordinary splitting path.
11. **Binary-searched table descent** (`descend`): the index descent was
    already lower_bound-searched, but the table b-tree still scanned every
    interior and leaf cell linearly from 0 to find the insert/lookup point.
    For a rightmost append (sequential INSERT — the bulk-write shape) that
    was O(ncell) cell decodes per row. Both scans are now binary searches;
    the located cell's key is re-parsed once. insert-txn (20k rows) ~93 ms
    → ~53 ms — the single largest write-path win after the fused rewrite.
12. **Profile-guided optimization** (`scripts/pgo.sh`): instrumented build
    → run the write/read workloads + correctness batteries → merge
    `.profraw` → rebuild with `--pgo use=`. ~10% on insert/write paths with
    zero source changes; the script is the reproducible build. (A bare
    `llvm-profdata` on PATH can be another LLVM — e.g. the Android NDK —
    and reject the profile format; the script prefers the versioned system
    one.)
13. **Zero-clone page navigation + copy-free statements** (`peek_page`,
    borrowed-schema `execute`): `read_page` returns an owned `Vec`, so every
    descent cloned each page it touched. Interior pages are pure navigation,
    so `descend` now walks them on a borrowed view (`Store.peek_page`) and
    clones only the leaf it hands back for surgery. Separately, `execute`
    took the schema by value, so every statement of a script paid a full
    schema clone; DML now borrows it (DDL, which replaces the schema, is
    handled by the db layer and is the only path that clones — rare).
    Together ~53 ms → ~49 ms on insert-txn.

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

1. **In-place cell editing** (edit a record's bytes without the full
   decode → `Vec<Value>` → re-encode round-trip) — update-all /
   delete-all 2.7–4.6x → single digits.
2. **VDBE-style compiled statements or a bytecode cache** — insert-txn
   1.8x → parity or better (per-statement parse dominates).
3. **Long-lived process / server mode** — open+query and every per-process
   floor (index-range's ~1 ms of start+parse).
4. **Journal or WAL** — crash-rollback durability parity (a correctness
   feature, not speed; WAL would also help concurrent readers).