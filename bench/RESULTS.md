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
| insert-txn | 20k rows, one transaction; sqlite journal ON | 57.0 | 57.1 | 53.5 | 53.7 | 1.07x |
| | same, sqlite journal+synchronous OFF | | | 35.2 | 35.6 | |
| insert-autocommit | 2k rows, per-statement commit; sqlite journal ON (default) | 10407.4 | 10624.1 | 14101.2 | 14141.3 | **0.74x** |
| | same, sqlite journal+synchronous OFF | | | 20.4 | 20.7 | |
| scan | SELECT * 20k rows (sqlb formats every row) | 7.4 | 7.9 | 11.1 | 11.5 | **0.67x** |
| scan-sorted | SELECT * ORDER BY id (no sort — rowid order is the scan order) | 7.3 | 7.8 | 10.7 | 10.9 | **0.69x** |
| point-lookup | 200 rowid lookups on 20k rows (both: b-tree seeks) | 1.3 | 1.7 | 2.2 | 2.3 | **0.59x** |
| update-all | UPDATE 20k rows (fused bulk rewrite) | 14.4 | 14.7 | 13.4 | 13.6 | 1.07x |
| delete-all | DELETE 20k rows (sqlb: truncate fast path) | 8.6 | 8.8 | 10.4 | 10.6 | **0.83x** |
| index-point | 200 equality probes via INDEX(n) on 20k rows | 6.7 | 7.2 | 5.6 | 5.8 | 1.19x |
| index-range | range scan n in [400,410] via INDEX(n) | 0.8 | 0.9 | 0.2 | 0.2 | 3.52x‡ |
| index-update | UPDATE indexed column on 20k rows (fused rewrite + index rebuild) | 24.8 | 25.1 | 25.4 | 26.2 | **0.97x** |
| index-insert | 2k rows inserted WITH index maintenance | 32.7 | 34.0 | 31.9 | 33.3 | 1.03x |
| open+query | sqlb includes process start (0.5 ms); sqlite is in-process | 0.6 | 0.8 | 0.0 | 0.0 | 14.24x* |
| insert-txn-wal† | 20k rows, one transaction; WAL both sides, close included | 62.6 | 66.1 | 65.2 | 66.3 | 0.96x |
| insert-autocommit-wal† | 2k rows, per-statement commit; WAL both sides, close included | 13199 | 13496 | 9103 | 9219 | 1.45x |

† The WAL rows come from the final (PGO) window, which was fsync-slow for
every commit-heavy row (the journal control read 0.48x there, against its
stable 0.74x). The interleaved A/B — alternating all four sides within one
window, the methodology that cancels the drift — gives the stable numbers:
sqlb WAL autocommit **0.66x of sqlb's own journal path** (6.9 s vs 10.6 s
per 2000 commits), python WAL **0.36x of python's own** (5.1 s vs 14.2 s),
WAL row **1.36x**, journal row **0.74x**. See "WAL mode" below.

Single-commit workloads move ±0.1x with window noise (the SQLite side
swings with it); the journal-phase runs read insert-txn 1.00x /
update-all 1.04x in quieter windows.

\* End-to-end as tools, sqlb wins: a `python3 -c` invocation pays 9.2 ms of
interpreter start before its 0.0 ms query; `./sqlb db "SELECT …"` pays 0.5 ms
of process start for the same round trip. The ratio is meaningless as an
engine comparison — sqlb's whole workload (start + open + parse + query)
completes in well under a millisecond.
‡ index-range is process-start + parse floor (~0.5 ms of the 0.8 ms), not
engine work — the server-mode lane measures the same query at 1.20x (see
below).

## Where the wins are

- **Six of eleven workloads are faster than the SQLite C library through
  its Python client**: point-lookup (0.59x), scan (0.67x), scan-sorted
  (0.69x), insert-autocommit (0.74x), delete-all (0.83x), index-update
  (0.97x). Three more are at parity within window noise: index-insert
  (1.03x), insert-txn (1.07x), update-all (1.07x) — single-commit rows
  that move ±0.1x with window noise.
- The lean row path (entry 21) is what turned the read workloads into the
  strongest rows in the suite: streaming `SELECT` decoding cut the scan
  from 0.89x to 0.67x and point-lookup from 0.73x to 0.59x. The rollback
  journal (entry 19) is what moved the commit-dominated write rows
  (insert-txn, update-all, index-update, index-insert) to parity: both
  engines pay the same journal create/write/fsync/unlink cost there, and
  what remains of sqlb's autocommit lead is its leaner per-commit path.
- WAL mode (entry 23) makes sqlb's own commit path ~34% faster than its
  delete-mode path (one `fdatasync`, no journal file per commit —
  interleaved A/B: 10.6 s → 6.9 s per 2000 commits) — and makes pysqlite's
  autocommit commits faster still (WAL removes delete-mode's journal file
  from both sides: 14.2 s → 5.1 s), which is why the WAL autocommit row
  reads 1.36x: the engine gap, not the durability work, is what is left
  standing. See the WAL rows below.
- **index-point (1.19x)** — the last engine-level gap: ~4000 row fetches
  through the index at ~0.2 µs/fetch of interpreted per-row cost.
- **index-range (3.52x), open+query** — process-floor bound; the engine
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
an 89%-full ext4) costs ~26× that. sqlb now runs the **same sequence**
(entry 19): journal file create → write → `fdatasync` → db pages write →
`fdatasync` → journal unlink. Measured per commit that lands just under
SQLite's ON/FULL row — the autocommit workload's 2000 commits take sqlb
5.2 ms each vs SQLite's 6.8: same durability work, fewer syscalls and no
per-statement client overhead around it. The journal-OFF rows (which
fsync nothing) remain unreachable by design — they trade crash-rollback
for speed.

**Crash-rollback durability (verified, not just implemented):** sqlb's
commit is journal → `fdatasync` → pages → `fdatasync` → unlink; a crash
anywhere leaves a hot journal that the next open replays — by sqlb or by
CPython's `sqlite3` (the format is byte-compatible both directions; the
`kill -9` batteries in `tests/crash_battery.py` / `tests/pycrash_battery.py`
crash each engine at random points and check the other recovers to
`integrity_check` ok with per-transaction-atomic row counts — 23/23 trials).
WAL mode (entry 23) carries the same guarantee in SQLite's wal format —
same batteries, same both-direction recovery, plus sqlb appending onto
python's wal and python recovering sqlb's without a `-shm`. The other
journal modes (`TRUNCATE`/`PERSIST`) and `PRAGMA synchronous` tuning
are out of scope (see ARCHITECTURE.md → Deviations).

