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
- Machine noise is large (load swings absolute times 2-6x); trust ratios and
  best-of-N, and measure with python subprocess timing rather than shell `date`.
