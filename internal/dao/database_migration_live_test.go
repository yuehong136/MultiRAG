package dao

import (
	"errors"
	"fmt"
	"os"
	"strings"
	"testing"

	mysqldriver "github.com/go-sql-driver/mysql"
	"github.com/jackc/pgx/v5/pgconn"
	"gorm.io/driver/mysql"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/server"
)

func migrationTestDB(t *testing.T) *gorm.DB {
	t.Helper()
	path := os.Getenv("MULTIRAG_GO_EMAIL_MIGRATION_CONFIG")
	if path == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("owned SQL fixture required")
		}
		t.Skip("requires owned SQL fixture")
	}
	if err := server.FromConfigFile(path); err != nil {
		t.Fatal(err)
	}
	cfg := server.GetConfig().Database
	if cfg.Host != "127.0.0.1" || !strings.HasPrefix(cfg.Database, "multirag_batch_g_") {
		t.Fatal("unowned database")
	}
	if err := common.Init("warn", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}

	driver := mysql.Open(fmt.Sprintf("%s:%s@tcp(%s:%d)/%s?parseTime=true", cfg.Username, cfg.Password, cfg.Host, cfg.Port, cfg.Database))
	if IsPostgres() {
		dsn, err := PostgresDSN(cfg)
		if err != nil {
			t.Fatal(err)
		}
		driver = postgres.Open(dsn)
	}
	db, err := gorm.Open(driver, &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal(err)
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { pool.Close() })
	return db
}

func TestUserEmailMigration(t *testing.T) {
	db := migrationTestDB(t)
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	exec := func(stmt string, args ...any) {
		t.Helper()
		if err := db.Exec(stmt, args...).Error; err != nil {
			t.Fatal(err)
		}
	}

	user := &entity.User{}
	if err := autoMigrateSafely(t.Context(), db, user); err != nil {
		t.Fatal(err)
	}
	const index = "idx_user_email_unique"
	if err := migrateAddUniqueEmail(t.Context(), db); err != nil || !db.Migrator().HasIndex(user, index) {
		t.Fatalf("email unique index missing: %v", err)
	}
	const insert = "INSERT INTO t_ai_users (id,nickname,email) VALUES (?,?,?)"
	const email = "migration@fixture.invalid"
	exec(insert, "seed", "seed", email)

	if err := autoMigrateSafely(t.Context(), db, user); err != nil {
		t.Fatal("migration with existing index failed", err)
	}
	if err := migrateAddUniqueEmail(t.Context(), db); err != nil {
		t.Fatal("existing unique index was rejected", err)
	}
	err = db.Exec(insert, "duplicate", "second", email).Error
	var mysqlErr *mysqldriver.MySQLError
	var postgresErr *pgconn.PgError
	isDuplicate := func(err error) bool {
		return (errors.As(err, &mysqlErr) && mysqlErr.Number == 1062) ||
			(errors.As(err, &postgresErr) && postgresErr.Code == "23505")
	}
	if !isDuplicate(err) {
		t.Fatalf("database did not reject duplicate email: %v", err)
	}
	var count int
	if err := pool.QueryRow("SELECT count(*) FROM t_ai_users").Scan(&count); err != nil || count != 1 {
		t.Fatalf("duplicate SQL attempt left %d rows: %v", count, err)
	}
	if err := db.Migrator().DropIndex(user, index); err != nil {
		t.Fatal(err)
	}
	exec("CREATE INDEX idx_user_email_unique ON t_ai_users(email)")
	if err := migrateAddUniqueEmail(t.Context(), db); err == nil || !strings.Contains(err.Error(), "does not enforce email uniqueness") {
		t.Fatalf("nonunique replacement index was accepted: %v", err)
	}
	if err := db.Migrator().DropIndex(user, index); err != nil {
		t.Fatal(err)
	}
	exec(insert, "historic-duplicate", "historic", email)
	if err := autoMigrateSafely(t.Context(), db, user); !isDuplicate(err) {
		t.Fatalf("duplicate historical data error was swallowed: %v", err)
	}
	if err := migrateAddUniqueEmail(t.Context(), db); !isDuplicate(err) {
		t.Fatalf("manual index creation hid the unique violation: %v", err)
	}
	if err := pool.QueryRow("SELECT count(*) FROM t_ai_users").Scan(&count); err != nil || count != 2 {
		t.Fatalf("failed uniqueness migration rewrote historical rows: count=%d err=%v", count, err)
	}

	if !IsPostgres() {
		err := autoMigrateSafely(t.Context(), db, &entity.FileCommit{})
		if !errors.As(err, &mysqlErr) || mysqlErr.Number != 1064 {
			t.Fatalf("unexpected MySQL DDL error was swallowed: %v", err)
		}
		return
	}
	type FixtureSchemaDrift struct {
		ID int
	}
	exec(`CREATE FUNCTION fixture_migration_error() RETURNS event_trigger LANGUAGE plpgsql AS $$
	BEGIN
		RAISE EXCEPTION USING ERRCODE = current_setting('multirag.fixture_sqlstate'),
			MESSAGE = 'fixture relation already exists';
	END
	$$`)
	exec(`CREATE EVENT TRIGGER fixture_migration_error ON ddl_command_end
		WHEN TAG IN ('CREATE TABLE') EXECUTE FUNCTION fixture_migration_error()`)
	defer db.Exec("DROP EVENT TRIGGER fixture_migration_error")
	for _, state := range []string{"42P07", "42501"} {
		err := db.Transaction(func(tx *gorm.DB) error {
			if err := tx.Exec("SELECT set_config('multirag.fixture_sqlstate', ?, true)", state).Error; err != nil {
				return err
			}
			err := autoMigrateSafely(t.Context(), tx, &FixtureSchemaDrift{})
			if state == "42P07" && err != nil {
				t.Errorf("known schema drift should warn and allow later migrations: %v", err)
			}
			if state == "42501" && (!errors.As(err, &postgresErr) || postgresErr.Code != state) {
				t.Errorf("unexpected PostgreSQL permission error was swallowed: %v", err)
			}
			return errors.New("rollback fixture DDL")
		})
		if err == nil || err.Error() != "rollback fixture DDL" {
			t.Fatal(err)
		}
	}
}

