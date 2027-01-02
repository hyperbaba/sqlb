This is a Blood package (`package.blood` + `.blood` files).
Run `blood guide` for syntax/laws, `blood guide std` for typed stdlib signatures, and `blood guide list` for all topics.
Run `blood check` and `blood test` after edits (both auto-sync disk).

sqlb project notes:

- Gate before committing: `blood check`, `blood lint` (0 findings), `blood test` (all
  tests), `blood build --release`. `./scripts/test-capi.sh` (C ABI),
  `./scripts/test-crash.sh` (kill -9 batteries, both directions), and
  `./scripts/test-concurrency.sh` (cross-process shm/concurrent-reader
  lanes — in-process fcntl locks never conflict, so only separate processes
  prove the lock lanes). External correctness batteries live in
  `/tmp/opencode/` (integrity_battery.py, stress_battery.py, ixprobe.py, xfinal.py —
  they compare sqlb-written files against CPython sqlite3 in both directions).
- `./scripts/pgo.sh [runs]` is the profile-guided build (instrument → collect →
  merge → `blood build --release --pgo use=`); plain `blood build --release` is
  the default. (LTO was tested and rejected — it costs ~15% on the hot write
  paths; see RESULTS.md entry 17.) Re-run the PGO script after hot-path changes
  — the shipped profile tracks the code it was collected from.
- Benchmarks: `python3 bench/bench.py --runs 5 --rows 20000`; results and the
  optimization history go in bench/RESULTS.md, the showcase table in README.md.
- C ABI surface: `src/capi.blood` (cdylib) — exec + prepared statements
  (`sqlb_prepare`/`sqlb_bind_int`/`double`/`text`/`null` (1-based)/`sqlb_step`/
  `sqlb_reset`/`sqlb_finalize`; one prepared per connection) + a fused bulk
  path (`sqlb_bind_step` = bind a `BindVal` batch and step in ONE entry,
  `sqlb_bind_values` = bulk-bind without stepping; `BindVal` is a flat
  `@repr(C)` struct, kinds are the `@export`ed `SQLB_BIND_*` consts) + result
  accessors. Test it with `./scripts/test-capi.sh` (builds the lib + header,
  runs tests/capi_test.c against CPython-written fixtures, then python
  cross-checks the C-written db). Blood FFI facts learned the hard way while
  building it:
  `@export` fns take no `fails` and no non-extern `needs` (provide services in
  the body); `std.mem.Arena`/`std.Unsafe` are services, not values; a mut-taking
  free fn's call site MUST write `mut <arg>` (convention_mismatch otherwise;
  method receivers pass in place without it); `try_with_box`
  wraps the closure's return in another Option (return a tuple to avoid the
  double wrap); `CStr` returns are frame-arena-backed and only a narrow checker
  shape passes, so strings go OUT through caller `mut [u8]` buffers instead.
  Perf + struct-slice facts (the fused-bind work, RESULTS.md entry 27): every
  `@export` call pays a fixed `std.hot` box-table lookup — measured ~155 ns
  (bare trampoline 4-6 ns; `with_box` no-Option and a shared box are NOT
  cheaper), so a per-index bind+step loop pays it 5x/row and a fused
  bind_values+step call pays it 1x (bulk bind 202 vs 780 ns/row for 4
  per-index binds; full loop 1.3x). In a `[Struct]` slice parameter a
  `CStr` field is rejected ("invalid slice") but a plain nullable
  `std.ffi.Ptr<u8>` is fine — read it with a `std.Unsafe` `Ptr.read_at<u8>`
  byte loop (no bulk read exists; `CStr.to_str` is not reachable from a
  `Ptr`). `@export`ed module consts emit as `#define`s in `--emit-header`,
  and `@repr(C)` structs referenced by an `@export` get their typedef +
  size/align static_asserts emitted automatically (no `abi.C` derive needed —
  and `abi` is pkg/, not bound by default). A 5-run best-of-N A/B read the
  fused loop 0.98x (machine swing); 20 runs settled it at 1.31x — run enough
  trials to reach the fast window.
- More Blood lessons from the statement-cache/prepare work: a tail
  `return f()` on a failing call is rejected — write `return f()?`; `Map.get`
  returns V and RAISES `std.NotFound` (not an Option); `is` pattern bindings
  hold copies (mutate via an explicit local + write-back), while `mut x: T`
  params and `mut conn.field` call sites are the in-place borrow convention —
  that is how `Db.run` mutates the caller's db in a loop; `@derive(Clone)`
  does not exist (non-linear types Clone automatically by their fields);
  catch arms must produce the try block's type (dummy value + code variable;
  an unreachable wildcard after full coverage is rejected); a bare `.Some(..)`
  with no expected type is rejected (annotate the `let`); Vec supports index
  assignment, and lint's `while_push_grow` wants a reserve before a push-growth
  loop (or build with `Vec.filled`).
