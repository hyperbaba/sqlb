# sqlb vs SQLite — benchmark results

Harness: `bench/bench.py` (run `python3 bench/bench.py [--runs N] [--rows N]`).
Both engines receive the **same SQL text**; timing wraps only engine work —
file seeding, copying and post-run verification are outside it. Every sqlb
run is a real CLI invocation (process start → open → schema load → parse →
execute → commit); every SQLite run is CPython's `sqlite3` module (the C
library, 3.45.1) — the same client used as the file-format oracle.

Machine: AMD Ryzen 7 5800H (16 cores), 27 GB RAM, Linux 6.8, ext4 on NVMe,
Python 3.12.3 / SQLite 3.45.1. Best-of-5 and median of 5.

**Machine noise is large**: absolute times swing 2–6× between windows on this
box (desktop session included; both sides inflate together). **Ratios are the
trustworthy signal**; this table is from a quiet window (process-start
baseline 0.4 ms).

Baselines: sqlb process start **0.4 ms**; Python interpreter start **9.1 ms**.

| workload | note | sqlb best (ms) | sqlb med (ms) | sqlite best (ms) | sqlite med (ms) | sqlb/sqlite |
|---|---|---|---|---|---|---|
| insert-txn | 20k rows, one transaction; sqlite journal ON | 40.0 | 40.5 | 52.5 | 54.4 | **0.76x** |
| | same, sqlite journal+synchronous OFF | | | 34.4 | 35.1 | |
| insert-autocommit | 2k rows, per-statement commit; sqlite journal ON (default) | 3353.9 | 3516.9 | 14047.6 | 14137.3 | **0.24x** |
| | same, sqlite journal+synchronous OFF | | | 19.8 | 20.3 | |
| scan | SELECT * 20k rows (sqlb formats every row) | 9.6 | 9.8 | 10.9 | 11.4 | **0.88x** |
| scan-sorted | SELECT * ORDER BY id (no sort — rowid order is the scan order) | 9.2 | 9.8 | 10.6 | 11.0 | **0.87x** |
| point-lookup | 200 rowid lookups on 20k rows (both: b-tree seeks) | 1.5 | 1.6 | 2.2 | 2.3 | **0.68x** |
| update-all | UPDATE 20k rows (fused bulk rewrite) | 9.4 | 9.6 | 12.7 | 13.0 | **0.74x** |
| delete-all | DELETE 20k rows (sqlb: truncate fast path) | 5.2 | 5.2 | 10.4 | 10.5 | **0.49x** |
| index-point | 200 equality probes via INDEX(n) on 20k rows | 6.7 | 6.9 | 5.5 | 5.6 | 1.22x |
| index-range | range scan n in [400,410] via INDEX(n) | 0.8 | 0.9 | 0.2 | 0.3 | 3.16x‡ |
| index-update | UPDATE indexed column on 20k rows (fused rewrite + index rebuild) | 18.3 | 18.5 | 25.3 | 26.1 | **0.72x** |
| index-insert | 2k rows inserted WITH index maintenance | 10.2 | 10.7 | 32.6 | 33.3 | **0.31x** |
| open+query | sqlb includes process start (0.4 ms); sqlite is in-process | 0.7 | 0.8 | 0.0 | 0.1 | 14.76x* |

\* End-to-end as tools, sqlb wins: a `python3 -c` invocation pays 9.2 ms of
interpreter start before its 0.0 ms query; `./sqlb db "SELECT …"` pays 0.5 ms
of process start for the same round trip. The ratio is meaningless as an
engine comparison — sqlb's whole workload (start + open + parse + query)
completes in well under a millisecond.
‡ index-range is process-start + parse floor (~0.5 ms of the 0.8 ms), not
engine work.

## Where the wins are

- **Nine of eleven workloads are faster than the SQLite C library through
  its Python client**: insert-autocommit (0.24x), index-insert (0.31x),
  delete-all (0.49x), update-all (0.74x), index-update (0.72x),
  point-lookup (0.68x), insert-txn (0.76x), scan-sorted (0.87x),
  scan (0.88x).
- **index-point (1.22x)** — the last engine-level gap: ~4000 row fetches
  through the index at ~0.2 µs/fetch of interpreted per-row cost.
- **index-range (3.16x), open+query** — process-floor bound; the engine
  work is already at SQLite's level.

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

- **insert-txn (0.76x)** — the honest engine-vs-engine number: same
  parse→b-tree→pager path, no fsync asymmetry inside the transaction.
  sqlb wins on shipped-default SQLite (binary-searched descents, zero-clone
  page navigation, PGO); SQLite-with-journal-OFF (zero durability work) is
  still ahead at 33.6 ms vs 42.3 — the residual is interpreter-style
  execution and `Vec` churn where VDBE uses preallocated program registers.
- **insert-autocommit (0.24x)** — see the durability matrix: this row
  measures *durability policy*, not engine speed. sqlb's one fdatasync per
  commit beats SQLite's journal dance; against journal-OFF SQLite (zero
  fsyncs) sqlb's honest fdatasync loses, as it must.
