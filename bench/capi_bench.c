/* capi_bench — library-mode throughput for the sqlb C API.
 *
 * The CLI bench measures sqlb as a process; this measures sqlb as a
 * shared library driven the way an embedder drives it: open, prepare
 * ONCE, then bind + step in a loop (the prepare-once/step-many path,
 * which on the SQLite side is pysqlite's cached-statement execute).
 *
 * usage: capi_bench <mode> <db> <rows>
 *   ins-txn   N INSERTs in one transaction (BEGIN/COMMIT inside timing)
 *   ins-ac    N INSERTs, each its own commit (autocommit)
 *   point     N bound point lookups (SELECT name WHERE id = ?) over a
 *             seeded database (seeding is done by the harness, outside)
 *
 * The timed region is the bind/step loop (+ BEGIN/COMMIT for ins-txn);
 * open, schema creation and the prepare are setup, outside it — the same
 * amortization the CLI harness gives both engines. Prints one number:
 * the elapsed milliseconds of the timed region.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include "sqlb.h"

static double now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec * 1e3 + ts.tv_nsec / 1e6;
}

static void die(const char *what, uint64_t db) {
    char err[256];
    err[0] = 0;
    sqlb_errmsg(db, (uint8_t *)err, sizeof err);
    fprintf(stderr, "capi_bench: %s: %s\n", what, err);
    exit(1);
}

int main(int argc, char **argv) {
    if (argc < 4) {
        fprintf(stderr, "usage: capi_bench <mode> <db> <rows>\n");
        return 2;
    }
    const char *mode = argv[1];
    const char *dbpath = argv[2];
    long n = atol(argv[3]);
    int is_point = strcmp(mode, "point") == 0;
    int is_txn = strcmp(mode, "ins-txn") == 0;

    uint64_t db = sqlb_open(dbpath);
    if (db == 0) {
        fprintf(stderr, "capi_bench: open failed (trap %d)\n", blood_last_trap_code());
        return 1;
    }
    if (!is_point) {
        if (sqlb_exec(db, "CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT, r REAL, n INTEGER);") != 0) {
            die("create", db);
        }
    }
    /* prepare ONCE — the whole point of this lane */
    if (sqlb_prepare(db, is_point ? "SELECT name FROM t WHERE id = ?;"
                                  : "INSERT INTO t VALUES (?, ?, ?, ?);") != 0) {
        die("prepare", db);
    }

    double t0 = now_ms();
    if (is_txn) {
        if (sqlb_exec(db, "BEGIN;") != 0) die("begin", db);
    }
    if (is_point) {
        char buf[128];
        for (long i = 1; i <= n; i++) {
            if (sqlb_bind_int(db, 1, i) != 0) die("bind", db);
            if (sqlb_step(db) != 0) die("step", db);
            /* read the cell like an embedder would */
            if (sqlb_cell_text(db, 0, 0, (uint8_t *)buf, sizeof buf) < 0) die("cell", db);
        }
    } else {
        char name[64];
        for (long i = 1; i <= n; i++) {
            snprintf(name, sizeof name, "row-number-%ld", i);
            if (sqlb_bind_int(db, 1, i) != 0) die("bind id", db);
            if (sqlb_bind_text(db, 2, name) != 0) die("bind name", db);
            if (sqlb_bind_double(db, 3, i * 1.1) != 0) die("bind r", db);
            if (sqlb_bind_int(db, 4, i % 997) != 0) die("bind n", db);
            if (sqlb_step(db) != 0) die("step", db);
        }
    }
    if (is_txn) {
        if (sqlb_exec(db, "COMMIT;") != 0) die("commit", db);
    }
    double el = now_ms() - t0;
    if (sqlb_close(db) != 0) die("close", db);
    printf("%.3f\n", el);
    return 0;
}