- Perf trap: never clone a struct holding a GROWING container per call — the
  C API's per-step `Db` clone deep-copied the dirty set and made the step loop
  quadratic in transaction size (7.6 → 21.8 µs/step); borrowing in place made
  it flat (2.5 µs/step). Measure cost curves (block timings), not averages.
- Profile with `blood profile --sample --alloc --bin ./sqlb -- <db> "<sql>"`
  — it found the lean-row-path win directly: 160.5K allocations / 22.5 MiB
  for one 20k-row scan (~8 per row: decode's two Vecs, the row Vec, the
  projection Vec, growth reallocs). Allocation count, not bytes, was the
  cost. `--limit N` caps the site list; `--alloc` alone skips perf (works
  under restricted `perf_event_paranoid`).
- Interleaved A/B beats sequential benchmarking for "did X regress" questions:
  `/tmp/opencode/ab_test.py` alternates two binaries within one window
  (best-of-N each), which cancels the 2-6x machine drift that makes
  sequential ratios lie (both sides must move together for a ratio to hold).
- Crash recovery: `./scripts/test-crash.sh` runs tests/crash_battery.py
  (kill -9 sqlb mid-run → CPython sqlite3 must recover),
  tests/pycrash_battery.py (kill -9 python mid-run → sqlb must recover) and
  tests/server_crash_battery.py (kill -9 the SERVER mid-run → CLI, python
  and a fresh server connection must all recover). The rollback journal and
  WAL mode are both SQLite-format, cross-compatible both directions;
  recovery happens in `Store.open` (journal replay, then wal-index rebuild)
  before the header is read. Both batteries carry WAL lanes.
- WAL lessons (src/store.blood): (1) the append offset is
  `32 + wal_mx * (24 + pgsz)` — the 32-byte wal header sits at the FRONT of
  the file; appending at `mx * fsz` silently clobbers the previous frame's
  page tail and every wal with ≥2 commits fails checksum on read (single-
  commit wals hide the bug — the kill batteries caught it). (2) The db file
  lags `npages` in WAL mode until a checkpoint: reads route through the
  wal index first, and every path that writes the db file (journal commit,
  checkpoint, mode switch) must keep `disk_pages` current — a stale one
  turns post-rollback reads into zero pages. (3) python-sqlite3 quirk,
  reproduced WITHOUT sqlb: a long-lived python connection + externally
  deleted `-wal`/`-shm` (our close-checkpoint does this; python's own
  last-close only deletes when no other connection exists) + a NEW
  connection in the SAME process = "disk I/O error" (the new connection
  reads wal-frame offsets from the stale in-process state against the
  freshly created empty wal). A fresh process is always fine — sqlb's
  one-Db-per-connection model is unaffected; cross-tool WAL checks must
  use separate processes (same rule as the same-process garbage-checksum
  quirk above it). (4) The frame checksum is a per-BYTE loop in Blood —
  but MEASURED (differential stub builds, RESULTS.md entry 26): the WAL
  autocommit path is 99% fdatasync; the checksum loop is ~0% of it (the
  old "~1 ms/commit" estimate was an order of magnitude off). The real
  lever was the fsync COST: fdatasync on a continuously grown wal
  (~3.6 ms) vs on a REUSED one (~2.7 ms) — python's auto-checkpoint
  restarts its wal and got that discount; sqlb now does too (past 1000
  frames: passive fold + fresh header at offset 0, file reused not
  truncated, skipped while a foreign reader holds a shm read lock).
  Consequences learned the hard way: a restart leaves the wal carrying
  only pages commits since it touched — readers must refresh
  `disk_pages` from the db file on the re-recover/walk paths (a stale
  value makes `read_page` reject the file's pages as "beyond it" and
  return zeros); and a PASSIVE fold must bump iChange (the fold grows
  the db file without moving the wal — iChange is the cheap-exit's only
  signal). Also: `Net.listen` fails EADDRINUSE when a TIME_WAIT socket
  holds the port — on kernel 6.8 a TIME_WAIT socket whose local port
  came from a CLIENT connection blocks a reuse-bind on that port
  (SO_REUSEADDR only rescues the listener-inherited case), so test
  harnesses must pick listen ports BELOW the ephemeral range
  (ip_local_port_range); the concurrency battery's free_port does.
