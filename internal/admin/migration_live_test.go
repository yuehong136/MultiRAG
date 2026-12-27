//go:build integration

package admin

import (
	"database/sql"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/server"
	"multirag/internal/service"
	"multirag/internal/testsupport"
)

// Use a new, disposable PostgreSQL database, never an existing service database.
func TestExplicitMigrationScratchPostgres(t *testing.T) {
	config := os.Getenv("MULTIRAG_BATCH_G_CONFIG")
	if config == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("owned migration database required")
		}
		t.Skip("requires owned migration database")
	}
	t.Chdir("../..")
	if err := common.Init("error", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	if err := server.FromConfigFile(config); err != nil {
		t.Fatal("private config unavailable")
	}
	cfg := server.GetConfig().Database
	if cfg.Driver != "postgres" || cfg.Host != "127.0.0.1" || cfg.Port != 5432 || !regexp.MustCompile("^multirag_batch_g_[a-f0-9]{10}$").MatchString(cfg.Database) {
		t.Fatal("expected a local disposable PostgreSQL database")
	}
	journal := testsupport.NewCase(t)
	journal.Event("reserve-schema", map[string]any{"database": cfg.Database})
	dsn, err := dao.PostgresDSN(cfg)
	if err != nil {
		t.Fatal(err)
	}
	read, err := sql.Open("pgx", dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer read.Close()
	assertCount := func(query string, want int) {
		t.Helper()
		var n int
		if err := read.QueryRow(query).Scan(&n); err != nil || n != want {
			t.Fatalf("expected %d, got %d for %s: %v", want, n, query, err)
		}
	}
	exec := func(query string) {
		t.Helper()
		if _, err := read.Exec(query); err != nil {
			t.Fatal(err)
		}
	}
	closePool := func() {
		t.Helper()
		pool, err := dao.DB.DB()
		if err != nil {
			t.Fatal(err)
		}
		if err = pool.Close(); err != nil {
			t.Fatal(err)
		}
	}

	const tableCount = "SELECT count(*) FROM pg_tables WHERE schemaname NOT IN ('pg_catalog', 'information_schema')"
	assertCount(tableCount, 0)
	if err := dao.InitDB(t.Context(), false); err == nil || !strings.Contains(err.Error(), "seed canvas templates") {
		t.Fatalf("startup should report missing template table: %v", err)
	}
	closePool()
	assertCount(tableCount, 0)
	exec("CREATE SCHEMA python_owned")
	exec("CREATE TABLE python_owned.alembic_version (version_num varchar(32))")
	if err := dao.InitDB(t.Context(), true); err == nil || !strings.Contains(err.Error(), "independent Go database") {
		t.Fatalf("migration must reject a Python-managed database: %v", err)
	}
	closePool()
	assertCount(tableCount, 1)
	exec("DROP TABLE python_owned.alembic_version")
	exec("DROP SCHEMA python_owned")
	if err := dao.InitDB(t.Context(), true); err != nil {
		t.Fatal(err)
	}
	if err := dao.CheckSkillCore(dao.DB); err != nil {
		t.Fatal(err)
	}
	closePool()

	// A normal restart restores built-in templates, but never repairs missing DDL.
	exec("DELETE FROM t_ai_canvas_templates")
	exec("DROP INDEX go_skill_space_name")
	if err := dao.InitDB(t.Context(), false); err != nil {
		t.Fatal(err)
	}
	files, err := filepath.Glob("agent/templates/*.json")
	if err != nil || len(files) == 0 {
		t.Fatal("missing template fixtures", err)
	}
	assertCount("SELECT count(*) FROM t_ai_canvas_templates", len(files))
	if err := dao.CheckSkillCore(dao.DB); err == nil {
		t.Fatal("missing unique index accepted")
	}
	assertCount("SELECT count(*) FROM pg_indexes WHERE indexname='go_skill_space_name'", 0)
	journal.Event("startup-readback", map[string]any{"defaultDDL": false, "protected": true, "seeded": true})
	closePool()

	// The explicit upgrade path can be run again and repairs the missing index.
	if err := dao.InitDB(t.Context(), true); err != nil {
		t.Fatal(err)
	}
	defer closePool()
	if err := dao.CheckSkillCore(dao.DB); err != nil {
		t.Fatal(err)
	}
	t.Run("independent API tokens", func(t *testing.T) { verifyTokenPersistence(t, read) })
}

func verifyTokenPersistence(t *testing.T, read *sql.DB) {
	user := entity.User{ID: "owner", Nickname: "Owner", Email: "owner@example.invalid"}
	if err := dao.DB.Create(&user).Error; err != nil {
		t.Fatal(err)
	}
	active := "1"
	if err := dao.DB.Create(&entity.UserTenant{ID: "membership", UserID: user.ID, TenantID: "tenant", Role: "owner", Status: &active}).Error; err != nil {
		t.Fatal(err)
	}
	adminKey, err := NewService().GenerateUserAPIToken(t.Context(), user.Email)
	if err != nil {
		t.Fatal(err)
	}
	sys := service.NewSystemService()
	key, err := sys.CreateAPIKey(t.Context(), "tenant", &service.CreateAPIKeyRequest{})
	if err != nil || key.Beta == nil {
		t.Fatal("API key generation failed", err)
	}
	assertBeta := func(token, beta string) {
		t.Helper()
		var persisted string
		if err := read.QueryRow("SELECT beta FROM t_ai_api_tokens WHERE tenant_id='tenant' AND token=$1", token).Scan(&persisted); err != nil || persisted != beta || !regexp.MustCompile("^[0-9a-f]{32}$").MatchString(beta) || strings.HasPrefix(strings.TrimPrefix(token, "multirag-"), beta) {
			t.Fatal("expected independent persisted beta credential")
		}
	}
	assertBeta(adminKey["token"].(string), adminKey["beta"].(string))
	assertBeta(key.Token, *key.Beta)
	if _, err := read.Exec("UPDATE t_ai_api_tokens SET beta=NULL WHERE token=$1", key.Token); err != nil {
		t.Fatal("legacy fixture failed")
	}
	rows, err := sys.ListAPIKeys(t.Context(), "tenant")
	if err != nil || len(rows) != 2 {
		t.Fatal("token list failed")
	}
	for _, row := range rows {
		if row.Beta == nil || (row.Token == key.Token && *row.Beta == *key.Beta) {
			t.Fatal("expected fresh beta on backfill")
		}
		assertBeta(row.Token, *row.Beta)
	}
	assertBeta(adminKey["token"].(string), adminKey["beta"].(string))
}
