# sqlb — a SQLite-compatible database engine in Blood

`sqlb` reimplements the core of SQLite (analyzed from
`vendor/sqlite-src-3500000`, SQLite 3.50.0) in the Blood language, with the
same on-disk file format, so databases are interchangeable with real SQLite
(verified against the system `sqlite3` 3.45.1 via Python's `sqlite3` module).

## SQLite source → sqlb module map

| SQLite (C) | sqlb (Blood) | Notes |
|---|---|---|
| `src/util.c` (`sqlite3PutVarint`, `sqlite3GetVarint`) | `src/varint.blood` | 1–9 byte varints; the 9-byte form for values ≥ 2^56 where the last byte carries 8 bits |
| `src/vdbe.c` (OP_MakeRecord), `src/vdbemem.c` | `src/record.blood` | Record codec. **Modern serial types** (3.45+): `2N+12` = N-byte BLOB, `2N+13` = N-byte TEXT (not the historic `13+N`); 0=NULL, 1–6 = 1–8-byte BE two's-complement ints, 7 = BE f64, 8/9 = ints 0/1, 10 = nochange-NULL |
| `src/btreeInt.h` (page layout), `src/btree.c` (`fillInCell`, `btreeParseCell*`) | `src/btree.blood` (page helpers) | File header (100 B, page 1), page headers, cell pointer arrays |
| `src/pager.c`, `src/pcache1.c`, `src/os.c` | `src/store.blood` | File-backed page cache over `pread`/`pwrite`; freelist trunk/leaf pages; commit runs SQLite's delete-mode journal sequence — journal (originals, `fdatasync`) → dirty pages + header (`fdatasync`) → unlink; hot journals replay on open (cross-compatible with CPython sqlite3, both directions). WAL mode (`PRAGMA journal_mode=WAL`): commits append SQLite-format frames to `<db>-wal` (cumulative checksum chain, one `fdatasync` per commit) and the `-shm` wal-index (see next row), page reads consult the in-memory wal index first, and close runs the checkpoint — passive (wal+shm kept, `nBackfill` set) when a foreign reader holds a shm read lock, full (frames → db file, wal+shm removed; the sidecar is created if missing before the write lock is taken, so the unlink is atomic against a committer creating a brand-new wal) otherwise — and past 1000 frames a commit auto-checkpoints and restarts the wal in place (fresh header, reused file: the fsync-cost lever, RESULTS.md entry 26). A per-statement refresh (autocommit only) walks foreign commits into view live: the wal file is the truth, the shm header only a change signal, so a stale index can never hide frames |
| `src/wal.c` (`walIndex*`, `walChecksumBytes`, the shm layout) | `src/shm.blood` | The `-shm` wal-index: 48-byte header in two copies (write copy 1 then copy 0; native byte order; the salts are raw copies of the wal's big-endian fields), 32 KiB blocks (4096-entry pgno mapping + 8192-slot hash, `(pgno*383) & 8191` linear probe), frame f in block `(f+33)/4096` covering `[iZero+1, iZero+cap]`. No mmap — pwrite/pread only, so a stale index is harmless and no mmap lifecycle exists. Writers hold the fcntl write lock (byte 120, interoperable with python's — `RangeExclusive` is the non-blocking form, so the lock spins), catch up with foreign frames by walking the real wal, clean a crashed writer's index remnants, and publish under the lock; readers probe the read locks (bytes 123-127) at close to choose passive vs full checkpoint |
| `src/btree.c` (`balance`, `sqlite3BtreeInsert`, `btreeMoveto`) | `src/btree.blood` | Table (intkey) btrees: leaf cells `[payloadSizeVarint][rowidVarint][record]`; interior cells `[4B child][varint key]` where key = **bound on the max rowid of the subtree**; descent = first cell with `key >= target`, else rightmost pointer. Index btrees and the index invariants X1–X5: see "B-tree design" and "Index b-trees" below. |
| `src/build.c` (schema), `sqlite_master` | `src/schema.blood` | `sqlite_master(type,name,tbl_name,rootpage,sql)`, rowid 1..n; schema cookie at file-header offset 40 |
| `src/vdbe.c` (`applyAffinity`), `src/build.c` (`sqlite3AffinityType`) | `src/value.blood` | Affinity from declared type (INT→INTEGER; CHAR/CLOB/TEXT→TEXT; REAL/FLOA/DOUB→REAL; BLOB or none→BLOB/no-affinity; else NUMERIC); INTEGER/REAL/NUMERIC convert lossless real→int and numeric-looking text; TEXT affinity stringifies numbers |
| `src/tokenize.c` | `src/lexer.blood` | SQL tokenizer |
| `src/parse.y` (LALR) | `src/parser.blood` | Hand-written recursive-descent parser (Blood has no grammar generator; the AST is the same shape parse.y produces) |
| `src/select.c`, `insert.c`, `update.c`, `delete.c`, `where.c` | `src/exec.blood` | Scan-and-filter statement executor (no VDBE): b-tree scan, WHERE evaluation with column affinity, ORDER BY / LIMIT / OFFSET, record rewrite on UPDATE; index narrowing (rowid-alias seek, equality/range seeks on an index's first column) and the bulk index rebuild for indexed-column UPDATEs. Unsorted SELECTs (and rowid-alias ORDER BY) stream: `record.decode_row` builds each row as one exact-size Vec and `SELECT *` moves it into the output — no per-row intermediate Vecs (RESULTS entry 21) |
| `src/main.c`, `src/shell.c` | `main.blood`, `src/server.blood` | CLI: one-shot + REPL, sqlite3-shell list-mode output (`\|`-separated, NULL empty, blobs `x'…'`), friendly per-variant error messages. `sqlb serve` (server.blood): a line-protocol TCP server — statements complete at a top-level ';', answers are `ROWS <n>` + lines / `OK` / `CHANGED <n>` / `ERR <text>` in the CLI's own wording; one connection at a time, each with its own Db (own transaction; a killed connection's journal rolls back on the next open); answers flush per drained read batch, so pipelined batches leave in a few writes while request-response stays immediate |
| `sqlite3.h` API | `src/db.blood`, `src/capi.blood` | `Db` facade: open / run / run_bound / run_script / close + a statement cache on the bound path (text -> parsed statements), statement splitting (quote- and comment-aware), autocommit + transaction control, and the friendly surface the CLI and the server share (`open_friendly` / `try_run` -> one-line error text, `push_rows` -> list-mode formatting). DDL (which replaces the schema) is handled here; DML borrows the schema (`exec.execute` takes it by read, no per-statement clone), and `schema.reload_in_place` picks up cookie changes without copying. `src/capi.blood` is the C ABI surface (`--emit cdylib --emit-header`): opaque handles over `std.hot` boxes, CStr inputs, caller-buffer string outputs, prepare/bind/step |

## B-tree design (sqlb's balance, vs SQLite's)

sqlb's b-tree keeps four invariants (proven sufficient, fuzz-verified against
a sorted model; see the module comment for the full argument):