- **scan / scan-sorted (0.88x / 0.86x)** — sqlb materializes every row as
  `Vec<Value>`, formats each cell straight into the output buffer
  (`value_push_into`: Int/Text cells cost zero allocations) and buffers the
  output; SQLite's `fetchall` builds C tuples without formatting at all —
  sqlb wins anyway because its b-tree read path is cheaper. The f64 float
  renderer fast path (optimization 15) is what flipped this workload.
  ORDER BY id needs no sort: rowid-alias ascending order *is* the b-tree
  scan order, and the planner skips the sort for it (same for SQLite's
  streaming of the INTEGER PRIMARY KEY).
- **point-lookup (0.68x)** — `WHERE id = K` on the INTEGER PRIMARY KEY
  alias is a rowid b-tree descent on both engines (sqlb: `narrow_scan` →
  `seek_ge`, one page touch per level). sqlb's per-probe cost is lower
  because the Python client pays FFI per `execute`; the sqlb CLI parses in
 -process.
- **index-point (1.20x)** — 200 probes through `CREATE INDEX ix ON t(n)`
  (~20 matching rows each, so ~4000 row fetches): sqlb descends the index
  b-tree (binary-searched cells), seeks the table row, formats. This is
  the last engine-level gap — ~0.2 µs/fetch of interpreted per-row cost
  (record decode + `Vec<Value>` + narrow_scan glue) where VDBE memmoves.
- **index-range (3.74x‡)** — `n >= 400 AND n <= 410` is a *bounded* two-sided
  index scan (`index_scan_between`): the walk prunes subtrees below `lo`,
  collects through `hi` and stops at the first key above it — 220 candidate
  rows instead of the ~12000 an unbounded `>=` scan would fetch. At 0.9 ms
  total, ~0.4 ms of it is process start + parse: the engine work is at
  SQLite's floor; the ratio cannot go much lower for a short-lived CLI
  process against an in-process C call.
- **update-all (0.68x) / delete-all (0.49x)** — sqlb's WHERE-less literal
  UPDATE takes the fused path: one tree walk rewrites every record in
  place (decode → replace field → re-encode → rebuild leaf), with a
  repair pass for leaves whose new records grew past the free space.
  DELETE-without-WHERE on an index-less table takes the truncate fast
  path (free every page but the root, O(pages) like SQLite's truncate
  optimization). Both beat SQLite end to end because the comparison now
  includes SQLite's commit: its journal write + `synchronous=FULL` fsyncs
  cost ~12 ms on these workloads — more than sqlb's entire run (dirty pages
  + one `fdatasync`, no journal). sqlb's engine work alone (9.6 ms vs 3.5 ms
  exec-only for update-all) is still the per-row interpreted cost; the
  durability design more than pays for it.
- **index-update (0.71x)** — `UPDATE t SET n = 42` on an indexed column.
  sqlb detects the bulk case (WHERE-less, all non-inert indexes non-unique,
  SET hits an indexed column) and takes the fused table rewrite plus the
  index rebuild: reset each touched index and re-insert via the held-leaf
  append builder — no per-row index ops at all. Unique indexes keep the
  row-by-row path so swap-conflict semantics match SQLite (a two-row key
  swap must fail). 17.8 ms end to end for 20k rewrites; SQLite's journal
  commit puts it at 25.2 ms.
- **index-insert (0.33x)** — 2k inserts *with* index maintenance; sqlb wins
  because the Python client pays FFI per statement while the sqlb CLI parses
  in-process, and SQLite's final journal commit is inside the timed script.
  Index descents are binary-searched, so even pathological same-key bulk
  inserts are linear.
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
14. **Cell-copy fast paths** (`blood profile --alloc` on one INSERT showed
    the split/rebuild path copying every cell three times): `layout_page`
    and `layout_page_ix` cloned every cell twice (once to read its length,
    once to copy it into the page) — both passes now index the cells
    directly; the extract helpers and `read_ix_record` zero-filled a Vec
    per cell and byte-copied into it — now a single `page[a..b].to_vec()`.
    insert-txn 50.7 → 44.5 ms, index-update 20.0 → 17.6 ms (same-config
    PGO A/B, -12%). (`insert_cell_at` keeps its clones: Blood cannot move
    elements out of a list under a conditional, and its cost is amortized —
    one list per split.)
15. **f64 fast path for float rendering** (`real_round15_fast`): the scan
    workload's allocation profile showed SQLite's %.15g renderer — exact
    decimal digits of the binary value via BigInt — costing 296 ns per
    REAL, 87% of it the BigInt power/multiply chain, and REALs being 47%
    of the whole scan. The 15-significant-digit rounding now happens in
    f64 arithmetic: the candidate decimal exponent comes from the binary
    exponent and is verified by the scale of `a·10^(15-e0)` (only the
    correct exponent lands in [10^14, 10^15)); the rounding decision
    carries a 2-ulp boundary band around frac = 0.5 — outside it the f64
    error provably cannot flip the decision, inside it the exact BigInt
    path takes over (and remains the only path outside the fast range).
    329 → 76 ns per value; scan 14.3 → 10.9 ms — parity with SQLite's
    fetchall. Verified by a fuzz test comparing both paths over 400k
    doubles (bench-shaped values, all binades, rounding/guard edges):
    zero mismatches. The exact implementation stays in-tree as the oracle
    (`real_to_text_exact`).