## Analysis, workload by workload

- **insert-txn (1.09x)** — the honest engine-vs-engine number: same
  parse→b-tree→pager path, and with the rollback journal both engines now
  run the same one-commit durability sequence (journal → fsync → pages →
  fsync → unlink), so the row is parity: 56.7 ms vs 51.9 (single-commit
  rows move ±0.1x with window noise; quieter windows read 1.00x). The
  library-mode twin (entry 20) measures the same gap with no parse to
  hide behind: 1.40x. SQLite-with-journal-OFF (zero durability work) is
  still ahead at 34.2 ms — the residual is interpreter-style execution
  and `Vec` churn where VDBE uses preallocated program registers.
- **insert-autocommit (0.73x)** — this row measures *durability policy*:
  both engines journal every commit (sqlb since entry 19). sqlb's commit
  is still 1.35x cheaper per cycle (5.2 ms vs 7.1 ms — no per-statement
  python FFI, no VDBE program setup, leaner journal handling); against
  journal-OFF SQLite (zero fsyncs, 19.3 ms total) sqlb's honest journal
  loses, as it must.
- **scan / scan-sorted (0.67x / 0.69x)** — the lean row path (entry 21)
  made these the strongest rows in the suite: `decode_row` builds each row
  as one exact-size Vec (no per-field copies, no growth reallocations) and
  `SELECT *` moves it straight into the output. sqlb still formats every
  cell into the output buffer (`value_push_into`: Int/Text cells cost zero
  allocations) while SQLite's `fetchall` builds C tuples without
  formatting — sqlb wins anyway because its read path is now cheaper per
  row than a C tuple build. ORDER BY id needs no sort: rowid-alias
  ascending order *is* the b-tree scan order, and the planner streams it
  (same for SQLite's streaming of the INTEGER PRIMARY KEY).
- **point-lookup (0.59x)** — `WHERE id = K` on the INTEGER PRIMARY KEY
  alias is a rowid b-tree descent on both engines (sqlb: `narrow_scan` →
  `seek_ge`, one page touch per level). sqlb's per-probe cost is lower
  because the Python client pays FFI per `execute`; the sqlb CLI parses in
 -process, and the lean row path (entry 21) cut the per-row decode.
- **index-point (1.19x)** — 200 probes through `CREATE INDEX ix ON t(n)`
  (~20 matching rows each, so ~4000 row fetches): sqlb descends the index
  b-tree (binary-searched cells), seeks the table row, formats. The lean
  row path (entry 21) removed the allocation churn (1.27x → 1.19x); the
  residual is ~0.2 µs/fetch of interpreted b-tree descent + decode where
  VDBE memmoves — the last engine-level gap.
- **index-range (3.52x‡)** — `n >= 400 AND n <= 410` is a *bounded* two-sided
  index scan (`index_scan_between`): the walk prunes subtrees below `lo`,
  collects through `hi` and stops at the first key above it — 220 candidate
  rows instead of the ~12000 an unbounded `>=` scan would fetch. At 0.9 ms
  total, ~0.4 ms of it is process start + parse: the engine work is at
  SQLite's floor; the ratio cannot go much lower for a short-lived CLI
  process against an in-process C call.
- **update-all (1.02x) / delete-all (0.84x)** — sqlb's WHERE-less literal
  UPDATE takes the fused path: one tree walk rewrites every record in
  place (decode → replace field → re-encode → rebuild leaf), with a
  repair pass for leaves whose new records grew past the free space.
  DELETE-without-WHERE on an index-less table takes the truncate fast
  path (free every page but the root, O(pages) like SQLite's truncate
  optimization). Both used to win big (0.74x / 0.49x) because SQLite's
  journal commit was inside the timed region and sqlb's was not; with
  sqlb journaling too (entry 19), update-all is parity — the two engines
  run the same one-commit sequence over the same pages — and delete-all
  still wins on its leaner truncate path (its journal holds the originals
  of the freed pages, one write + fsync + unlink either way).
- **index-update (0.99x)** — `UPDATE t SET n = 42` on an indexed column.
  sqlb detects the bulk case (WHERE-less, all non-inert indexes non-unique,
  SET hits an indexed column) and takes the fused table rewrite plus the
  index rebuild: reset each touched index and re-insert via the held-leaf
  append builder — no per-row index ops at all. Unique indexes keep the
  row-by-row path so swap-conflict semantics match SQLite (a two-row key
  swap must fail). 23.6 ms end to end for 20k rewrites including the
  journal commit; SQLite's is 26.1 ms.
- **index-insert (0.98x)** — 2k inserts *with* index maintenance into a
  fresh database: the script is three commit cycles (CREATE TABLE,
  CREATE INDEX, explicit COMMIT), and each one now costs a journal
  create/write/fsync/unlink on both engines — that symmetry is the whole
  story (pre-journal this row was 0.31x: sqlb paid no journal, SQLite
  paid three). Index descents are binary-searched, so even pathological
  same-key bulk inserts are linear.
- **open+query** — see the footnote.

## Server mode — the process-floor lane (bench/server_bench.py)

`sqlb serve <db> --port N` keeps the database open and answers SQL over a
socket (protocol: send statements terminated by `;`; answers are
`ROWS <n>` + n lines in the CLI's list mode, `OK`, `CHANGED <n>`, or
`ERR <text>`). A client holds one connection, so repeated queries pay no
process start — the ~0.5 ms floor that dominated index-range (3.52x) and
open+query (14.24x) in the CLI table is gone. Same workloads, same seeds,
same probes as the CLI table; the sqlb side includes a fresh connection
per run (the server opens the Db per connection), pysqlite is in-process.
Bulk rows pipeline (write the batch, read the answers); the rest are one
statement per round trip — the honest cost of a naive client.

| workload | sqlb best (ms) | sqlite best (ms) | sqlb/sqlite | CLI table |
|---|---|---|---|---|
| index-range | 0.39 | 0.32 | **1.20x** | 3.52x‡ |
| scan | 7.0 | 10.9 | **0.64x** | 0.67x |
| point-lookup (req/resp) | 7.7 | 2.3 | 3.41x | 0.59x |
| point-lookup (pipelined) | 1.1 | 2.3 | **0.48x** | — |
| index-point (req/resp) | 13.2 | 5.7 | 2.33x | 1.19x |
| index-point (pipelined) | 7.2 | 5.7 | 1.27x | — |
| insert-txn (pipelined) | 65.7 | 54.4 | 1.21x | 1.07x |
| insert-autocommit | 10563 | 14367 | **0.74x** | 0.74x |
| update-all | 14.1 | 13.1 | 1.08x | 1.07x |
| delete-all | 7.6 | 10.7 | **0.72x** | 0.83x |
| index-update | 23.3 | 25.1 | **0.93x** | 0.97x |
| index-insert | 32.9 | 31.5 | 1.04x | 1.03x |
| connect+query | 0.23 | 0.11 | 2.12x* | 14.24x* |

\* Single-shot rows move with window noise: connect+query read 0.87x /
1.63x / 2.12x across three runs.

Reading of the lane:

- The floor-bound rows are fixed: index-range 3.52x → 1.20x (the residual
  is the interpreted engine plus one round trip), open+query 14.24x →
  ~1-2x. The decomposition was right: the floor, not the engine, was the
  row.
- Wins survive the trip through a socket: scan 0.64x (format-and-ship is
  still cheaper than pysqlite's tuple build), autocommit 0.74x,
  delete-all 0.72x, index-update 0.93x.
- Per-statement RPC costs ~35-40 µs round trip: the request-response probe
  rows (point-lookup 3.41x, index-point 2.33x) pay it 200 times.
  Pipelining — one write, one read burst — removes it: point-lookup 0.48x
  (faster than pysqlite's 200 FFI calls), index-point 1.27x. Client
  discipline is the whole difference.
- What the server does not fix: the write-heavy rows keep the same
  interpreted-engine gap the CLI table shows (insert-txn 1.21x); the wire
  adds a little (answers are formatted and shipped; a pipelined batch is
  one send per drained read, not per statement).

## WAL mode — the commit-path lane (bench.py WAL rows)

`PRAGMA journal_mode=WAL` on both engines; the close-checkpoint is inside
the timing on both sides (sqlb's CLI exits through it; pysqlite's
`close()` does the same), so the durability-complete lifecycle is what is
measured. Same scripts, same seeds, best-of-5 — plus the interleaved A/B
(`/tmp/opencode/ab_wal.py`: all four sides alternate within one window) for
the drift-proof deltas:

| workload | sqlb best (ms) | sqlite best (ms) | sqlb/sqlite |
|---|---|---|---|
| insert-txn-wal (final window) | 62.6 | 65.2 | **0.96x** |
| insert-autocommit-wal (final window) | 13199 | 9103 | 1.45x |
| insert-autocommit-wal (interleaved A/B) | 6925 | 5109 | **1.36x** |

Reading of the lane:

- **WAL makes sqlb's own commit path 34% faster than its delete-mode
  path** (interleaved A/B: 6.9 s vs 10.6 s per 2000 autocommits — one
  `fdatasync`, no journal file create/write/unlink per commit). The same
  A/B measures python's WAL commit at **0.36x of its own journal path**
  (5.1 s vs 14.2 s): delete mode's per-commit journal file was pysqlite's
  dominant commit cost, and WAL removes it from both engines at once.
- That is why the WAL autocommit row reads 1.36x while the journal row
  reads 0.74x: WAL shrinks python's side more than sqlb's (python's
  journal path had more fat), and what remains standing on the WAL row is
  the interpreted per-commit cost — sqlb's parse + byte-loop frame
  checksum (~1 ms/commit) against pysqlite's C commit machinery. The
  checksum word-loop optimization is the known lever (AGENTS.md).
- Single-commit workloads stay at parity: insert-txn-wal 0.96x (1.19x in
  the earlier window — single-commit rows move ±0.1x and more on this
  box). One commit per run means the close-checkpoint cost cancels the
  per-commit fsync saving; WAL pays off where commits repeat.
- The journal control row is unaffected by any of this (0.74x in every
  window ever measured, including the interleaved A/B) — the WAL rows
  are new lanes, not a change to the existing ones.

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

19. **Rollback journal — crash-rollback durability** (correctness first,
    then the numbers above): SQLite's delete-mode journal format,
    reproduced byte for byte — 28-byte header (magic, page count -1,
    nonce, sector/page size) padded to a 512-byte sector, then one record
    per dirty page (`[4B pgno][original page][4B checksum]`, checksum =
    nonce + every 200th byte walking back from N-200, mod 2^32 — verified
    against CPython sqlite3 3.45.1's journals in both directions). The
    whole journal is built at commit time: delete mode never touches the
    db file mid-transaction, so every dirty page's original is still on
    disk — no in-memory staging, no `write_page` changes. Sequence:
    journal create → write → `fdatasync` → db pages + patched page-1
    header → `fdatasync` → unlink. Recovery lives in `Store.open` before
    the header read: a hot journal replays (documented magic, or
    python's zero-string pre-commit header — both accepted), records are
    checksum-validated and replayed until the first torn one, then the
    journal is consumed. `ROLLBACK` needs no journal at all. Verified with
    `kill -9` batteries in both directions (`scripts/test-crash.sh`):
    12 sqlb kills + 11 python kills, every one recovered to
    `integrity_check` ok with per-transaction-atomic row counts, every
    hot journal replayed by the *other* engine. Cost: one extra file
    cycle per commit (~3.5 ms/commit on this disk) — commit-dominated
    workloads converge to parity with journal-ON SQLite (insert-txn
    0.76x → 1.00x, update-all 0.74x → 1.04x, index-update 0.72x → 0.90x,
    index-insert 0.31x → 0.95x) because both engines now do the same
    durability work; autocommit stays a 0.74x win (leaner per-commit
    path), delete-all keeps 0.82x.

20. **Statement cache + bind parameters + the C API's prepare/step path**
    (and two bugs the new benchmarks found):
    - **Statement cache**: the bound-statement path (`Db.run_bound`)
      caches parsed statements per connection, keyed on the exact text (the
      parse is a pure function of the text); a bind loop's identical SQL
      skips the parse on every occurrence after the first. Insertions stop
      at 65536 entries, no eviction (v1). The cache deliberately does NOT
      sit on the plain run()/script path: first measured there, it taxed
      every distinct statement of a script (+0.7 µs per miss — insert-txn
      1.00x → 1.30x) to serve a repetition pattern real scripts do not
      show (SQLite's `sqlite3_exec` does not cache either).
    - **Bind parameters**: `?` parses as `Expr.Placeholder` (0-based, in
      order of appearance) and is resolved to literals before execution —
      affinity, index narrowing and the fused UPDATE paths keep matching on
      `Literal`, unchanged. The engine exposes `Db.run_bound`; the CLI runs
      literal SQL.
    - **C API prepared statements**: `sqlb_prepare` / `sqlb_bind_int` /
      `double` / `text` / `null` (1-based slots, sqlite3_bind_* convention) /
      `sqlb_step` / `sqlb_reset` / `sqlb_finalize` — parse once, bind, step
      many; one prepared statement per connection.
    - **The library-mode bench lane** (`bench/capi_bench.c`, reported by
      `bench/bench.py`): sqlb driven through the C API vs pysqlite's
      cached-statement execute. It immediately paid for itself — the first
      numbers were 3.5x behind on ins-txn, and the cause was **the C API
      cloning the whole `Db` per call**: the clone deep-copies the page
      cache and the dirty set, which grows through a transaction, making
      the step loop quadratic in the transaction size (7.6 → 21.8 µs/step
      over 20k rows; measured in 5k-row blocks). The fix is structural:
      `Conn.db` is a plain field (a failed open leaves a dead `Db` gated by
      `db_ok`), the run paths borrow it in place (`Db.run(mut conn.db, ...)`)
      and the catch arms report through locals. The step loop went flat
      (2.5 µs/step) and the lane went to parity.
    - **The crash batteries found a journal bug**: the journal's "initial
      database size" field must be the ON-DISK page count, not the
      in-memory `npages` (which counts this transaction's unflushed
      allocations). A fresh database's first commit journaled initsize=2
      for an empty file; a crash leaving a zero page 1 + valid journal then
      gave python a contradictory state ("file is not a database") and sqlb
      the same error. Fixed: `journal_write` stats the file for the true
      size; recovery rolls an empty database back to empty (initsize 0 +
      invalid replayed header → truncate to 0 bytes), which `Store.open`
      feeds to the header reader via the recovery's return value. Regression
      test in store_tests.blood; the 80-seed repro loop that found it now
      runs clean (the one remaining anomaly is python leaving a 0-byte
      journal behind — sqlb consumes it on open, as it must).
    - Lane numbers (best-of-5, 20k rows; sqlb's run includes process
      start + open + prepare, pysqlite is in-process from a held
      connection):

      | workload | sqlb best (ms) | sqlite best (ms) | sqlb/sqlite |
      |---|---|---|---|
      | ins-txn-lib — 20k rows, one transaction | 57.7 | 39.6 | 1.46x |
      | ins-autocommit-lib — 2k rows, per-statement commit | 10616.9 | 14216.7 | **0.75x** |
      | point-lib — 2k bound probes via rowid seek | 9.6 | 8.3 | 1.16x |

      The autocommit lane wins like its CLI twin (0.75x): commit cycles
      dominate and sqlb's commit path is leaner. The txn lane (1.46x) is
      the honest engine gap with no parse to hide behind: sqlb's
      interpreted execution is ~1.4x VDBE per insert. point-lib (1.16x,
      after the lean row path — entry 21) carries the documented
      process-start asymmetry.

21. **The lean row path — streaming SELECT** (profile-guided: `blood
    profile --alloc --bin ./sqlb` on a 20k-row `SELECT *` showed 160.5K
    allocations / 22.5 MiB for one scan — ~8 per row: the record decode's
    two Vecs, the row_values Vec, the projection Vec, growth
    reallocations, the per-row record copy. At ~50-100 ns per alloc/free,
    allocation *was* the scan):
    - `record.decode_row` decodes a record straight into a table-width
      row: one exact-size Vec (no growth reallocations), one pass over the
      serial types, rowid-alias column filled from the rowid — replacing
      the decode → row_values round trip (two Vecs + a per-field copy per
      row).
    - `exec_select` streams: no-ORDER-BY queries (and ORDER BY on the
      rowid alias ascending — already the scan order) decode → filter →
      project row by row; `SELECT *` in column order moves the decoded row
      straight into the output (no per-column clones); LIMIT ends the scan
      at the last wanted row. ORDER BY on other columns keeps the
      materialize + sort path.
    - Results (interleaved A/B, old vs new, same window): scan 0.739x,
      scan-sorted 0.721x, index-point 0.897x, index-range 0.922x, writes
      flat (0.98-1.07x). Bench ratios: scan 0.89x → **0.67x**,
      scan-sorted 0.91x → **0.69x**, point-lookup 0.73x → **0.59x**,
      index-point 1.27x → 1.19x. The read rows are now the strongest in
      the suite; index-point's residual is interpreted b-tree/decode cost
      per fetch, not allocation.

22. **Server mode — `sqlb serve`, the process-floor lane** (the menu item
    the index-range decomposition pointed at: ~64% of its 3.5x was process
    start, not engine):
    - `src/server.blood`: a line-protocol TCP server. Statements complete
      at a top-level ';' (the REPL's scanner); answers are `ROWS <n>` + n
      lines (the CLI's list-mode formatting), `OK`, `CHANGED <n>`, or
      `ERR <text>` (the CLI's error wording — `Db.try_run` /
      `Db.open_friendly` / `push_rows` in db.blood are now the single
      source of truth for user-facing text, shared with the CLI; the CLI
      cross-check compares server answers against CLI stdout/stderr/exit
      codes and they match on every statement class).
    - One connection at a time, each with its own Db: a second connection
      never inherits an uncommitted first one, and a connection killed
      mid-write leaves its journal for the next open to roll back
      (tests/server_crash_battery.py, wired into scripts/test-crash.sh:
      0 failures; hot journals recovered by the CLI, by python, and by a
      fresh server connection alike).
    - The two traps the protocol work flushed out:
      - The accepted socket must be forced blocking
        (`Net.set_nonblocking(client, false)`): a reactor-style service may
        hand out a non-blocking socket where recv's 0 also means "nothing
        right now" — serve_conn read that as the peer's EOF. (The other
        half of that mystery was a test client that forgot the ';': an
        incomplete statement waits for its terminator, exactly like the
        REPL — the server was right.)
      - Answers flush per READ BATCH, not per statement: a pipelined batch
        of 20k INSERTs left with one send syscall per statement
        (insert-txn 3.84x); one flush per drained read (~15 syscalls) plus
        a chunked client reader (per-line splitting of a shrinking buffer
        was quadratic) brought it to 1.21x, and scan 2.42x → 0.64x.
        Request-response latency is unchanged: one statement per read
        still flushes immediately.
    - Results (bench/server_bench.py, table above): index-range 3.52x →
      1.20x, open+query 14.24x → ~1-2x, scan 0.64x, autocommit 0.74x,
      delete-all 0.72x, index-update 0.93x; pipelined probe batches beat
      pysqlite outright (point-lookup 0.48x). Request-response probe rows
      pay ~35-40 µs of round trip per statement — the option to pipeline
      is the whole difference.

23. **WAL mode — `PRAGMA journal_mode=WAL`** (the durability menu item,
    option 1). The commit path folds delete mode's journal
    create/write/fsync/db-write/fsync/unlink cycle into a single append +
    `fdatasync` to `<db>-wal`, in SQLite's exact frame format:
      - Format derived empirically + from the 3.45.1 source, then
        byte-verified: 32-byte header (magic `0x377f0682`, version
        3007000, pgsz, ckpt seq, salts, checksum over bytes 0-23 seeded
        (0,0)); frames `[pgno][nTruncate][salt1][salt2][ck1][ck2][page]`;
        checksum = cumulative chain (s0 += w + s1; s1 += w + s0 per
        8-byte LE word) over frame hdr bytes 0-7 + the whole page, seeded
        from the header checksum and continuing across frames. Every value
        checked against python-written files before a line of sqlb code.
      - Recovery at open (before the header is read): validate header →
        walk frames (salt, pgno, checksum chain) → stop at the first
        invalid frame → the last `nTruncate != 0` frame is the visible
        commit; trailing frames of a crashed transaction stay invisible.
        The writer then appends AT that frame count, overwriting the stale
        tail — the same restart semantics as sqlite's walRestartLog.
      - Reads route through the in-memory wal index (rebuilt at open)
        before the lagging db file; `disk_pages` tracks what the file
        actually holds (the two differ until a checkpoint — a stale
        counter turned post-rollback reads into zero pages in testing).
      - Close runs the checkpoint: committed frames → db file, truncate,
        `fdatasync`, remove `-wal`/`-shm`. The file is self-contained for
        the next opener (CLI, python, or a fresh server connection), the
        way sqlite's last-close checkpoint leaves it.
      - `PRAGMA journal_mode` (read: one row; write: WAL/DELETE) is the
        interface; the mode is persistent (header bytes 18/19), the switch
        commits the page-1 header synchronously like python's, and
        DELETE switches back through a checkpoint. No `-shm` is written
        (single-writer v1; python rebuilds the index from `-wal`), no
        auto-checkpoint.
    - Two bugs the work surfaced, both caught by the kill batteries:
      appending at `mx * fsz` instead of `32 + mx * fsz` (the header sits
      at the FRONT of the file) clobbered the previous frame's page tail —
      every multi-commit wal failed checksum on read, while single-commit
      wals (all the in-package tests) stayed green; and the missing
      `disk_pages` maintenance above.
    - Cross-tool verification, both directions: python's hot wal (with its
      `-shm`) recovers in sqlb — committed transactions visible, the
      in-flight one invisible — and sqlb appends its own commits onto the
      same file (salts + checksum chain continue); sqlb's wal (no `-shm`)
      recovers in python. `kill -9` batteries gained WAL lanes in both
      directions (tests/crash_battery.py, tests/pycrash_battery.py): 40
      crash trials, 0 failures. One python-sqlite3 quirk found on the way,
      reproduced WITHOUT sqlb: a long-lived python connection + externally
      deleted `-wal`/`-shm` + a new connection in the SAME process reads
      wal-frame offsets from stale in-process state and fails with
      "disk I/O error" — a fresh process is always fine, so sqlb's
      one-connection model is unaffected.
    - Results (bench.py WAL rows + the interleaved A/B): insert-autocommit
      — sqlb's own commit path gets ~34% faster than its delete-mode path
      (interleaved A/B: 10.6 s → 6.9 s for 2000 commits: one fsync, no
      journal file); but WAL removes delete-mode's per-commit journal file
      from PYTHON too, and pysqlite drops further still (14.2 s → 5.1 s,
      0.36x of its own journal path), so the row reads 1.36x — what
      remains is the interpreted per-commit cost (parse + the byte-loop
      frame checksum, ~1 ms/commit) against pysqlite's C commit.
      insert-txn-wal stays at parity (0.96x final window, 1.19x earlier —
      single-commit rows move; one commit per run, so the
      close-checkpoint cost cancels the fsync saving). The autocommit
      control row is unchanged (0.74x in every window, A/B included).

24. **The `-shm` wal-index — concurrent readers, live commits** (the
    concurrency menu item). sqlb now writes SQLite's shared-memory
    sidecar on every WAL commit and reads foreign commits live, so a
    python connection (or a second sqlb process) sees sqlb's commits
    without reopening — and sqlb sees theirs the same way.
      - Format derived from the 3.45.1 source, then byte-verified against
        python's `-shm` in both directions: 48-byte header in two copies
        (writer writes copy 1 then copy 0; readers read 0 then 1 and retry
        on a mismatch), 32 KiB index blocks (4096 u32 pgno mapping + 8192
        u16 hash slots), frame f in block (f+33)/4096, hash `(pgno*383)
        & 8191` with linear probe. All values NATIVE byte order (unlike
        the wal/db): the salts are raw byte copies of the wal's big-endian
        fields, the frame checksums plain LE stores. Two python-verified
        subtleties: the aCksum covers bytes 0-39 with the same
        walChecksumBytes algorithm, and a header mid-write (copies
        differing) is resolved by the larger iChange.
      - **No mmap** (deliberate): the writer pwrite's blocks + header,
        the reader keeps a materialized page map and uses the shm header
        only as a change signal. This avoids the linear-Fd/mmap lifecycle
        entirely and makes a stale index harmless — the wal file is the
        truth on every read path.
      - Writer, per commit, under the shm write lock (fcntl byte 120,
        interoperable with python's — verified both directions): catch up
        with foreign frames by walking the real wal (not trusting the
        index — see below), append the frames, `fdatasync`, clean the
        touched blocks of a crashed writer's remnants, add this commit's
        index entries (whole-block read-modify-write), publish the header
        (copy 1 then copy 0). `RangeExclusive` turned out to be the
        NON-blocking form (contention fails WouldBlock — verified against
        python's F_SETLK both ways), so the lock spins: a million bounded
        attempts, then the commit fails busy.
      - Reader: a per-statement refresh (autocommit only — a transaction
        is a snapshot). The cheap exit is TWO syscalls (one stat of the
        wal + one 96-byte read of the shm header): the wal size and the
        shm iChange/salt are the change signals; only when something
        changed does the reader walk the new frames (checksum chain
        continues from the last commit). A vanished wal (a foreign
        close-checkpoint folded it away) resets the view to the db file.
      - Close-checkpoint now probes the shm read locks (bytes 123-127,
        F_GETLK-style, non-disturbing): readers present → PASSIVE
        checkpoint (fold the frames in, keep wal+shm, set nBackfill);
        none → the old full delete. sqlb's own readers need no lock —
        the vanished-wal path covers them.
      - **python's trust model, measured** (the experiments that shaped
        this): a valid-but-stale shm header (mxFrame rewound) hides
        frames past mx from BOTH a live python reader and a fresh python
        connection — python trusts the header, not the wal size (an
        mxFrame==0 header does trigger full recovery). python's own
        writers catch up via read-transaction snapshots +
        SQLITE_BUSY_SNAPSHOT on a moved header. sqlb is immune on both
        sides by construction: its readers walk the wal directly (a test
        rewinds the shm header to mx=0 and the reader still sees every
        row), and its writers walk real frames under the lock — so a
        sqlb commit never clobbers frames a recovery would have found,
        which the naive "fresh because my state is empty" would.
      - Five bugs the work surfaced: (1) the index frame numbers are 1-based
        wal positions — `old_mx - nframes + 1` underflowed on the first
        commit and mis-numbered every later one (the wal-index entries
        never landed; caught by a per-commit shm dump against python's
        reader); (2) blocks cover frames [iZero+1, iZero+cap] — a commit
        crossing a block boundary dragged the previous block's last frame
        into the new block as index 0 (underflow trap at 1-in-4096 odds per
        commit; every in-package test passed, the PGO WAL workload's
        5000-commit run hit it mid-profile — there is now a direct
        boundary-crossing test); (3) the reader's post-merge header refresh
        clobbered a WRITER's in-transaction state (npages back below its own
        allocations, freelist reset, staged pages overwritten from the
        cache) — writer mode now only raises fields and keeps the
        freelist + dirty-page cache copies; (4) the reader never opened
        the shm fd, so its iChange signal was dead code; (5) the CLI's
        error path returned before `Db.close`, skipping the
        close-checkpoint on a failed statement.
      - Results (interleaved old-vs-new A/B, `/tmp/opencode/ab_shm.py` +
        `ab_shm_read.py`): WAL autocommit 2000 commits 1.023x (7.05s vs
        6.89s — the 32 KiB block read-modify-write per commit is the
        feature's cost; sqlite does the same indexing in-mmap), journal
        mode 0.995x (the refresh is a field check outside WAL), and the
        reader overhead on a live-wal point-select loop (server mode,
        5000 selects) 1.420x — +1.2 µs/statement, the two-syscall floor
        of the cheap exit; on any statement that does real work the
        percentage amortizes away. The sqlb-vs-python WAL rows are
        unchanged within noise (the +2.3% commit cost is below the
        single-window band).
      - Verification: 7 in-package shm tests (header round-trip, python's
        wal-index validated field-for-field, index geometry, block-boundary
        crossing, write-lock serialization across processes, read-lock
        probe semantics), 3 store tests (live reader, two-writer merge
        through a transaction, stale-index immunity), and a new
        cross-process battery (tests/concurrency_battery.py, 4 lanes:
        sqlb-writes/python-reads-live, python-writes/sqlb-reads-live, two
        sqlb servers alternating writes, passive close under a python read
        transaction). All crash batteries, the C API suite and the external
        integrity/stress/cross-check batteries stay green.
      - v1 limits, deliberately out: no auto-checkpoint (the wal grows
        until a close or a foreign checkpoint — since superseded: entry
        26 added it), no read marks (a long
        snapshot can be invalidated by a restart checkpoint — the
        vanished-wal path covers the delete case), concurrent writers to
        the SAME page are last-writer-wins (python would return
        SQLITE_BUSY_SNAPSHOT and let the app retry; sqlb v1 has no busy
        handler), and the server still serves one connection at a time.

25. **The close-checkpoint race — committed frames, staged pages** (a
    correctness fix the two-writer lane of the concurrency battery forced;
    it failed ~25% of trials on the PGO build and 0% after).
      - The bug: a close-checkpoint's `exists(shm)`/`exists(wal)` prologue
        can run before another connection's FIRST commit creates the
        wal+shm, and its `Fs.remove` after — so the checkpoint folds
        nothing and unlinks a wal it never saw. The frames are gone: the
        writer's next refresh finds the wal vanished, resets to the db
        file (which never got them), and rebuilds on top — the first
        commit's row is lost from every view (lane3: ids started at 2).
      - The fix: the shm is the lock file, so the checkpoint creates it if
        missing BEFORE the lock check — lock → refresh → fold → unlink is
        now atomic against `wal_commit` (which holds the same lock from
        catch-up to publish). The full-delete branch removes the shm
        again, so a session that never writes leaves no `-shm` behind.
      - Same root, other side: the wal-vanished reset did `cache.clear()`
        + a wholesale db-file reload — destroying the connection's STAGED
        pages (uncommitted edits) and its allocator state. A writer caught
        mid-transaction by a foreign unlink lost its staged work (or,
        worse, committed zero pages over it). The reset now keeps the
        dirty pages' cache entries and — because its freelist pops and
        allocations are ahead of the db file — its npages/freelist (the
        foreign allocator changes since the last refresh are lost: v1's
        last-writer-wins semantics). The commit's cache-miss fallback now
        reads the committed page instead of zero-filling, so a reset can
        never silently write holes.
      - Diagnosis notes: `sqlb serve` validates the db with an
        open+close up front — that close is a FULL close-checkpoint before
        any client connects, and it (plus the readiness-probe connection,
        whose processing the kernel backlog delays) is the "stray"
        deleter in the two-writer race. Per-process stderr interleaving
        (buffered eprintln vs raw write(2) traces) made the logs lie about
        ordering; the fix was found by reasoning from `wdel=true` +
        `pages=0` + no intervening refresh, then confirmed with a
        40-trial reproducer that failed ~25% before and 0% after.
      - Verification: the reproducer (25%-fail before, 0/40 after), a new
        store test (a 100-row staged transaction survives a foreign
        full-checkpoint unlink — fails when the keep-dirty logic is
        disabled, passes with it), and a 5th battery lane (staged
        transaction vs foreign full checkpoint, cross-process — fails 3
        checks on the disabled build). The battery now runs 5 lanes.

26. **Auto-checkpoint — the wal restarts, and the commit path gets 15%
    cheaper** (the first optimization after the shm feature; also the
    close of the "u64-word frame checksum" open item, which measurement
    killed).
      - The measurement that set the direction: differential stub builds
        (checksum loop / shm block RMW / fdatasync / patch_fragmentation,
        each stubbed in turn, interleaved best-of-N) showed the WAL
        autocommit path is **99% fdatasync** — 7.16 s → 0.06 s per 2000
        commits with the fsync stubbed; checksum + shm RMW + everything
        else together are ~30 µs/commit. The "~1 ms/commit checksum"
        estimate from the WAL work was wrong by an order of magnitude.
      - Why python's commits were ~30% cheaper than sqlb's at equal
        fsync counts: strace + an LD_PRELOAD fdatasync timer showed
        python's fdatasync averaging 2.7 ms vs sqlb's 3.6 ms — same
        machine, same window. The difference: python's auto-checkpoint
        (1000-frame threshold) RESTARTS its wal — mxFrame=0, bumped
        salts, file REUSED (frames overwrite old ones, size stops
        growing). fdatasync on a reused ~4 MB wal costs ~2.7 ms; on a
        continuously grown 16 MB wal, ~3.6 ms. With
        `PRAGMA wal_autocheckpoint=0`, python's mean jumped to 3.63 ms —
        exactly sqlb's — proving the mechanism.
      - What sqlb got: past 1000 frames, a commit folds the wal into the
        db file (passive checkpoint) and restarts it — fresh header at
        offset 0 (bumped seq, new salts: a same-salt restart would let a
        cached view ride stale frames the checksum chain accepts), index
        reset, state to fresh. The file is reused, never truncated (that
        is the point). Skipped while a foreign reader holds a shm read
        lock (a python read transaction may still ride the old frames);
        the next commit retries. Interleaved A/B: **0.850x** on the 2000-
        commit workload; the sqlb-vs-python ratio moved 1.40x → 1.19x.
      - The bug the new test caught: a live reader opened before the run
        saw only 500 of 1200 rows. After a restart, the wal carries only
        the pages commits since the restart touched; the rest live in the
        db file the fold just wrote — but the reader's `disk_pages` was
        still its open-time value (1), so `read_page` rejected the db
        file's pages as "beyond it" and returned zeros. Fixes: the
        re-recover and walk paths now refresh `disk_pages` from the db
        file (one stat), and a PASSIVE fold re-publishes the shm header
        with a bumped iChange — the fold grows the db file without moving
        the wal, and iChange is what a reader's cheap exit keys on, so a
        foreign passive fold must not be skippable.
      - Also fixed, found by the same hunt: `sqlb serve` died at startup
        ~2% of the time with a bare `std.sys.IoError` — `Net.listen`
        fails EADDRINUSE when a TIME_WAIT socket holds the port number.
        On kernel 6.8, a TIME_WAIT socket whose local port came from a
        CLIENT connection blocks a reuse-bind on that port (SO_REUSEADDR
        only rescues the listener-inherited case). Test harnesses picking
        listen ports in the ephemeral range (32768+) collided with client
        source ports; the battery's free_port now picks below the range,
        and a listen failure prints `cannot serve <db> on <addr>` instead
        of the bare error. (The other "hangs" from this hunt were the
        ad-hoc scripts' own: statements sent without the trailing newline
        wait forever, correctly, per REPL semantics.)
      - Verification: a new store test (1200 inserts: bounded wal, live
        reader across restarts, self-contained file), a 6th battery lane
        (same shape, cross-process, python reading live through every
        restart), and the full gate on the PGO build. Full bench after:
        the WAL autocommit lane read 0.20x in one window (the disk was
        unusually kind to sqlb's runs — fsync-dominated lanes swing
        minutes-to-minutes); interleaved verification in a later window:
        **0.87–0.97x, best 0.909x** — from 1.36–1.40x slower than
        pysqlite to parity-or-ahead. The other lanes moved within their
        historical bands (scan 0.67x, point 0.70x, txn rows 1.12–1.14x).

27. **The fused bind+step C API path — one library entry per row, 1.3x on
    the prepared-statement loop** (the first optimization aimed at the C
    ABI; the engine itself was untouched).
      - The measurement: every `@export` call is a separate entry into the
        Blood runtime and pays a fixed `std.hot` box-table lookup. A phase
        bench (trampoline vs box floor vs a real bind) put the bare trampoline
        at **4-6 ns** and the box lookup at **~155 ns** — `with_box` (no
        Option) was no cheaper (200 ns), and a shared box no faster (156 ns),
        so it is the lookup itself, not the wrapper. A per-index bind+step
        loop therefore pays that five times per row (4 binds + step) ≈
        825 ns/row — most of the gap between sqlb's library mode and an
        embedded C engine on write-heavy loops (ins-txn-lib read 1.47x while
        the CLI's parse-per-statement insert-txn read 1.13x: the C API's
        per-call crossings, not the engine, were the difference).
      - What was added: `sqlb_bind_step(db, vals, n)` binds a whole batch of
        `BindVal` slots and steps in ONE entry (the shape pysqlite's
        `execute(params)` / PDO use), and `sqlb_bind_values(db, vals, n)`
        bulk-binds without stepping. `BindVal` is a flat `@repr(C)` struct
        (idx, kind, ival, dval, `const uint8_t *text`) — `--emit-header`
        emits the typedef and the `SQLB_BIND_*` kind constants from the
        `@export`ed consts automatically. The per-index API is unchanged and
        remains the bind-once/step-many path. A text bind reads the C string
        with a `std.Unsafe` byte loop (a `CStr` field is rejected in a struct
        slice; a plain nullable `Ptr<u8>` is not).
      - Measured (interleaved, best-of-N, same window): bulk `bind_values`
        alone is **202 ns/row vs 780 ns/row** for four per-index binds
        (**3.86x**, 578 ns saved on the binds alone); the full fused
        bind+step loop is **1.306x** (2276 vs 2972 ns/row, 696 ns saved —
        the extra over the bind-only delta is cache locality: one box
        session per row keeps the Conn hot). The official bench confirms:
        **ins-txn-lib 1.47x → 1.11x** (sqlb 57.8 ms → 42.6 ms) — library
        mode is now at parity with the CLI's insert path (42.6 vs 41.8 ms;
        the per-call crossings, not the engine, were the gap). point-lib is
        unchanged (1.15x → 1.17x): a point probe is b-tree seek + cell read,
        not box lookups, so there was nothing to win there. The bench now
        drives the fused path.
      - A 5-run A/B first read 0.98x (fused *slower*) — the machine's
        minute-to-minute swing; 20 runs settled it at 1.31x with a stable
        steady state. Best-of-N needs enough runs to reach the fast window.
      - Verification: the C API test gained a bulk-bind section (fused
        insert, bind_values+step, empty-vals-steps-current-binds, NULL-text
        -> empty string, bad-kind/idx error codes, bad handles) and the
        python cross-check now asserts the three bulk rows (including an
        int bound into a TEXT column coming back as text — column affinity
        holds through the bulk path).

## Fairness notes

- The SQLite side of insert-autocommit/scan/lookup pays CPython FFI per
  statement (~2–5 µs); the sqlb side parses in-process. Neither side is
  penalized beyond its real client.
- sqlb's scan numbers include row formatting to list mode (the shell's
  output contract); SQLite's do not format.
- **Both engines journal their commits** (sqlb since entry 19): the
  journal-ON numbers are SQLite's shipped defaults and sqlb's default
  alike; the journal-OFF numbers are the no-durability-at-all floor.
- **The SQLite side of write workloads is timed through its commit.**
  pysqlite defers the commit, so timing `execute()` alone hides the journal
  write + fsync that dominates a write transaction's tail (~12 ms for the
  20k-row UPDATE/DELETE here). The harness ends the clock after
  `c.commit()` for update-all, delete-all and index-update; for read-only
  scripts it is a no-op. (An earlier harness version timed execute() only,
  which made sqlb look 3-5x *slower* on delete-all/update-all — the
  comparison must include both sides' commit work to be fair.)
- One sqlb run = one process (open + schema load amortized over the whole
  script); one SQLite connection is held open across its statements — the
  same amortization.

## What would close the remaining gaps

Seven of eleven workloads beat SQLite-through-CPython, two more are at
parity (the journal equalized the commit-dominated rows). What is left:

1. **A compiled / in-place row path** — the lean row path (entry 21)
   removed the read-side allocation churn (scan 0.67x, point-lookup
   0.59x); what remains is index-point 1.19x, the last engine-level gap:
   ~0.2 µs/fetch of *interpreted* b-tree descent + record decode over
   ~4000 fetches where VDBE memmoves. Closing it means compiled statements
   (item 2) or a leaner fetch loop, not fewer allocations. The write side
   (UPDATE/DELETE/index rebuild) still decodes to `Vec<Value>` and
   re-encodes; in-place cell editing for same-size rewrites is unexplored.
   (The INSERT side was investigated after entry 27 and is *not* the
   problem: instrumenting the b-tree shows 98.4% of sequential inserts land
   in the in-place fast path — extract/split is rare — so the ~1.1x write
   gap is interpreted record-encode + page-write work spread thin, not
   b-tree churn. `blood profile --alloc` cannot see the C API path: it
   needs a Blood main binary to emit the stats, and capi_bench is plain C.)
2. **VDBE-style compiled statements / a bytecode cache** — the statement
   cache (entry 20) removed the parse for repeated text and prepare/step
   covers explicit reuse loops; what remains is the per-statement cost of
   distinct text (parse ~0.5 µs + interpreted execution of a ~2.1 µs
   INSERT) — a compiled plan that skips both is the largest single lever
   left on the write path.
3. ~~**Long-lived process / server mode**~~ — **done (entry 22)**:
   `sqlb serve` removes the process floor (index-range 3.52x → 1.20x,
   open+query 14.24x → ~1-2x, scan 0.64x). What remains in that lane is
   per-statement round-trip cost (pipelining removes it: point-lookup
   0.48x) and the engine gap itself (items 1-2).
4. ~~**WAL**~~ — **done (entry 23)**: `PRAGMA journal_mode=WAL` folds the
   per-commit journal cycle into one append + `fdatasync`, in SQLite's
   exact frame format, cross-compatible both directions including
   `kill -9` crashes. sqlb's own autocommit commit path got ~33% faster
   (10.6 s → 7.1 s per 2000 commits); against python the row reads 1.37x
   because WAL also removes delete-mode's journal file from pysqlite's
   commit (14.3 s → 5.2 s) — the residual is the interpreted per-commit
   cost (items 1-2). Concurrent readers (readers never block the writer)
   would need the `-shm` wal-index and multi-connection runtime, which
   v1 deliberately leaves out.