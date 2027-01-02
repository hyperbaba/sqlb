#include <stdio.h>
#include <string.h>
#include <stdint.h>
#include <stdlib.h>
#include "sqlb.h"

static int failures = 0;
#define CHECK(cond, ...) do { if (!(cond)) { printf("FAIL: "); printf(__VA_ARGS__); printf("\n"); failures++; } } while (0)

static long txt(uint64_t db, uint64_t row, uint64_t col, char *buf, size_t cap) {
    memset(buf, 0xFF, cap);
    long n = sqlb_cell_text(db, row, col, (uint8_t *)buf, cap);
    return n;
}

int main(void) {
    char buf[256];
    remove("capi_test.db");

    CHECK(sqlb_version() == 1, "version");

    /* --- open + create + insert --- */
    uint64_t db = sqlb_open("capi_test.db");
    CHECK(db != 0, "open returned 0 (trap=%d %s)", blood_last_trap_code(), blood_last_trap_msg());

    int rc = sqlb_exec(db, "CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT, val REAL, n INT);");
    CHECK(rc == 0, "create rc=%d msg=%s", rc, (sqlb_errmsg(db, (uint8_t*)buf, sizeof buf), buf));

    rc = sqlb_exec(db, "INSERT INTO t VALUES (1, 'alice', 3.5, 100);");
    CHECK(rc == 0, "insert1 rc=%d", rc);
    CHECK(sqlb_changes(db) == 1, "changes after insert = %llu", (unsigned long long)sqlb_changes(db));

    rc = sqlb_exec(db, "INSERT INTO t VALUES (2, 'bob', -2.25, 200);\nINSERT INTO t VALUES (3, NULL, 0.0, 300);");
    CHECK(rc == 0, "multi-statement insert rc=%d", rc);

    /* --- select result accessors --- */
    rc = sqlb_exec(db, "SELECT id, name, val, n FROM t ORDER BY id;");
    CHECK(rc == 0, "select rc=%d", rc);
    CHECK(sqlb_row_count(db) == 3, "row_count = %lld", (long long)sqlb_row_count(db));
    CHECK(sqlb_column_count(db) == 4, "column_count = %lld", (long long)sqlb_column_count(db));

    long n = sqlb_column_name(db, 1, (uint8_t *)buf, sizeof buf);
    CHECK(n == 4 && strcmp(buf, "name") == 0, "column_name(1) = '%s'", buf);

    txt(db, 0, 1, buf, sizeof buf); CHECK(strcmp(buf, "alice") == 0, "cell(0,1) = '%s'", buf);
    CHECK(sqlb_cell_type(db, 0, 1) == 3, "cell_type(0,1) = %lld (want 3 text)", (long long)sqlb_cell_type(db, 0, 1));
    CHECK(sqlb_cell_type(db, 0, 0) == 1, "cell_type(0,0) = %lld (want 1 int)", (long long)sqlb_cell_type(db, 0, 0));
    CHECK(sqlb_cell_type(db, 0, 2) == 2, "cell_type(0,2) = %lld (want 2 float)", (long long)sqlb_cell_type(db, 0, 2));
    txt(db, 0, 0, buf, sizeof buf); CHECK(strcmp(buf, "1") == 0, "cell(0,0) = '%s'", buf);
    txt(db, 0, 2, buf, sizeof buf); CHECK(strcmp(buf, "3.5") == 0, "cell(0,2) = '%s'", buf);
    txt(db, 1, 2, buf, sizeof buf); CHECK(strcmp(buf, "-2.25") == 0, "cell(1,2) = '%s'", buf);

    /* NULL cell: type 5, empty text */
    CHECK(sqlb_cell_type(db, 2, 1) == 5, "cell_type(2,1) = %lld (want 5 null)", (long long)sqlb_cell_type(db, 2, 1));
    n = txt(db, 2, 1, buf, sizeof buf);
    CHECK(n == 0 && buf[0] == 0, "NULL cell text len=%ld", n);

    /* out of range */
    CHECK(sqlb_cell_text(db, 99, 0, (uint8_t *)buf, sizeof buf) == -1, "oob row not -1");
    CHECK(sqlb_cell_text(db, 0, 99, (uint8_t *)buf, sizeof buf) == -1, "oob col not -1");
    CHECK(sqlb_column_name(db, 99, (uint8_t *)buf, sizeof buf) == -1, "oob name not -1");

    /* truncation: tiny buffer */
    n = sqlb_cell_text(db, 0, 1, (uint8_t *)buf, 3);
    CHECK(n == 2 && strcmp(buf, "al") == 0, "truncated cell = '%s' (n=%ld)", buf, n);
    n = sqlb_cell_text(db, 0, 1, (uint8_t *)buf, 0);
    CHECK(n == -1, "zero-cap not -1");

    /* --- error codes + errmsg --- */
    rc = sqlb_exec(db, "SELECT * FROM nosuch;");
    CHECK(rc == 2, "no-such-table rc=%d", rc);
    sqlb_errmsg(db, (uint8_t *)buf, sizeof buf);
    CHECK(strcmp(buf, "no such table: nosuch") == 0, "errmsg = '%s'", buf);

    rc = sqlb_exec(db, "SELECT nosuchcol FROM t;");
    CHECK(rc == 3, "no-such-column rc=%d", rc);

    rc = sqlb_exec(db, "SELECT * FROM t WHERE;");
    CHECK(rc == 1, "syntax rc=%d", rc);
    sqlb_errmsg(db, (uint8_t *)buf, sizeof buf);
    CHECK(strstr(buf, "syntax error") == buf, "syntax errmsg = '%s'", buf);

    rc = sqlb_exec(db, "INSERT INTO t VALUES (1, 2);");
    CHECK(rc == 4, "values-mismatch rc=%d", rc);

    rc = sqlb_exec(db, "INSERT INTO t VALUES (1, 'dup', 1.0, 1);");
    CHECK(rc == 0, "rowid-dup (OR REPLACE) rc=%d — sqlb replaces the row", rc);

    /* NULL sql parameter: a no-op (SQLite agrees), not a trap */
    rc = sqlb_exec(db, NULL);
    CHECK(rc == 0 && blood_last_trap_code() == 0, "NULL sql: rc=%d trap=%d", rc, blood_last_trap_code());

    /* --- update + changes --- */
    rc = sqlb_exec(db, "UPDATE t SET n = 42 WHERE id > 1;");
    CHECK(rc == 0, "update rc=%d", rc);
    CHECK(sqlb_changes(db) == 2, "changes after update = %llu", (unsigned long long)sqlb_changes(db));

    /* --- DDL: result accessors say -1 --- */
    rc = sqlb_exec(db, "CREATE INDEX ix ON t(n);");
    CHECK(rc == 0, "create index rc=%d", rc);
    CHECK(sqlb_column_count(db) == -1, "column_count after DDL = %lld", (long long)sqlb_column_count(db));

    /* --- transaction --- */
    rc = sqlb_exec(db, "BEGIN; INSERT INTO t VALUES (4, 'carol', 1.0, 4); ROLLBACK;");
    CHECK(rc == 0, "txn script rc=%d", rc);
    rc = sqlb_exec(db, "SELECT * FROM t;");
    CHECK(sqlb_row_count(db) == 3, "after ROLLBACK rows = %lld", (long long)sqlb_row_count(db));

    /* --- prepared statements: prepare once, bind, step many --- */
    rc = sqlb_prepare(db, "INSERT INTO t VALUES (?, ?, ?, ?);");
    CHECK(rc == 0, "prepare insert rc=%d msg=%s", rc, (sqlb_errmsg(db, (uint8_t*)buf, sizeof buf), buf));
    CHECK(sqlb_bind_int(db, 1, 4) == 0, "bind int 1");
    CHECK(sqlb_bind_text(db, 2, "dave") == 0, "bind text 2");
    CHECK(sqlb_bind_double(db, 3, 7.125) == 0, "bind double 3");
    CHECK(sqlb_bind_int(db, 4, 400) == 0, "bind int 4");
    rc = sqlb_step(db);
    CHECK(rc == 0, "step insert rc=%d msg=%s", rc, (sqlb_errmsg(db, (uint8_t*)buf, sizeof buf), buf));
    CHECK(sqlb_changes(db) == 1, "changes after bound insert = %llu", (unsigned long long)sqlb_changes(db));

    /* bound SELECT: a point lookup through the prepared statement */
    rc = sqlb_prepare(db, "SELECT name, val FROM t WHERE id = ?;");
    CHECK(rc == 0, "prepare select rc=%d", rc);
    CHECK(sqlb_bind_int(db, 1, 4) == 0, "bind select");
    rc = sqlb_step(db);
    CHECK(rc == 0 && sqlb_row_count(db) == 1, "bound select rows=%lld", (long long)sqlb_row_count(db));
    txt(db, 0, 0, buf, sizeof buf); CHECK(strcmp(buf, "dave") == 0, "bound select cell='%s'", buf);
    txt(db, 0, 1, buf, sizeof buf); CHECK(strcmp(buf, "7.125") == 0, "bound select real='%s'", buf);

    /* stepping again without re-binding: the binds persist (same row) */
    rc = sqlb_step(db);
    CHECK(rc == 0 && sqlb_row_count(db) == 1, "step again (binds persist)");

    /* reset: the binds go back to NULL — WHERE id = NULL matches nothing */
    CHECK(sqlb_reset(db) == 0, "reset");
    rc = sqlb_step(db);
    CHECK(rc == 0 && sqlb_row_count(db) == 0, "after reset rows=%lld", (long long)sqlb_row_count(db));

    /* BindMismatch: 4 placeholders, only 2 bound */
    rc = sqlb_prepare(db, "INSERT INTO t VALUES (?, ?, ?, ?);");
    CHECK(rc == 0, "prepare mismatch");
    CHECK(sqlb_bind_int(db, 1, 7) == 0, "bind mm1");
    CHECK(sqlb_bind_int(db, 2, 70) == 0, "bind mm2");
    rc = sqlb_step(db);
    CHECK(rc == 4, "bind mismatch rc=%d", rc);
    sqlb_errmsg(db, (uint8_t *)buf, sizeof buf);
    CHECK(strstr(buf, "unbound parameter") != NULL, "bind mismatch msg='%s'", buf);

    /* bind index contract: 1-based, capped */
    CHECK(sqlb_bind_int(db, 0, 1) == -3, "bind idx 0 != -3");
    CHECK(sqlb_bind_int(db, 40000, 1) == -3, "bind idx 40000 != -3");

    /* bound UPDATE + DELETE */
    rc = sqlb_prepare(db, "UPDATE t SET n = ? WHERE id > ?;");
    CHECK(rc == 0, "prepare update");
    CHECK(sqlb_bind_int(db, 1, 999) == 0, "bind upd1");
    CHECK(sqlb_bind_int(db, 2, 2) == 0, "bind upd2");
    rc = sqlb_step(db);
    CHECK(rc == 0 && sqlb_changes(db) == 2, "bound update changes=%llu (want 2: rows 3,4)",
          (unsigned long long)sqlb_changes(db));

    rc = sqlb_prepare(db, "DELETE FROM t WHERE id = ?;");
    CHECK(rc == 0, "prepare delete");
    CHECK(sqlb_bind_int(db, 1, 4) == 0, "bind del");
    rc = sqlb_step(db);
    CHECK(rc == 0 && sqlb_changes(db) == 1, "bound delete changes=%llu", (unsigned long long)sqlb_changes(db));
    rc = sqlb_exec(db, "SELECT id FROM t ORDER BY id;");
    CHECK(rc == 0 && sqlb_row_count(db) == 3, "rows after bound delete = %lld", (long long)sqlb_row_count(db));

    /* bind_null round trip */
    rc = sqlb_prepare(db, "INSERT INTO t VALUES (?, ?, ?, ?);");
    CHECK(rc == 0, "prepare null-bind");
    CHECK(sqlb_bind_int(db, 1, 5) == 0, "bind n1");
    CHECK(sqlb_bind_null(db, 2) == 0, "bind null 2");
    CHECK(sqlb_bind_double(db, 3, 0.5) == 0, "bind d3");
    CHECK(sqlb_bind_int(db, 4, 500) == 0, "bind i4");
    rc = sqlb_step(db);
    CHECK(rc == 0, "null-bind insert rc=%d", rc);
    rc = sqlb_exec(db, "SELECT name FROM t WHERE id = 5;");
    CHECK(rc == 0 && sqlb_row_count(db) == 1 && sqlb_cell_type(db, 0, 0) == 5, "NULL name round trip");

    /* finalize: the statement is gone, the connection stays usable */
    CHECK(sqlb_finalize(db) == 0, "finalize");
    rc = sqlb_step(db);
    CHECK(rc == -2, "step after finalize = %d (want -2)", rc);
    rc = sqlb_exec(db, "SELECT name FROM t WHERE id = 1;");
    CHECK(rc == 0, "exec after finalize rc=%d", rc);

    /* --- bulk bind + step (the fused path) --- */
    rc = sqlb_prepare(db, "INSERT INTO t VALUES (?, ?, ?, ?);");
    CHECK(rc == 0, "prepare bulk rc=%d", rc);
    {
        struct sqlb_capi_BindVal bv[4];
        memset(bv, 0, sizeof bv);
        bv[0].idx = 1; bv[0].kind = SQLB_BIND_INT;    bv[0].ival = 11;
        bv[1].idx = 2; bv[1].kind = SQLB_BIND_TEXT;   bv[1].text = (const uint8_t *)"bulk-one";
        bv[2].idx = 3; bv[2].kind = SQLB_BIND_DOUBLE; bv[2].dval = 1.25;
        bv[3].idx = 4; bv[3].kind = SQLB_BIND_INT;    bv[3].ival = 1100;
        rc = sqlb_bind_step(db, bv, 4);
        CHECK(rc == 0, "bind_step rc=%d msg=%s", rc, (sqlb_errmsg(db, (uint8_t*)buf, sizeof buf), buf));
    }
    rc = sqlb_exec(db, "SELECT name, val, n FROM t WHERE id = 11;");
    CHECK(rc == 0 && sqlb_row_count(db) == 1, "bulk-one select rows=%lld", (long long)sqlb_row_count(db));
    txt(db, 0, 0, buf, sizeof buf); CHECK(strcmp(buf, "bulk-one") == 0, "bulk-one name = '%s'", buf);
    txt(db, 0, 2, buf, sizeof buf); CHECK(strcmp(buf, "1100") == 0, "bulk-one n = '%s'", buf);

    /* bulk bind (no step) then step */
    rc = sqlb_prepare(db, "INSERT INTO t VALUES (?, ?, ?, ?);");
    CHECK(rc == 0, "prepare bulk2 rc=%d", rc);
    {
        struct sqlb_capi_BindVal bv[4];
        memset(bv, 0, sizeof bv);
        bv[0].idx = 1; bv[0].kind = SQLB_BIND_INT;    bv[0].ival = 12;
        bv[1].idx = 2; bv[1].kind = SQLB_BIND_NULL;               /* NULL name */
        bv[2].idx = 3; bv[2].kind = SQLB_BIND_TEXT;   bv[2].text = NULL; /* NULL text -> "" */
        bv[3].idx = 4; bv[3].kind = SQLB_BIND_INT;    bv[3].ival = 1200;
        rc = sqlb_bind_values(db, bv, 4);
        CHECK(rc == 0, "bind_values rc=%d msg=%s", rc, (sqlb_errmsg(db, (uint8_t*)buf, sizeof buf), buf));
        rc = sqlb_step(db);
        CHECK(rc == 0, "step after bind_values rc=%d", rc);
    }
    rc = sqlb_exec(db, "SELECT name, val FROM t WHERE id = 12;");
    CHECK(rc == 0 && sqlb_row_count(db) == 1, "bulk-two select");
    txt(db, 0, 1, buf, sizeof buf); CHECK(strcmp(buf, "") == 0 && sqlb_cell_type(db, 0, 1) == 3, "NULL text -> empty string, type=%lld", (long long)sqlb_cell_type(db, 0, 1));
    CHECK(sqlb_cell_type(db, 0, 0) == 5, "SQLB_BIND_NULL name is NULL, type=%lld", (long long)sqlb_cell_type(db, 0, 0));

    /* empty vals steps with the current binds (no re-bind) */
    rc = sqlb_prepare(db, "INSERT INTO t VALUES (?, ?, ?, ?);");
    CHECK(rc == 0, "prepare bulk3 rc=%d", rc);
    {
        struct sqlb_capi_BindVal bv[4];
        memset(bv, 0, sizeof bv);
        bv[0].idx = 1; bv[0].kind = SQLB_BIND_INT;  bv[0].ival = 13;
        bv[1].idx = 2; bv[1].kind = SQLB_BIND_INT;  bv[1].ival = 130;
        bv[2].idx = 3; bv[2].kind = SQLB_BIND_INT;  bv[2].ival = 1300;
        bv[3].idx = 4; bv[3].kind = SQLB_BIND_INT;  bv[3].ival = 13000;
        rc = sqlb_bind_values(db, bv, 4);
        CHECK(rc == 0, "bind_values3 rc=%d", rc);
        rc = sqlb_bind_step(db, NULL, 0);
        CHECK(rc == 0, "bind_step empty steps current binds rc=%d", rc);
    }
    rc = sqlb_exec(db, "SELECT n FROM t WHERE id = 13;");
    CHECK(rc == 0 && sqlb_row_count(db) == 1, "bulk-three select");
    txt(db, 0, 0, buf, sizeof buf); CHECK(strcmp(buf, "13000") == 0, "bulk-three n = '%s'", buf);

    /* bulk-bind error codes */
    {
        struct sqlb_capi_BindVal bv[1];
        memset(bv, 0, sizeof bv);
        bv[0].idx = 1; bv[0].kind = 9;                       /* unknown kind */
        CHECK(sqlb_bind_values(db, bv, 1) == -4, "bind_values bad kind != -4");
        bv[0].kind = SQLB_BIND_INT; bv[0].idx = 0;            /* idx 0 */
        CHECK(sqlb_bind_values(db, bv, 1) == -3, "bind_values idx 0 != -3");
        bv[0].idx = 40000;                                    /* idx too big */
        CHECK(sqlb_bind_values(db, bv, 1) == -3, "bind_values idx 40000 != -3");
    }

    /* --- bad handle --- */
    CHECK(sqlb_prepare(12345, "SELECT 1;") == 9, "prepare bad handle != 9");
    CHECK(sqlb_step(12345) == 9, "step bad handle != 9");
    CHECK(sqlb_bind_int(12345, 1, 1) == 9, "bind_int bad handle != 9");
    CHECK(sqlb_bind_text(12345, 1, "x") == 9, "bind_text bad handle != 9");
    CHECK(sqlb_bind_values(12345, NULL, 0) == 9, "bind_values bad handle != 9");
    CHECK(sqlb_bind_step(12345, NULL, 0) == 9, "bind_step bad handle != 9");
    CHECK(sqlb_reset(12345) == 9, "reset bad handle != 9");
    CHECK(sqlb_finalize(12345) == 9, "finalize bad handle != 9");
    CHECK(sqlb_close(12345) == 1, "close bad handle != 1");
    CHECK(sqlb_changes(12345) == 0, "changes bad handle != 0");

    /* --- close --- */
    CHECK(sqlb_close(db) == 0, "close rc");
    CHECK(sqlb_close(db) == 1, "double close != 1");

    /* --- reopen: persistence + open a python-written DB later --- */
    db = sqlb_open("capi_test.db");
    CHECK(db != 0, "reopen");
    rc = sqlb_exec(db, "SELECT name FROM t ORDER BY id;");
    CHECK(rc == 0 && sqlb_row_count(db) == 7, "reopen select rows=%lld", (long long)sqlb_row_count(db));
    txt(db, 2, 0, buf, sizeof buf); CHECK(strcmp(buf, "") == 0 && sqlb_cell_type(db, 2, 0) == 5, "reopened NULL name");
    CHECK(sqlb_close(db) == 0, "reopen close");

    /* --- open failure: not a database --- */
    FILE *f = fopen("capi_junk.bin", "wb");
    fwrite("this is not a sqlite database at all", 1, 39, f);
    fclose(f);
    uint64_t jdb = sqlb_open("capi_junk.bin");
    if (jdb != 0) {
        rc = sqlb_exec(jdb, "SELECT 1;");
        CHECK(rc == 8, "junk file exec rc=%d", rc);
        sqlb_errmsg(jdb, (uint8_t *)buf, sizeof buf);
        printf("  junk errmsg: '%s'\n", buf);
        CHECK(sqlb_close(jdb) == 0, "junk close");
    } else {
        printf("  (junk open returned 0 handle)\n");
    }

    /* --- python-written DB: the reverse direction --- */
    /* capirev.db: CREATE TABLE t2(id INTEGER PRIMARY KEY, s TEXT, f REAL),
       rows (1,'alpha',1.5), (2,NULL,-0.5), (3,'gamma',123456.789),
       CREATE INDEX ix2 ON t2(s) — written by CPython sqlite3. */
    db = sqlb_open("capirev.db");
    CHECK(db != 0, "open python-written db");
    rc = sqlb_exec(db, "SELECT id, s, f FROM t2 ORDER BY id;");
    CHECK(rc == 0, "python-db select rc=%d", rc);
    CHECK(sqlb_row_count(db) == 3, "python-db rows = %lld", (long long)sqlb_row_count(db));
    txt(db, 0, 1, buf, sizeof buf); CHECK(strcmp(buf, "alpha") == 0, "py-db cell(0,1) = '%s'", buf);
    CHECK(sqlb_cell_type(db, 1, 1) == 5, "py-db NULL cell type = %lld", (long long)sqlb_cell_type(db, 1, 1));
    txt(db, 1, 2, buf, sizeof buf); CHECK(strcmp(buf, "-0.5") == 0, "py-db cell(1,2) = '%s'", buf);
    txt(db, 2, 2, buf, sizeof buf); CHECK(strcmp(buf, "123456.789") == 0, "py-db cell(2,2) = '%s'", buf);
    /* write through it too: sqlb must extend the python file correctly */
    rc = sqlb_exec(db, "INSERT INTO t2 VALUES (4, 'delta', 2.5);");
    CHECK(rc == 0, "insert into python-db rc=%d", rc);
    CHECK(sqlb_close(db) == 0, "python-db close");

    if (failures == 0) printf("ALL C API TESTS PASSED\n");
    else printf("%d FAILURES\n", failures);
    return failures == 0 ? 0 : 1;
}