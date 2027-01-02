This is a Blood package (`package.blood` + `.blood` files).
Run `blood guide` for syntax/laws, `blood guide std` for typed stdlib signatures, and `blood guide list` for all topics.
Run `blood check` and `blood test` after edits (both auto-sync disk).

sqlb project notes:

- Gate before committing: `blood check`, `blood lint` (0 findings), `blood test` (all
  tests), `blood build --release`. External correctness batteries live in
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
  `sqlb_reset`/`sqlb_finalize`; one prepared per connection) + result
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
  quirk above it). (4) The frame checksum is a per-BYTE loop in Blood
  (~1 ms/commit of the autocommit WAL path) — a u64-word version is an
  open optimization if WAL autocommit ever matters.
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