- shm / wal-index lessons (src/shm.blood + the store integration):
  (1) fcntl range locks via `std.sys.Fs.lock` are PER-PROCESS: two fds in
  one process never conflict, so lock serialization can only be proven
  across processes (tests/concurrency_battery.py + the cross-process shm
  tests). `RangeExclusive` is the NON-blocking form — contention fails
  `IoKind.WouldBlock` (verified against python's F_SETLK both ways), so
  the writer's lock spins (bounded, then fails busy). `RangeTestExclusive`
  is a non-disturbing probe (F_GETLK-style); after a free probe, unlock
  the byte anyway so an acquiring binding can't leave a lock behind.
  (2) Index frame numbers are 1-based wal POSITIONS: the first frame after
  `old_mx` is `old_mx + 1` (an `old_mx - nframes + 1` underflows on the
  first commit and mis-numbers every later one). Blocks cover frames
  `[iZero+1, iZero+cap]` — iZero is the frame BEFORE the block's first —
  so a commit crossing a block boundary must start `lo` at `z+1`, never
  `z`, or it drags the previous block's last frame in as index 0 and
  underflows (1-in-4096 odds per commit: every small test passed, the PGO
  5000-commit workload hit it — there is a direct boundary test now).
  (3) The wal file is the truth, the `-shm` header is only a change signal
  (iChange/salt): python TRUSTS a valid-but-stale header and hides frames
  past mxFrame from both live and fresh readers (mxFrame==0 forces
  recovery); sqlb's readers walk the wal directly, so a stale index can
  never hide a frame from them — keep it that way. A reader's per-statement
  refresh costs two syscalls (wal stat + 96-byte shm header read) when
  nothing changed; only a real change triggers a wal walk.
  (4) Post-merge state application must know reader vs writer: a pure
  reader replaces header state wholesale from the merged page 1, but a
  WRITER with staged pages must only RAISE fields (npages etc. — its own
  allocations are ahead of the committed header), keep its freelist, and
  NOT overwrite cache copies of dirty pages (their frames are not in the
  wal yet; the coming commit is the later word).
  (5) The CLI's error path must still run `Db.close` — the close-checkpoint
  is the file's last word, and a failed statement must not leave the wal
  uncheckpointed.
  (6) A close-checkpoint's unlink must be atomic against a committer that is
  CREATING a brand-new wal+shm: an exists-check that runs before a foreign
  first commit and an unlink that runs after it eats the new wal unfolded
  (the two-writer lane3 loss — the frames were in the wal, folded by nobody,
  and gone). The shm is the lock file, so the checkpoint creates it if
  missing BEFORE the lock check; the full-delete branch removes it again, so
  a never-writing session leaves no -shm behind. Same lesson from the other
  side: the wal-vanished reset must keep the connection's STAGED pages and
  its allocator state (npages/freelist are ahead of the db file — their
  pops/allocations are not committed yet), or the next commit writes stale
  or zero pages over work already done (lane5 / the staged-transaction test).
  Also: `sqlb serve` validates the db with an open+close up front — that
  close is a FULL close-checkpoint before any client connects, so a fresh
  server can itself be the foreign checkpoint in a two-writer race.
- Machine noise is large (load swings absolute times 2-6x); trust ratios and
  best-of-N, and measure with python subprocess timing rather than shell `date`.
- Server mode (`sqlb serve`, src/server.blood): `std.sys.Net` is the socket
  service — `Net.listen/accept/send/recv_upto/set_nonblocking`, all
  `fails { std.sys.IoError }`. Traps learned building it: (1) an accepted
  socket may come back NON-blocking — `recv_upto` then returns 0 for
  "nothing right now", which a read loop misreads as EOF; force blocking
  (`Net.set_nonblocking(fd, false)`) so 0 means EOF, full stop. (2) Flush
  answers per drained READ BATCH, not per statement: a pipelined batch of
  20k statements left with 20k send syscalls (insert-txn 3.84x); one flush
  per read (~15 syscalls) + a chunked client reader made it 1.21x, and the
  client's per-line `split` of a shrinking buffer was quadratic. (3) A
  statement without a top-level ';' waits for its terminator (REPL
  semantics) — a bench client that forgot the ';' deadlocked against a
  server that was behaving correctly. (4) `try f() catch {..}` (no braces)
  is refused when f's failure should reach the catch — write `f() catch`
  or `try { f()? } catch`. (5) A literal `$` in a string is `$$`, not `\$`.