func TestKnowledgebaseNameMigration(t *testing.T) {
	db := migrationTestDB(t)
	const index = "idx_kb_tenant_name_ci"
	exec := func(stmt string) {
		t.Helper()
		if err := db.Exec(stmt).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := migrateKnowledgebaseNameUnique(t.Context(), db); err != nil {
		t.Fatal("absent table", err)
	}
	exec("CREATE TABLE t_ai_knowledgebases (id INT PRIMARY KEY, tenant_id VARCHAR(32) NOT NULL, name VARCHAR(128) NOT NULL, status VARCHAR(1))")
	exec("INSERT INTO t_ai_knowledgebases VALUES (1,'a','Sales','1'), (2,'b','sales','1'), (3,'a','SALES','1')")
	if err := migrateKnowledgebaseNameUnique(t.Context(), db); err == nil || !strings.Contains(err.Error(), "1 duplicate active dataset name") {
		t.Fatal("historic duplicates were not reported", err)
	}
	var n int64
	if err := db.Table("t_ai_knowledgebases").Where("status = '1'").Count(&n).Error; err != nil || n != 3 {
		t.Fatal("historic rows were changed", n, err)
	}
	exec("UPDATE t_ai_knowledgebases SET status = '0' WHERE id = 3")
	exec("CREATE INDEX idx_kb_tenant_name_ci ON t_ai_knowledgebases (name)")
	if err := migrateKnowledgebaseNameUnique(t.Context(), db); err == nil || !strings.Contains(err.Error(), "does not enforce") {
		t.Fatal("wrong index was accepted", err)
	}
	if err := db.Migrator().DropIndex(&entity.Knowledgebase{}, index); err != nil {
		t.Fatal(err)
	}
	for range 2 {
		if err := migrateKnowledgebaseNameUnique(t.Context(), db); err != nil {
			t.Fatal(err)
		}
	}
	if err := db.Exec("UPDATE t_ai_knowledgebases SET status = '1' WHERE id = 3").Error; !IsDuplicateKeyErr(err) {
		t.Fatal("conflicting restoration", err)
	}
	exec("UPDATE t_ai_knowledgebases SET status = '0' WHERE id = 1")
	exec("UPDATE t_ai_knowledgebases SET status = '1' WHERE id = 3")
	if err := db.Table("t_ai_knowledgebases").Where("status = '1' AND lower(name) = 'sales'").Count(&n).Error; err != nil || n != 2 {
		t.Fatal("tenant isolation or name reuse", n, err)
	}
}

func TestUserCanvasTitleMigration(t *testing.T) {
	db := migrationTestDB(t)
	const index = "idx_user_canvas_user_category_title"
	exec := func(query string) {
		t.Helper()
		if err := db.Exec(query).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := migrateUserCanvasTitleUnique(t.Context(), db); err != nil {
		t.Fatal("absent table", err)
	}
	exec("CREATE TABLE t_ai_user_canvases (id INT PRIMARY KEY,user_id VARCHAR(255) NOT NULL,canvas_category VARCHAR(32) NOT NULL,title VARCHAR(255))")
	exec("INSERT INTO t_ai_user_canvases VALUES (1,'a','agent_canvas','FAQ'),(2,'b','agent_canvas','FAQ'),(3,'a','dataflow_canvas','FAQ'),(4,'a','agent_canvas','FAQ'),(5,'a','agent_canvas',NULL),(6,'a','agent_canvas',NULL)")
	if err := migrateUserCanvasTitleUnique(t.Context(), db); err == nil || !strings.Contains(err.Error(), "1 duplicate") || strings.Contains(err.Error(), "FAQ") {
		t.Fatal("historic conflict", err)
	}
	var count int64
	if err := db.Model(&entity.UserCanvas{}).Where("title = 'FAQ'").Count(&count).Error; err != nil || count != 4 {
		t.Fatal("legacy titles changed", err, count)
	}
	exec("UPDATE t_ai_user_canvases SET title='Open' WHERE id=4")
	for _, stmt := range []string{
		"CREATE INDEX " + index + " ON t_ai_user_canvases (user_id,canvas_category,title)",
		"CREATE UNIQUE INDEX " + index + " ON t_ai_user_canvases (title,canvas_category,user_id)",
	} {
		exec(stmt)
		if err := migrateUserCanvasTitleUnique(t.Context(), db); err == nil || !strings.Contains(err.Error(), "does not enforce") {
			t.Fatal("incorrect existing index", err)
		}
		if err := db.Migrator().DropIndex(&entity.UserCanvas{}, index); err != nil {
			t.Fatal(err)
		}
	}
	for range 2 {
		if err := migrateUserCanvasTitleUnique(t.Context(), db); err != nil {
			t.Fatal(err)
		}
	}
	for _, stmt := range []string{
		"UPDATE t_ai_user_canvases SET title='FAQ' WHERE id=4",
		"UPDATE t_ai_user_canvases SET canvas_category='agent_canvas' WHERE id=3",
		"INSERT INTO t_ai_user_canvases VALUES (7,'a','agent_canvas','FAQ')",
	} {
		if err := db.Exec(stmt).Error; !IsDuplicateKeyErr(err) {
			t.Fatal("conflict accepted", err)
		}
	}
	exec("INSERT INTO t_ai_user_canvases VALUES (7,'a','agent_canvas',NULL)")
	if err := db.Model(&entity.UserCanvas{}).Where("title IS NULL").Count(&count).Error; err != nil || count != 3 {
		t.Fatal("NULL title history", err, count)
	}
}