- **I1** interior cell keys strictly increase.
- **I2** every key is an *upper bound* on its child's subtree max rowid
  (stale/loose keys are safe — deletes never touch ancestor keys; only
  splits write keys, and they write exact maxima at the split point).
- **I3** every non-root page has ≥ 1 cell.
- **I4** a page is never both a cell's child and its own rightmost child
  (the two pointer kinds cover disjoint row ranges, so scans/frees never
  visit a subtree twice — verified against SQLite's own trees: in 3.50
  databases the rightmost child never duplicates a cell child).

Consequences that differ from `btree.c`:

- The left half of a split gets **rightmost = 0**, meaning "no rows above
  the last cell key" — its parent re-keys the cell above it to exactly that
  key, so the empty slot is never consulted. The right half inherits the
  old rightmost child.
- A descent ending on an interior page with rightmost = 0 is **stuck**:
  readers report "no such row"; `insert` grows a fresh rightmost leaf there
  (the parent's key bound already covers the new row).
- Purging an emptied rightmost child **folds** the parent's last cell into
  the rightmost slot instead of SQLite's "move a cell up the tree" dance.
- No freeblock reuse: deletes/splits rebuild pages contiguously from the
  page end; emptied non-root pages are freed with a cascade.
- Scans are capped on demand (`scan_n`): a `LIMIT`/`OFFSET` read without
  `WHERE`/`ORDER BY` stops touching pages once it has the rows it will
  return, so "first k rows" is O(k), not O(table). (WHERE + LIMIT still
  scans everything — the filter decides what counts.)
- Roots keep their page number forever (the `balance_deeper` shape): a
  leaf root's halves move to fresh children and the root becomes an
  interior page over them; an interior root just re-points its rightmost
  slot at the new right half. A table's rootpgno is therefore stable
  across every insert and `sqlite_master` never needs a rootpage update —
  matching SQLite (verified: a root stays page 2 across 10k rows).
- Descents are **binary-searched** at every level (first cell with key ≥
  target), never scanned linearly — a rightmost append (sequential insert)
  is O(log n) cell decodes, not O(ncell). Interior pages are navigated on a
  **borrowed view** of the cached page (`Store.peek_page`, zero clones);
  only the leaf handed back for surgery is cloned. (Index descents do the
  same over `descend_ix`.)

## Index b-trees (format, X1–X5, and the operations on them)

`CREATE INDEX name ON t(col [ASC|DESC] [, ...])` builds a real SQLite index
b-tree (leaf flag `0x0A`, interior `0x02`), stored in the same file and
readable by python's `sqlite3`. The format details and the five defining
properties are documented at the head of `src/btree.blood`'s index section
(verified empirically: traverse-then-compare against the table on 3000-row
and 6000-op random databases, all exact):

- **Format**: index leaf cell = `[varint payload][record]` where the record
  is the key column(s) under their collation/order followed by the rowid as
  an ordinary integer field (no separate rowid field, unlike table leaves).
  Index interior cell = `[4B child][varint payload][record]`.
  `maxLocal` for index pages is `(usable-12)*64/255-23` (X4).
- **X1 — interior key records are real entries.** The in-order traversal is
  `[child_0][key_0][child_1][key_1]…[child_n][key_n][rightmost]`, every
  index entry appears exactly once across leaves and interior keys, strictly
  ascending; keys fall strictly *between* their bounding subtrees. Consequence:
  an index scan can return more entries than the table has rows — the
  "extra" ones are interior phantom keys (verified: leaves + interiors =
  table count, and every table row has exactly one leaf entry).
- **X2 — splits lift the divider cell out of the leaf**: its record becomes
  the parent's key and the cell is removed from the page (mirrors
  `balance_nonroot`). An interior split moves the divider cell's *child* into
  the left page's rightmost slot and its record upward.
