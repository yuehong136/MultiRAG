package dao

import (
	"database/sql"
	"testing"
	"time"

	"gorm.io/gorm"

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
	if err := autoMigrateSafely(t.Context(), db, &entity.SyncLogs{}); err == nil {
		t.Fatal("invalid cursor accepted")
	}
	var before string
	if err := pool.QueryRow("SELECT pg_typeof(poll_range_start)::text || ':' || poll_range_end FROM t_ai_sync_logs WHERE id='bad'").Scan(&before); err != nil || before != "character varying:invalid" {
		t.Fatal("failed migration changed the original record", before, err)
	}
	exec("DELETE FROM t_ai_sync_logs WHERE id='bad'")
	for range 2 {
		if err := autoMigrateSafely(t.Context(), db, &entity.SyncLogs{}); err != nil {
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

// Both the dashboard and the Python poller read the same persisted rows. The
// former sorts by update_time; only the latter uses update_date as a clock.
func TestConnectorImmediateSchedule(t *testing.T) {
	db := migrationTestDB(t)
	journal := testsupport.NewCase(t)
	journal.Event("reserve-connector-clock", map[string]any{"tables": []string{"t_ai_connectors", "t_ai_connector2kb", "t_ai_sync_logs"}})
	for _, model := range []any{&entity.Connector{}, &entity.Connector2Kb{}, &entity.SyncLogs{}} {
		if db.Migrator().HasTable(model) {
			t.Fatal("requires an empty owned database")
		}
		if err := db.AutoMigrate(model); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() {
			if err := db.Migrator().DropTable(model); err != nil {
				t.Error(err)
			}
		})
	}
	conn := entity.Connector{ID: "sharepoint", TenantID: "owner", Name: "SharePoint", Source: "sharepoint", InputType: "poll", RefreshFreq: 720, PruneFreq: 1440, Config: entity.JSONMap{"sync_deleted_files": true}, Status: string(entity.TaskStatusUnstart)}
	if err := db.Create(&conn).Error; err != nil {
		t.Fatal(err)
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	read := func(kb string, want int) string {
		t.Helper()
		var n, scheduled, types int
		var ids sql.NullString
		if err := pool.QueryRow(`SELECT count(*),count(*) FILTER (WHERE s.status='5' AND c.status IN ('1','5')
   AND s.update_date=TIMESTAMPTZ '1970-01-01 00:00:00+00' AND s.update_time>0 AND s.create_time>0
   AND s.update_date<now()-(CASE WHEN s.task_type='prune' THEN c.prune_freq ELSE c.refresh_freq END)*interval '1 minute'
   AND ((s.task_type='prune' AND s.from_beginning='0') OR (s.task_type='sync' AND s.from_beginning='1'))),
   count(DISTINCT s.task_type),string_agg(s.id,',' ORDER BY s.task_type)
   FROM t_ai_sync_logs s JOIN t_ai_connectors c ON c.id=s.connector_id WHERE s.kb_id=$1`, kb).Scan(&n, &scheduled, &types, &ids); err != nil || n != want || scheduled != want || types != want {
			t.Fatalf("%s: rows=%d due=%d types=%d expected=%d err=%v", kb, n, scheduled, types, want, err)
		}
		return ids.String
	}
	link := func(kb string) error {
		return db.Transaction(func(tx *gorm.DB) error {
			_, err := NewConnectorDAO().LinkDatasetConnectors(t.Context(), tx, kb, conn.TenantID, []DatasetConnectorLink{{ID: conn.ID, AutoParse: "1"}})
			return err
		})
	}
	if err := link("alpha"); err != nil {
		t.Fatal(err)
	}
	first := read("alpha", 2)
	if err := link("alpha"); err != nil {
		t.Fatal(err)
	}
	if read("alpha", 2) != first {
		t.Fatal("repeat link replaced its scheduled pair")
	}
	if err := db.Exec("ALTER TABLE t_ai_sync_logs ADD CONSTRAINT reject_prune CHECK (task_type<>'prune') NOT VALID").Error; err != nil {
		t.Fatal(err)
	}
	if err := link("beta"); err == nil {
		t.Fatal("accepted failure creating prune")
	}
	read("beta", 0)
	var n int
	if err := pool.QueryRow("SELECT count(*) FROM t_ai_connector2kb WHERE kb_id='beta'").Scan(&n); err != nil || n != 0 {
		t.Fatal("partial link", n, err)
	}
	rebuild := func() error { return NewConnectorDAO().RebuildConnector(t.Context(), db, &conn, "alpha", nil) }
	if err := rebuild(); err == nil {
		t.Fatal("expected rebuild failure")
	}
	if read("alpha", 2) != first {
		t.Fatal("failure replaced prior tasks")
	}
	if err := db.Exec("ALTER TABLE t_ai_sync_logs DROP CONSTRAINT reject_prune").Error; err != nil {
		t.Fatal(err)
	}
	if err := rebuild(); err != nil {
		t.Fatal(err)
	}
	if read("alpha", 2) == first {
		t.Fatal("rebuild did not replace tasks")
	}
	if err := db.Model(&conn).Update("prune_freq", 0).Error; err != nil {
		t.Fatal(err)
	}
	if err := link("beta"); err != nil {
		t.Fatal(err)
	}
	read("beta", 1)
	if err := db.Transaction(func(tx *gorm.DB) error {
		for range 2 {
			if err := scheduleConnectorTask(tx, conn.ID, "resume", connectorTaskTypeSync); err != nil {
				return err
			}
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if err := pool.QueryRow("SELECT count(*) FROM t_ai_sync_logs WHERE kb_id='resume' AND update_date=to_timestamp(0) AND from_beginning='0'").Scan(&n); err != nil || n != 1 {
		t.Fatal("immediate resume count", n, err)
	}
	journal.Event("connector-clock-readback", map[string]any{"alpha": 2, "beta": 1, "resume": n, "pruneInsertFailureRolledBack": true})
}
