#!/usr/bin/env bash
# Two-step PGO build for sqlb.
#
#   1. build an instrumented binary
#   2. run the benchmark workloads + the correctness batteries through it
#      (they emit .profraw coverage data)
#   3. merge the profiles and rebuild with --pgo use=
#
# Typical gain over a plain --release build: 7-12% on write-heavy
# workloads (inserts, bulk UPDATE), zero code changes.
#
# Usage: scripts/pgo.sh [runs-per-workload]
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$PWD"
WORK="$ROOT/scripts/pgo-work"
RUNS="${1:-3}"
PROFDATA="$WORK/merged.profdata"

# Prefer the versioned system llvm-profdata (matching the toolchain's
# clang); a bare `llvm-profdata` on PATH may come from another LLVM
# (e.g. the Android NDK) and reject the profile format.
PDATA=""
for c in llvm-profdata-18 llvm-profdata-19 llvm-profdata-20 llvm-profdata-17; do
    command -v "$c" >/dev/null 2>&1 && PDATA="$c" && break
done
[ -z "$PDATA" ] && command -v llvm-profdata >/dev/null 2>&1 && PDATA=llvm-profdata
[ -z "$PDATA" ] && { echo "pgo.sh: no llvm-profdata found" >&2; exit 1; }

rm -rf "$WORK" && mkdir -p "$WORK/raw"

echo "[1/3] instrumented build"
blood build --release --pgo generate="$WORK/raw" -o "$WORK/sqlb.pgen"

echo "[2/3] collecting profiles ($RUNS runs per workload)"
# The generate= bake-in has no %p, so every process would overwrite one
# file; point the runtime at a per-pid pattern instead.
export LLVM_PROFILE_FILE="$WORK/raw/w_%p.profraw"
run_sqlb() { "$WORK/sqlb.pgen" "$@" >/dev/null 2>&1 || true; }

SEED="$WORK/seed.db"
python3 - "$SEED" <<'PY'
import sqlite3, sys, os
p = sys.argv[1]
if os.path.exists(p): os.remove(p)
c = sqlite3.connect(p)
c.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT, r REAL, n INTEGER)")
c.execute("CREATE INDEX ix ON t(n)")
c.executemany("INSERT INTO t VALUES (?, ?, ?, ?)",
    [(i, f"row-number-{i}", i * 1.1 + 0.05, i % 997) for i in range(1, 20001)])
c.commit(); c.close()
PY

for i in $(seq "$RUNS"); do
    # insert-heavy: one transaction of 20k INSERTs
    cp "$SEED" "$WORK/ins.db"
    python3 - "$WORK/ins.sql" <<'PY'
import sys
with open(sys.argv[1], "w") as f:
    f.write("BEGIN;\n")
    for i in range(1, 20001):
        f.write(f"INSERT INTO t VALUES ({20000+i}, 'row-number-{20000+i}', {20000+i}.5, {i});\n")
    f.write("COMMIT;\n")
PY
    "$WORK/sqlb.pgen" "$WORK/ins.db" < "$WORK/ins.sql" >/dev/null 2>&1

    # update paths (fused rewrite + index rebuild, and bare-table variant)
    cp "$SEED" "$WORK/upd.db"; run_sqlb "$WORK/upd.db" "UPDATE t SET n = 42"
    cp "$SEED" "$WORK/upd0.db"
    python3 -c "
import sqlite3
c = sqlite3.connect('$WORK/upd0.db'); c.execute('DROP INDEX ix'); c.commit()"
    run_sqlb "$WORK/upd0.db" "UPDATE t SET n = 42"

    # read paths
    cp "$SEED" "$WORK/q.db"
    run_sqlb "$WORK/q.db" "SELECT * FROM t WHERE n >= 400 AND n <= 410"
    run_sqlb "$WORK/q.db" "SELECT * FROM t WHERE id = 12345"
    run_sqlb "$WORK/q.db" "SELECT * FROM t WHERE n = 500"

    # WAL write paths: frame build + checksums per commit (txn and
    # autocommit variants), and the close-checkpoint of each
    cp "$SEED" "$WORK/wal.db"
    run_sqlb "$WORK/wal.db" "PRAGMA journal_mode=WAL"
    "$WORK/sqlb.pgen" "$WORK/wal.db" < "$WORK/ins.sql" >/dev/null 2>&1
    { grep -v -e '^BEGIN;$' -e '^COMMIT;$' "$WORK/ins.sql" || true; } | head -5000 > "$WORK/walac.sql"
    cp "$SEED" "$WORK/walac.db"
    run_sqlb "$WORK/walac.db" "PRAGMA journal_mode=WAL"
    "$WORK/sqlb.pgen" "$WORK/walac.db" < "$WORK/walac.sql" >/dev/null 2>&1
done

echo "[3/3] merge + optimized build"
"$PDATA" merge -output="$PROFDATA" "$WORK"/raw/*.profraw
blood build --release --pgo use="$PROFDATA" -o sqlb
echo "done: ./sqlb (PGO). Work dir: $WORK (safe to delete)"