- **X3 — deleting an interior-key entry promotes** the max entry of the
  deleted cell's child subtree into the slot (BtreeDelete's
  previous-then-promote dance); an emptied interior page is bypassed into its
  rightmost child or absorbed by the root.
- **X5 — non-root pages keep ≥ 1 cell**; index roots are never page 1.
- Root page numbers are stable (same `balance_deeper` discipline as tables):
  a root split moves both halves to fresh children, the root is re-formed as
  a one-cell interior page over them.

Query paths (`src/exec.blood` → `src/btree.blood`):

- **Rowid-alias seek**: `WHERE id = K` on the `INTEGER PRIMARY KEY` column
  is a direct rowid b-tree descent (`narrow_scan` → `seek_ge`) — no index
  needed.
- **Index narrowing** (`ix_narrow`): a `WHERE` equality, `>`/`>=`, or a
  `>=`/`>` paired with `<=`/`<` on the *first* column of a usable index
  (non-expression, non-inert; partial indexes are fine — they cover a
  superset) yields candidate rowids from the index; the WHERE filter
  re-checks every fetched row either way, so a superset is always safe.
  Equality seeks exactly (`index_find_eq`); one-sided ranges seek from the
  bound (`index_scan_ge`); paired ranges are *bounded* two-sided scans
  (`index_scan_between` via `eq_walk`'s `hi` bound): the walk prunes
  subtrees below `lo`, collects through `hi`, and stops at the first key
  above it — strict `>`/`<` edges are handled by the WHERE re-check.
  Searches descend with **binary-searched cells** (an earlier linear scan
  made rightmost bulk inserts quadratic). `Lt`/`Le` alone and multi-column
  prefixes keep the full-scan path.
- **Insert/update/delete maintenance**: every INSERT/UPDATE/DELETE updates
  each non-inert index (row-by-row index-cursor ops batched per leaf via
  `apply_ops`'s index-cursor walk — one borrow over the ops slice, not
  per-leaf copies). Unique indexes check conflicts before inserting.
- **Bulk indexed-column UPDATE** (`UPDATE t SET c = v` with no WHERE, all
  non-inert indexes non-unique, and `c` indexed): skip per-row index ops
  entirely — reset each touched index to an empty tree and re-insert via
  `index_insert_bulk`, which keeps the rightmost leaf in memory and
  tail-appends while records arrive in ascending key order (an out-of-order
  record falls back to a full descent; the cursor is re-established only on
  a rightmost-at-every-level landing that is also the leaf's last cell).
  Unique indexes keep the row-by-row path so swap-conflict semantics match
  SQLite (a two-row key swap must fail). A late heuristic (index ops
  outnumber rows 1:4) switches WHERE-bounded updates to the same rebuild
  when they are mostly full-table.
- **Fused bulk UPDATE rewrite** (`bulk_replace_field`): a WHERE-less UPDATE
  of a single literal target that moves no rowid and needs no per-row index
  maintenance rewrites the whole table in ONE tree walk — decode, replace
  the field, re-encode, rebuild each leaf — with no scan materialization,
  ops batch, or second walk. Replacement records can GROW (values 0/1 are
  3-byte records; setting them to 7 makes 4-byte records): a near-full leaf
  that cannot absorb the growth is emptied and its rows re-inserted through
  the ordinary splitting path (a repair pass — a mid-walk split would need
  parent cell lists the ancestors do not have yet). Without this, small-
  record tables failed UPDATE outright with "b-tree page overfull".
- **Ragged-depth rebuilds**: delete surgeries that splice subtrees of
  different depths set a ragged flag; the next `rebuild_tree`/
  `rebuild_index_tree` rebuilds in place (root page preserved) instead of
  balancing.
- **DELETE all fast path**: a WHERE-less, index-less `DELETE FROM t` frees
  every page but the table root and rewrites the root as an empty leaf
  (`truncate_table`) — byte-identical end state to row-by-row deletion,
  O(pages) like SQLite's truncate optimization. With indexes, row-by-row
  deletion keeps the indexes current.
- **Freelist**: freed pages go to the store's freelist (trunk/leaf pages);
  `free_walk_except`-style walks guard the traversal, not just the frees
  (an early-return here once leaked an entire rebuilt tree — 1503 orphans —
  caught by orphan-count verification).

## What SQLite's C forces, and what Blood removes

SQLite's C reality and the sqlb equivalent:

1. **Memory safety.** SQLite pages/cells are raw `u8*` arithmetic guarded by
   `assert()`s and `CORRUPT_DB` checks; a malformed database can run off a
   buffer in optimized builds. In sqlb every page is a bounds-checked
   `Vec<u8>`/`Bytes`, every cell decode returns `Result`/`fails`, and a
   corrupt page becomes an error value, never UB.
2. **Error handling.** SQLite threads one `int rc` through thousands of
   `goto` cleanup labels. sqlb uses typed effects: `fails { SqlError,
   std.sys.IoError, ... }` with `?` propagation, and `defer`/`errdefer`
   replace the cleanup ladders. Linear `std.os.Fd`/`TempDir` make fd/dir
   leaks a compile error.
3. **Untagged unions.** A `Mem` cell is a struct of flag bits
   (`MEM_Int|MEM_Real|MEM_Str|...`) where invalid combinations are "handled"
   by convention. sqlb's `Value` is a closed enum (`Null|Int|Real|Text|Blob`)
   matched exhaustively — invalid states are unrepresentable.
4. **No fuzzing culture.** sqlb's varint/record/page codecs are tested with
   boundary vectors taken from the C source *and* randomized round-trips
   (`blood test --fuzz`), because the format is the product.
5. **Global mutable state.** SQLite leans on globals (`sqlite3GlobalConfig`,
   `sqlite3MemSysCachex`) and mutexes. sqlb passes a `Db`/`Store` explicitly;
   services (`std.sys.Fs`, `std.os.Libc`) are declared in `needs`, so tests
   run against `std.sys.MemFs` with no OS.
6. **Portability #ifdefs.** One codebase, no `os_unix.c`/`os_win.c` split:
   Blood's effect system targets the host.

## File format (verified empirically against sqlite 3.45.1)

Details that the C comments state but easy to get wrong, all confirmed by
hexdumping databases written by the reference implementation
(`vendor/probe*.py`):

- Page size default 4096; header field 16–17 stores `1` for 65536.
- Page 1 = 100-byte file header + btree page header at offset 100.
- Table-leaf page flags `0x0D`, table-interior `0x05`, index-leaf `0x0A`,
  index-interior `0x02`.
- Interior table cell keys are **varints of the maximum rowid in the
  subtree** (not the minimum, and not the 8-byte fixed width an old
  fileformat.html revision claims); search descends to the first cell with
  `key >= target`, else the right-most pointer.
- Serial types ≥ 12 are length-coded: even `2N+12` = BLOB(N), odd `2N+13` =
  TEXT(N). An `INTEGER PRIMARY KEY` column is stored as serial 0 (NULL) in
  the record — the value lives in the rowid.
- `minWriteFileFormat >= 4` (all schema-format-4 databases) stores ints 0/1
  as serials 8/9.
- REAL values in INTEGER/REAL/NUMERIC-affinity columns are stored as integers
  when lossless (`sqlite3VdbeIntegerAffinity`); a typeless column keeps the
  real.
- Empty table roots are written as valid empty leaf pages (`0d 00 00 00 00
  10 00 00 ...`), and a fresh 1-table database is 2 pages.
- Next rowid = last rowid + 1, or 1 when the table is empty (verified:
  delete-max-then-insert reuses max+1; delete-all restarts at 1).
- Overflow: payload > `maxLocal = (usable-12)*64/255 - 23` spills; local part
  `n = minLocal + (payload - minLocal) % (usable - 4)`, clamped to
  `minLocal` when that exceeds `maxLocal`; cell ends with the 4-byte first
  overflow page number; overflow pages chain, all but the last full
  (`usable - 4` data bytes).
- Errors match SQLite's texts: `no such table: x`,
  `UNIQUE constraint failed: t.c`.
- Float→text (CAST AS TEXT / TEXT affinity): 15-significant-digit `%g`,
  trailing zeros trimmed, mantissa always keeps one decimal digit
  (`2.0`→`"2.0"`, `1e100`→`"1.0e+100"`, `1e-7`→`"1.0e-07"`).

## Scope

Supported: `CREATE TABLE` (typed columns, `INTEGER PRIMARY KEY` rowid
alias), `DROP TABLE`, `CREATE INDEX` / `DROP INDEX` (single- and
multi-column, ASC/DESC, UNIQUE — see deviations), `INSERT`
(explicit/auto rowid), `SELECT` (columns/`*`, `WHERE`, `ORDER BY`,
`LIMIT/OFFSET`, index narrowing), `UPDATE`, `DELETE`, transactions
(`BEGIN`/`COMMIT`/`ROLLBACK` via the page cache), persistent databases on
the SQLite file format, CLI one-shot + REPL.

Not yet: `WITHOUT ROWID`, joins, aggregates, most functions,
`VACUUM`, `REINDEX`, auto-vacuum, `PRAGMA` statements beyond
`journal_mode` (check sqlb files from python: `PRAGMA table_info` /
`integrity_check`), the other journal modes (`TRUNCATE`/`PERSIST`/`MEMORY`/
`OFF`) and `PRAGMA synchronous`. These map 1:1 onto the SQLite modules
above and are the natural next steps.

### Deviations and limits (all fail cleanly, never misexecute)

- The executor is scan-and-filter (no VDBE, no query planner): statements
  scan the table in rowid order unless index/rowid-alias narrowing applies
  (see "Index b-trees").
- `INSERT` with a duplicate rowid **replaces** the row (`OR REPLACE`
  semantics); `ON CONFLICT` clauses are parsed and ignored; `NOT NULL` is
  parsed and stored in `sqlite_master` but not enforced; composite primary
  keys and `UNIQUE` table constraints are stored but not enforced (index
  `UNIQUE` **is** enforced). `UPDATE` moving a rowid onto an occupied
  rowid replaces that row. `AUTOINCREMENT`/`sqlite_sequence` is ignored
  (rowid = max+1, SQLite's non-AUTOINCREMENT rule). Generated columns are
  stored as inserted (no expression evaluation).
- Index deviations: expression indexes are **inert** — created empty, never
  maintained, never narrowed on (there is no expression evaluator); a
  database containing one fails python's `PRAGMA integrity_check`
  ("row N missing from index"), by design. Partial indexes are fine (they
  cover a superset — the WHERE re-check filters). `RTRUE`/custom collations
  fall back to BINARY. `sqlite_master` rows are written for every index but
  the table is not SELECTable (`SELECT ... FROM sqlite_master` is
  unsupported — python reads it). No `REINDEX` (rebuild happens via the
  bulk-update path or drop/create).
- Grammar: single-row `VALUES` only; select items are column names or `*`
  (no expressions, no `SELECT 1`, no aggregates); `WHERE`/`SET` compare
  literals, column names and `?` bind parameters (no arithmetic); no joins,
  `GROUP BY`, `DISTINCT`. `AND`/`OR` fold left-associatively like parse.y and use
  two-valued truth (NULL is false-ish in boolean position); a comparison
  with a NULL operand yields NULL and filters the row out, as in SQLite.
- Column affinity is applied on write (`apply_affinity`) and to the literal
  side of `col <op> literal` comparisons, matching SQLite for the common
  cases.
- The CLI always prints its REPL prompts (no tty detection); statements end
  at a top-level `;` outside quotes/comments (`src/db.blood`'s splitter,
  which also strips comments and keeps each statement's exact text for
  `sqlite_master`); everything is autocommitted as it runs — DDL commits
  per statement too (its dirty pages must reach the file before the
  statement returns: a `BEGIN…ROLLBACK` after it clears the page cache, and
  uncommitted DDL pages would be lost) — so a `BEGIN` without `COMMIT` at
  REPL exit is rolled back, like the shell.
- Bind parameters (`?`): parsed as `Expr.Placeholder` (0-based, in order
  of appearance) and resolved to literals before execution — affinity,
  index narrowing and the fused UPDATE paths keep matching on `Literal`
  unchanged. Bind values come from the engine (`Db.run_bound`) or the C
  API's prepare/bind/step path; the CLI runs literal SQL (no bind input).
  Deviations from sqlite3.h: one prepared statement per connection; bind
  slots are 1-based but capped at 32766 (no SQLITE_MAX_VARIABLE_NUMBER
  machinery); blob values with embedded NULs are not bindable (CStr is
  NUL-terminated — use a literal); `sqlb_reset` keeps the bind count
  (filling with NULL), like sqlite3_reset. On top of the per-index
  `sqlb_bind_*`/`sqlb_step`, a fused path — `sqlb_bind_step` (bind a
  `BindVal` batch and step in one entry) and `sqlb_bind_values` (bulk-bind
  without stepping) — collapses a bind/step loop's per-row library entries
  from five to one (each `@export` pays a fixed ~155 ns box lookup;
  RESULTS.md entry 27). `BindVal` is a flat `@repr(C)` struct; the header's
  `SQLB_BIND_*` kind constants come from `@export`ed consts.
- Statement cache: the bound-statement path (`Db.run_bound`) caches parsed
  statements per connection, keyed on the exact text (the parse is a pure
  function of the text), so a bind loop's identical SQL skips the parse on
  every occurrence after the first. Insertions stop at 65536 entries; no
  eviction (v1). The plain `run()`/script path does NOT cache: a cache
  there would tax every distinct statement of a script (+0.7 µs per miss,
  measured: insert-txn 1.00x → 1.30x) to serve a repetition pattern real
  scripts do not show — SQLite's `sqlite3_exec` does not cache either. The
  prepare/step path is the explicit reuse mechanism and does not consult
  the cache; schema loading does not use it.
- `blood-lint.json` allows `unwired_export` (the value casts, b-tree
  navigation/verification and store header accessors are tested library
  surface for the next grammar steps) and `silent_catch` (the CLI's
  catch-all arms report a generic message and continue, by design).
- WAL mode v1: the on-disk formats are SQLite's (frame layout, cumulative
  checksum chain, recovery semantics, the `-shm` wal-index — all verified
  byte-for-byte against CPython sqlite3 in both directions, including
  `kill -9` crashes), and commits are visible live to other processes
  (python reads sqlb's `-shm`; sqlb's per-statement refresh reads python's
  wal). Remaining v1 limits: one connection at a time per process
  (`sqlb serve` accepts one at a time), the auto-checkpoint runs at a
  fixed 1000-frame threshold with no `PRAGMA wal_autocheckpoint` and is
  skipped while a foreign reader holds a shm read lock, and there are no
  read marks — a restart checkpoint under a long snapshot is
  covered only by the vanished-wal reset. Concurrent writers are
  serialized on the shm write lock, but two writers touching the SAME page
  are last-writer-wins (python would return SQLITE_BUSY_SNAPSHOT and let
  the application retry; sqlb v1 has no busy handler). Reads are served
  from the in-memory wal index, so a long write session holds one Vec per
  committed page — the same bound as SQLite's own index. The reader's
  per-statement refresh costs two syscalls (one wal stat + one shm header
  read) when nothing changed. `PRAGMA journal_mode` also applies
  immediately inside an explicit transaction (python refuses: "cannot
  change into wal mode from within a transaction"); the mode switch's
  page-1 write is not rolled back.

## Cross-tool verification

The file format is the product, so compatibility is tested in both
directions against CPython's `sqlite3` (3.45.1):

- sqlb writes → python reads: 2000 mixed-type rows (INTEGER/REAL/TEXT with
  quotes, semicolons and `--` markers inside literals, BLOB, NUMERIC with
  NULLs) written in ten `BEGIN…COMMIT` batches through the CLI; python
  verifies every cell, `PRAGMA integrity_check` = ok.
- python writes → sqlb reads: python deletes a third and updates a seventh
  of those rows; sqlb's projections match python's cell-for-cell, including
  display forms (blobs `x'…'`, NULL empty, reals round-trip within 1e-9).
- sqlb reads foreign trees: a 10000-row, three-level database written by
  python (root stays page 2) scans, orders and limits correctly through
  sqlb, and its schema (`CREATE TABLE t(x)`) loads from `sqlite_master`.
- `sqlite_master.sql` round-trips: sqlb stores each statement's exact text
  (no trailing `;`), python re-parses it and vice versa.
- WAL mode, both directions: python's hot `-wal` (with its `-shm`) is
  recovered by sqlb — committed transactions visible, the in-flight one
  invisible — and sqlb appends its own commits onto the same wal file
  (salts and the checksum chain continue); sqlb's `-wal` and `-shm` are
  read by python live (its reader trusts the wal-index header, so sqlb's
  published header is what python sees) and on recovery. `kill -9`
  batteries crash each engine mid-WAL in both directions; the other side
  always recovers to `integrity_check` ok with per-transaction-atomic row
  counts. Cross-process concurrency (`tests/concurrency_battery.py`):
  sqlb's server commits are seen by a live python connection row by row;
  python's commits are seen by a live sqlb server connection; two sqlb
  servers alternate writes on one db (the fcntl write lock is the only
  thing an in-process test cannot prove); and a sqlb CLI run closes with
  a PASSIVE checkpoint while python holds a read transaction (wal+shm
  survive, the db file gains the pages, python's snapshot stays valid).

## C API (embedding)

`blood build --emit cdylib --emit-header sqlb.h -o libsqlb.so` turns the
engine into a shared library (`src/capi.blood`). The surface is the
sqlite3.h shape minus the cursor: `sqlb_open`/`sqlb_close` (opaque
`uint64_t` handles over `std.hot` boxes), `sqlb_exec` (whole scripts,
first-failure-stops, error codes + `sqlb_errmsg`), the prepared-statement
path (`sqlb_prepare` / `sqlb_bind_int`/`double`/`text`/`null` (1-based
slots) / `sqlb_step` / `sqlb_reset` / `sqlb_finalize` — parse once, bind,
step many), and the result accessors (`sqlb_column_count`/`row_count`/
`column_name`/`cell_text`/`cell_type`/`changes`) reading the last
statement's result.

Three design points worth noting:

- **Strings out go through caller-provided buffers** (`sqlb_cell_text(db,
  row, col, uint8_t *out, size_t cap)` — NUL-terminated, truncated safely,
  byte count returned). Blood's `CStr` returns are frame-arena-backed and
  the checker's region rules only accept a narrow shape; routing every
  string through memory the caller owns removes the whole lifetime class
  of questions and costs one `memcpy` per accessor call.
- **The connection is one boxed struct** (`Conn { db, db_ok, err, result,
  changes, prepared, binds }`); mutators go through `try_with_box_mut`,
  readers through `try_with_box`. The last result is stored as the
  `StmtResult` value itself (an owned move) — accessors pattern-match it
  inside their closures, so no borrow outlives the call.
- **The db is a plain field, not an `Option`** — the run paths borrow it in
  place (`Db.run(mut conn.db, ...)` is the in-place convention) and the
  catch arms report through locals, because cloning the `Db` per call
  deep-copies the page cache and the dirty set — which grows through a
  transaction. That copy made the prepared-step loop quadratic in the
  transaction size (7.6 → 21.8 µs/step over 20k rows); borrowing in place
  made it flat (2.5 µs/step). A failed open leaves a dead `Db`
  (`Db.dead()`, never touched; `db_ok` gates every use).

Files are fully interchangeable with the CLI and CPython's `sqlite3`
(verified both directions by `scripts/test-capi.sh` /
`tests/capi_test.c`). Known limits: one thread per connection (boxes are
thread-pinned), and the engine's SQL surface (no aggregates/EXPLAIN/
PRAGMA — see "Scope").

## Benchmarks

`bench/bench.py` measures sqlb's CLI against CPython's `sqlite3` (the C
library) on the same SQL text: bulk insert, autocommit, scan, sorted scan,
point lookups, UPDATE/DELETE throughput, four index workloads (point,
bounded range, indexed-column UPDATE, insert-with-maintenance) and
open+query, with SQLite's durability modes measured separately. Results,
the per-commit fsync matrix, the optimization history (what closed each
gap) and the structural analysis of the remaining ones are in
`bench/RESULTS.md`. The harness also reports a library-mode lane
(`bench/capi_bench.c`): sqlb through its C API (prepare once, bind, step
many) vs pysqlite's cached-statement execute. Headlines: sqlb **beats**
the SQLite C library through its Python client on **six of eleven
workloads** and matches three more within window noise — rowid point
lookups (0.59x), full scans (0.67–0.69x — sqlb formats every output row;
SQLite's fetchall does not), per-statement-commit INSERT (0.74x — both
engines journal every commit; sqlb's per-commit path is leaner),
DELETE-all (0.83x), indexed-column UPDATE (0.97x); index-insert (1.03x),
insert-txn (1.07x) and UPDATE-all (1.07x) are at parity (single-commit
rows move ±0.1x with window noise) now that the rollback journal gives
both engines the same per-commit durability sequence. index-point (1.19x)
is the last engine-level gap — the library-mode lane measures it without
parse to hide behind (1.46x on prepared inserts); index-range is at the
per-process floor (engine work ~0.3 ms). sqlb's process starts in ~0.5 ms
versus 9–19 ms for a Python invocation.

The server-mode lane (`bench/server_bench.py`, `sqlb serve`) removes that
floor: a long-lived process on a held connection measures index-range at
1.20x (vs 3.52x as a CLI), open+query at ~1-2x (vs 14x), keeps the wins
on the wire (scan 0.64x, autocommit 0.74x, delete-all 0.72x,
index-update 0.93x), and pipelined probe batches beat pysqlite outright
(point-lookup 0.48x) — while request-response clients pay ~35-40 µs of
round trip per statement, the honest naive-client number.

The CLI table also carries the two WAL-mode write rows
(`PRAGMA journal_mode=WAL` on both sides, close-checkpoint included):
insert-txn-wal sits at parity (0.96x — one commit, so the checkpoint
cost cancels the fsync saving), and insert-autocommit-wal reads 1.36-1.45x
across windows — WAL removes delete-mode's per-commit journal file from
BOTH engines (interleaved A/B: pysqlite's autocommit drops 14.2 s → 5.1 s;
sqlb's 10.6 s → 6.9 s, a ~34% faster own commit path), and what remains is
the interpreted per-commit cost (parse + the byte-loop frame checksum)
against pysqlite's C commit. See bench/RESULTS.md → WAL mode.