16. **Batch-split piped scripts**: a piped script went through the REPL's
    line loop — accumulate into `pending`, rescan the whole accumulation
    for completeness per line (O(n²) on a script of incomplete statements),
    per-line dispatch. Non-tty stdin now reads the whole script, splits it
    once with the same quote/comment-aware scanner, and runs each chunk with
    its own error isolation — byte-identical behavior across nine script
    classes (multi-line statements, mid-script errors, unterminated tails,
    comments, multi-line strings), ~5-10% off multi-statement scripts, and
    the O(n²) accumulation pathology is gone by construction. (The tty REPL
    is unchanged.)
17. **LTO tested and rejected** (measurement note): `--lto=full`/`--lto=thin`
    on top of PGO looked like a win in a sequential A/B (all-PGO runs then
    all-LTO runs — window drift flipped the verdict), but an interleaved
    A/B shows LTO-full *costs* 15% on insert-20k and ~10% on index-update
    (aggressive cross-unit inlining bloats the hot write paths) while
    gaining only ~4% on scan. The build stays `--release --pgo use=`.
    Lesson recorded the hard way: **A/B benchmarks must interleave** —
    sequential blocks on this box drift 10-20% within minutes.
18. **C API (cdylib) — and the engine bug it found**: `src/capi.blood`
    exposes sqlb as a shared library (opaque handles, exec-with-errmsg,
    result accessors; strings out through caller buffers — see
    ARCHITECTURE.md "C API"). Building it surfaced a real correctness
    bug: **DDL statements did not autocommit**. The DML path commits per
    statement, but the four DDL branches of `run_stmt` returned without
    one — their dirty pages (the `sqlite_master` row, index b-tree pages)
    rode in the page cache until the next DML committed them. A
    `BEGIN…ROLLBACK` after a DDL then wiped the cache (rollback clears
    *all* dirty pages, by design — safe only once DDL is committed) and
    the DDL was lost from the file. The batteries missed it because
    close-time commit normally rescued the pages; the C API's
    exec-per-script kept DDL uncommitted across scripts and a rollback
    exposed it (an index vanished; found by strace: the index page and
    the cookie=2 header were written at *close*, not at CREATE INDEX).
    Fix: DDL commits like DML (skipped inside an explicit transaction).
    Regression test: `blood test` "DDL survives a following
    BEGIN/ROLLBACK". DDL is rare, so the extra commit is noise on the
    benchmarks; the CLI is unaffected in practice (close always commits).

Per-statement cost breakdown (release build, 20k-statement scripts):
tty REPL machinery (line scan, accumulation, statement split) ~0.1 µs —
piped scripts skip it entirely (batch-split path);
parse ~0.5 µs (INSERT text); page-cache round trip (get → edit → put,
4 KB) ~0.08 µs. The rest of a ~2.1 µs INSERT is record encode + b-tree
surgery + dirty tracking spread over many small operations — there is no
single dominant term left on the write path.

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
- **The SQLite side of write workloads is timed through its commit.**
  pysqlite defers the commit, so timing `execute()` alone hides the journal
  write + fsync that dominates a write transaction's tail (~12 ms for the
  20k-row UPDATE/DELETE here — more than sqlb's whole run). The harness now
  ends the clock after `c.commit()` for update-all, delete-all and
  index-update; for read-only scripts it is a no-op. (An earlier harness
  version timed execute() only, which made sqlb look 3-5x *slower* on
  delete-all/update-all when it is in fact 1.5-2.6x faster end to end.)
- One sqlb run = one process (open + schema load amortized over the whole
  script); one SQLite connection is held open across its statements — the
  same amortization.

## What would close the remaining gaps

Nine of eleven workloads already beat SQLite-through-CPython. What is left:

1. **In-place cell editing / a leaner row path** (fetch a record without
   the full decode → `Vec<Value>` round-trip) — index-point 1.20x is the
   last engine-level gap: ~0.2 µs/fetch of interpreted per-row cost over
   ~4000 fetches.
2. **VDBE-style compiled statements or a bytecode cache** — insert-txn
   0.76x and every per-statement path: parse is ~0.5 µs of a ~2.1 µs
   INSERT (see the cost breakdown above), so a reused plan is the largest
   single lever left on the write path.
3. **Long-lived process / server mode** — open+query and every per-process
   floor (index-range's ~0.5 ms of start+parse).
4. **Journal or WAL** — crash-rollback durability parity (a correctness
   feature, not speed; WAL would also help concurrent readers). Note the
   trade is already visible in the numbers: sqlb's journal-free single
   `fdatasync` is exactly why the commit-heavy workloads (autocommit,
   update-all, delete-all, index-update) come out ahead.