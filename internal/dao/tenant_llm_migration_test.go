package dao

import (
	"fmt"
	"strings"
	"testing"

	"multirag/internal/entity"
)

// The fixture uses a unique, caller-owned database on either PostgreSQL or
// MySQL. The second connection must see the preserved IDs after commit.
func TestTenantLLMPrimaryKeyAndCredentialMigration(t *testing.T) {
	db := migrationTestDB(t)
	reader, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	table := "t_ai_tenant_llms"
	if db.Migrator().HasTable(table) {
		t.Fatal("scratch table exists")
	}
	execute := func(stmt string, args ...any) {
		t.Helper()
		if err := db.Exec(stmt, args...).Error; err != nil {
			t.Fatal(err)
		}
	}
	for _, existing := range []bool{false, true} {
		t.Run(fmt.Sprintf("existing-id-%t", existing), func(t *testing.T) {
			column, fields, values := "", "", ""
			if existing {
				column, fields, values = "id BIGINT,", "id,", "41,"
			}
			execute("CREATE TABLE t_ai_tenant_llms (" + column + "tenant_id VARCHAR(32) NOT NULL,llm_factory VARCHAR(128) NOT NULL,llm_name VARCHAR(128) NOT NULL,api_key TEXT,CONSTRAINT old_binding PRIMARY KEY (tenant_id,llm_factory,llm_name))")
			defer execute("DROP TABLE t_ai_tenant_llms")
			execute("INSERT INTO t_ai_tenant_llms ("+fields+"tenant_id,llm_factory,llm_name,api_key) VALUES ("+values+"'owner','vendor','old',?)", strings.Repeat("k", 8192))
			execute("CREATE INDEX idx_tenant_llm_unique ON t_ai_tenant_llms (tenant_id)")
			if err := migrateTenantLLMPrimaryKey(t.Context(), db); err == nil || !strings.Contains(err.Error(), "does not enforce") {
				t.Fatal("nonunique index accepted", err)
			}
			if db.Migrator().HasColumn(table, "id") != existing {
				t.Fatal("failed migration changed ID column")
			}
			if err := db.Migrator().DropIndex(table, "idx_tenant_llm_unique"); err != nil {
				t.Fatal(err)
			}
			for range 2 {
				if err := migrateTenantLLMPrimaryKey(t.Context(), db); err != nil {
					t.Fatal(err)
				}
				if err := migrateTenantModelKey(t.Context(), db); err != nil {
					t.Fatal(err)
				}
			}
			execute("INSERT INTO t_ai_tenant_llms (tenant_id,llm_factory,llm_name) VALUES ('owner','vendor','new')")
			if err := db.Exec("INSERT INTO t_ai_tenant_llms (tenant_id,llm_factory,llm_name) VALUES ('owner','vendor','old')").Error; err == nil {
				t.Fatal("duplicate identity accepted")
			}
			var oldID, newID int64
			var size int
			if err := reader.QueryRow("SELECT id,CHAR_LENGTH(api_key) FROM t_ai_tenant_llms WHERE llm_name='old'").Scan(&oldID, &size); err != nil {
				t.Fatal(err)
			}
			if err := reader.QueryRow("SELECT id FROM t_ai_tenant_llms WHERE llm_name='new'").Scan(&newID); err != nil {
				t.Fatal(err)
			}
			if oldID <= 0 || newID <= oldID || existing && oldID != 41 || size != 8192 {
				t.Fatalf("readback old=%d new=%d key length=%d", oldID, newID, size)
			}
			if !db.Migrator().HasIndex(table, "idx_tenant_llm_unique") {
				t.Fatal("missing stable identity index")
			}
		})
	}
	execute("CREATE TABLE t_ai_tenant_llms (id BIGINT,tenant_id VARCHAR(32),llm_factory VARCHAR(128),llm_name VARCHAR(128),api_key TEXT, PRIMARY KEY (tenant_id,llm_factory,llm_name))")
	defer execute("DROP TABLE t_ai_tenant_llms")
	execute("INSERT INTO t_ai_tenant_llms VALUES (7,'owner','vendor','first',?), (7,'owner','vendor','second',NULL)", strings.Repeat("x", 8193))
	if err := migrateTenantLLMPrimaryKey(t.Context(), db); err == nil {
		t.Fatal("duplicate primary IDs accepted")
	}
	if db.Migrator().HasIndex(table, "idx_tenant_llm_unique") {
		t.Fatal("partial index after failure")
	}
	var count, size int
	if !IsPostgres() && migrateTenantModelKey(t.Context(), db) == nil {
		t.Fatal("oversized key would be truncated")
	}
	if err := reader.QueryRow("SELECT COUNT(*),MAX(CHAR_LENGTH(api_key)) FROM t_ai_tenant_llms WHERE id=7").Scan(&count, &size); err != nil || count != 2 || size != 8193 {
		t.Fatal(count, size, err)
	}
	if db.Exec("INSERT INTO t_ai_tenant_llms VALUES (8,'owner','vendor','second',NULL)").Error == nil {
		t.Fatal("lost old primary key after failure")
	}
}

func TestTenantLLMStartupMigration(t *testing.T) {
	db := migrationTestDB(t)
	if db.Migrator().HasTable("t_ai_tenant_llms") {
		t.Fatal("scratch table exists")
	}
	defer db.Exec("DROP TABLE IF EXISTS t_ai_tenant_llms")
	if err := autoMigrateSafely(t.Context(), db, &entity.TenantLLM{}); err != nil {
		t.Fatal(err)
	}
	if !IsPostgres() {
		if err := db.Exec("ALTER TABLE t_ai_tenant_llms MODIFY COLUMN api_key LONGTEXT").Error; err != nil {
			t.Fatal(err)
		}
		long := strings.Repeat("x", 70000)
		if err := db.Create(&entity.TenantLLM{TenantID: "test", LLMFactory: "vendor", APIKey: &long}).Error; err != nil {
			t.Fatal(err)
		}
		if err := autoMigrateSafely(t.Context(), db, &entity.TenantLLM{}); err == nil || !strings.Contains(err.Error(), "exceeds 8192") {
			t.Fatal("missing preflight", err)
		}
		var size int
		if err := db.Raw("SELECT CHAR_LENGTH(api_key) FROM t_ai_tenant_llms").Scan(&size).Error; err != nil || size != len(long) {
			t.Fatal(size, err)
		}
		if err := db.Exec("UPDATE t_ai_tenant_llms SET api_key = ?", strings.Repeat("x", 8192)).Error; err != nil {
			t.Fatal(err)
		}
	}
	for range 2 {
		if err := autoMigrateSafely(t.Context(), db, &entity.TenantLLM{}); err != nil {
			t.Fatal(err)
		}
		if !IsPostgres() {
			var size int
			if err := db.Raw("SELECT character_maximum_length FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name='t_ai_tenant_llms' AND column_name='api_key'").Scan(&size).Error; err != nil || size != 8192 {
				t.Fatal(size, err)
			}
		}
	}
}
