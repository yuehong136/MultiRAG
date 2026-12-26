package dao

import (
	"database/sql"
	"testing"
	"time"

	"multirag/internal/entity"
	"multirag/internal/testsupport"
)

func TestConnectorCursorMigration(t *testing.T) {
	db := migrationTestDB(t)
	journal := testsupport.NewCase(t)
	journal.Event("reserve-sync-log-migration", map[string]any{"table": "t_ai_sync_logs", "ids": []string{"prior", "empty", "bad"}})
	if db.Dialector.Name() != "postgres" {
		t.Fatal("PostgreSQL migration fixture required")
	}
	exec := func(q string) {
		t.Helper()
		if err := db.Exec(q).Error; err != nil {
			t.Fatal(err)
		}
	}
	// The migration fixture is an owned empty database. Never replace
	// another test's table, even if its schema is compatible.
	exec("CREATE TABLE t_ai_sync_logs (id varchar(32) PRIMARY KEY, connector_id varchar(32) NOT NULL, kb_id varchar(32) NOT NULL, task_type varchar(32) NOT NULL, status varchar(128) NOT NULL, error_msg text NOT NULL, poll_range_start varchar(255), poll_range_end varchar(255))")
	t.Cleanup(func() { exec("DROP TABLE t_ai_sync_logs") })
	exec(`INSERT INTO t_ai_sync_logs VALUES
    ('prior','a','b','sync','3','','2026-07-01 02:30:00.000001','2026-07-01T10:45:12.345678+08:00'),
    ('empty','a','b','sync','3','','',NULL),
    ('bad','a','b','sync','3','',NULL,'invalid')`)
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	if err := autoMigrateSafely(db, &entity.SyncLogs{}); err == nil {
		t.Fatal("invalid cursor accepted")
	}
	var before string
	if err := pool.QueryRow("SELECT pg_typeof(poll_range_start)::text || ':' || poll_range_end FROM t_ai_sync_logs WHERE id='bad'").Scan(&before); err != nil || before != "character varying:invalid" {
		t.Fatal("failed migration changed the original record", before, err)
	}
	exec("DELETE FROM t_ai_sync_logs WHERE id='bad'")
	for range 2 {
		if err := autoMigrateSafely(db, &entity.SyncLogs{}); err != nil {
			t.Fatal(err)
		}
		var start, end time.Time
		if err := pool.QueryRow("SELECT poll_range_start,poll_range_end FROM t_ai_sync_logs WHERE id='prior'").Scan(&start, &end); err != nil || !start.Equal(time.Date(2026, 7, 1, 2, 30, 0, 1000, time.UTC)) || !end.Equal(time.Date(2026, 7, 1, 2, 45, 12, 345678000, time.UTC)) {
			t.Fatal(start, end, err)
		}
		var x, y sql.NullTime
		if err := pool.QueryRow("SELECT poll_range_start,poll_range_end FROM t_ai_sync_logs WHERE id='empty'").Scan(&x, &y); err != nil || x.Valid || y.Valid {
			t.Fatal(x, y, err)
		}
	}
}
