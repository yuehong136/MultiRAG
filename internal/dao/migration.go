//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package dao

import (
	"context"
	"fmt"
	"multirag/internal/common"
	"multirag/internal/entity"
	"strings"

	"go.uber.org/zap"
	"gorm.io/gorm"
)

// RunMigrations runs all manual database migrations
// These are migrations that cannot be handled by AutoMigrate alone
func RunMigrations(ctx context.Context, db *gorm.DB) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	db = db.WithContext(ctx)
	// Check if t_ai_tenant_llms table has composite primary key and migrate to ID primary key
	if err := migrateTenantLLMPrimaryKey(ctx, db); err != nil {
		return fmt.Errorf("failed to migrate t_ai_tenant_llms primary key: %w", err)
	}

	// Rename columns (correct typos)
	if err := renameColumnIfExists(ctx, db, "t_ai_tasks", "process_duation", "process_duration"); err != nil {
		return fmt.Errorf("failed to rename t_ai_tasks.process_duation: %w", err)
	}
	if err := renameColumnIfExists(ctx, db, "t_ai_documents", "process_duation", "process_duration"); err != nil {
		return fmt.Errorf("failed to rename t_ai_documents.process_duation: %w", err)
	}
	if err := renameColumnIfExists(ctx, db, "t_ai_evaluation_cases", "metadata", "case_metadata"); err != nil {
		return fmt.Errorf("failed to rename t_ai_evaluation_cases.metadata: %w", err)
	}
	if err := renameColumnIfExists(ctx, db, "t_ai_evaluation_runs", "status", "run_status"); err != nil {
		return fmt.Errorf("failed to rename t_ai_evaluation_runs.status: %w", err)
	}

	// Add unique index on t_ai_users.email
	if err := migrateAddUniqueEmail(ctx, db); err != nil {
		return fmt.Errorf("failed to add unique index on t_ai_users.email: %w", err)
	}
	if err := migrateModelInstanceCredentials(ctx, db); err != nil {
		return fmt.Errorf("failed to migrate model instance credentials: %w", err)
	}

	if err := migrateUserCanvasTitleUnique(ctx, db); err != nil {
		return fmt.Errorf("canvas title uniqueness: %w", err)
	}
	if err := migrateKnowledgebaseNameUnique(ctx, db); err != nil {
		return fmt.Errorf("knowledgebase name uniqueness: %w", err)
	}
	if err := migrateIngestionTaskDocumentIDUnique(ctx, db); err != nil {
		return fmt.Errorf("ingestion task uniqueness: %w", err)
	}

	// Modify column types that AutoMigrate may not handle correctly
	if err := modifyColumnTypes(ctx, db); err != nil {
		return fmt.Errorf("failed to modify column types: %w", err)
	}

	common.Info("All manual migrations completed successfully")
	return nil
}

// Preserve legacy NULL titles and stop before changing duplicate names.
func migrateUserCanvasTitleUnique(ctx context.Context, db *gorm.DB) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	db = db.WithContext(ctx)
	model := &entity.UserCanvas{}
	if !db.Migrator().HasTable(model) {
		return nil
	}
	const index = "idx_user_canvas_user_category_title"
	validate := func() error {
		var valid bool
		var err error
		switch db.Dialector.Name() {
		case "postgres":
			err = db.Raw(`SELECT EXISTS (
    SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
    WHERE i.indrelid='t_ai_user_canvases'::regclass AND c.relname=?
     AND i.indisunique AND i.indisvalid AND i.indnkeyatts=3
     AND i.indpred IS NULL AND i.indexprs IS NULL
     AND NOT COALESCE((to_jsonb(i)->>'indnullsnotdistinct')::boolean, false)
     AND pg_get_indexdef(c.oid,1,false)='user_id'
     AND pg_get_indexdef(c.oid,2,false)='canvas_category'
     AND pg_get_indexdef(c.oid,3,false)='title'
   )`, index).Scan(&valid).Error
		case "mysql":
			err = db.Raw(`SELECT EXISTS (
    SELECT 1 FROM information_schema.statistics
    WHERE table_schema=DATABASE() AND table_name='t_ai_user_canvases' AND index_name=?
    GROUP BY index_name HAVING COUNT(*)=3 AND MAX(non_unique)=0 AND MAX(sub_part) IS NULL
     AND GROUP_CONCAT(column_name ORDER BY seq_in_index)='user_id,canvas_category,title'
   )`, index).Scan(&valid).Error
		default:
			return fmt.Errorf("unsupported canvas database %s", db.Dialector.Name())
		}
		if err != nil {
			return err
		}
		if !valid {
			return fmt.Errorf("index %s does not enforce canvas title uniqueness", index)
		}
		return nil
	}
	if db.Migrator().HasIndex(model, index) {
		return validate()
	}
	var count int64
	if err := db.Raw(`SELECT COUNT(*) FROM (
  SELECT user_id, canvas_category, title FROM t_ai_user_canvases
  WHERE title IS NOT NULL
  GROUP BY user_id, canvas_category, title HAVING COUNT(*)>1
 ) AS duplicates`).Scan(&count).Error; err != nil {
		return err
	}
	if count > 0 {
		return fmt.Errorf("found %d duplicate (user_id, canvas_category, title) groups in t_ai_user_canvases; resolve these before upgrading", count)
	}
	if err := db.Exec("CREATE UNIQUE INDEX " + index + " ON t_ai_user_canvases (user_id, canvas_category, title)").Error; err != nil {
		// Concurrent initializers may race. Only accept the intended index.
		if !db.Migrator().HasIndex(model, index) {
			return err
		}
	}
	return validate()
}

// Active names must be unique per tenant. Soft-deleted datasets keep their
// original name, and pre-existing duplicates require operator review.
func migrateKnowledgebaseNameUnique(ctx context.Context, db *gorm.DB) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	db = db.WithContext(ctx)
	model := &entity.Knowledgebase{}
	if !db.Migrator().HasTable(model) {
		return nil
	}
	const index = "idx_kb_tenant_name_ci"
	postgres := db.Dialector.Name() == "postgres"
	if !postgres && db.Dialector.Name() != "mysql" {
		return fmt.Errorf("unsupported dataset database %s", db.Dialector.Name())
	}
	if !postgres && db.Migrator().HasColumn(model, "name_ci") {
		var expression string
		if err := db.Raw(`SELECT generation_expression FROM information_schema.columns
			WHERE table_schema = DATABASE() AND table_name = 't_ai_knowledgebases'
			AND column_name = 'name_ci' AND character_maximum_length = 128`).Scan(&expression).Error; err != nil {
			return err
		}
		// INFORMATION_SCHEMA reports quoted identifiers and may escape the
		// charset-prefixed literal. Keep the operators and grouping intact.
		normalized := strings.NewReplacer("`", "", " ", "", "_utf8mb4", "", "\\'", "'").Replace(strings.ToLower(expression))
		if normalized != "(casewhen(status='1')thenlower(name)elsenullend)" {
			return fmt.Errorf("incompatible knowledgebase name_ci column")
		}
	}
	if db.Migrator().HasIndex(model, index) {
		var valid bool
		var err error
		if postgres {
			err = db.Raw(`SELECT EXISTS (
				SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
				WHERE i.indrelid = 't_ai_knowledgebases'::regclass AND c.relname = ?
					AND i.indisunique AND i.indisvalid AND i.indnkeyatts = 2
					AND pg_get_indexdef(c.oid, 1, false) = 'tenant_id'
					AND pg_get_indexdef(c.oid, 2, false) IN ('lower((name)::text)', 'lower(name)')
					AND pg_get_expr(i.indpred, i.indrelid) IN ('((status)::text = ''1''::text)', '(status = ''1''::text)')
			)`, index).Scan(&valid).Error
		} else {
			err = db.Raw(`SELECT EXISTS (
				SELECT 1 FROM information_schema.statistics
				WHERE table_schema = DATABASE() AND table_name = 't_ai_knowledgebases' AND index_name = ?
				GROUP BY index_name HAVING COUNT(*) = 2 AND MAX(non_unique) = 0 AND MAX(sub_part) IS NULL
					AND GROUP_CONCAT(column_name ORDER BY seq_in_index) = 'tenant_id,name_ci'
			)`, index).Scan(&valid).Error
		}
		if err != nil {
			return err
		}
		if !valid {
			return fmt.Errorf("index %s does not enforce active dataset name uniqueness", index)
		}
		return nil
	}
	var count int64
	if err := db.Raw(`SELECT COUNT(*) FROM (
		SELECT tenant_id, lower(name) FROM t_ai_knowledgebases
		WHERE status = '1' GROUP BY tenant_id, lower(name) HAVING COUNT(*) > 1
	) AS conflicts`).Scan(&count).Error; err != nil {
		return err
	}
	if count > 0 {
		return fmt.Errorf("resolve %d duplicate active dataset name groups within tenants before migration", count)
	}
	if postgres {
		return db.Exec("CREATE UNIQUE INDEX idx_kb_tenant_name_ci ON t_ai_knowledgebases (tenant_id, lower(name)) WHERE status = '1'").Error
	}
	if !db.Migrator().HasColumn(model, "name_ci") {
		if err := db.Exec(`ALTER TABLE t_ai_knowledgebases ADD COLUMN name_ci VARCHAR(128)
			GENERATED ALWAYS AS (CASE WHEN status = '1' THEN LOWER(name) ELSE NULL END) VIRTUAL`).Error; err != nil {
			return err
		}
	}
	return db.Exec("CREATE UNIQUE INDEX idx_kb_tenant_name_ci ON t_ai_knowledgebases (tenant_id, name_ci)").Error
}

// Credentials may be shared across tenants and endpoint instances. Identity is
// the provider-scoped instance name; install that constraint before retiring keys.
func migrateModelInstanceCredentials(ctx context.Context, db *gorm.DB) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	db = db.WithContext(ctx)
	model := &entity.TenantModelInstance{}
	if !db.Migrator().HasTable(model) {
		return nil
	}
	var duplicateGroups int64
	if err := db.Raw("SELECT count(*) FROM (SELECT provider_id,instance_name FROM tenant_model_instance GROUP BY provider_id,instance_name HAVING count(*) > 1) AS duplicates").Scan(&duplicateGroups).Error; err != nil {
		return err
	}
	if duplicateGroups != 0 {
		return fmt.Errorf("duplicate model instance names within provider; resolve existing identities before migration")
	}
	index := "idx_tenant_model_instance_provider_name"
	if !db.Migrator().HasIndex(model, index) {
		if err := db.Exec("CREATE UNIQUE INDEX idx_tenant_model_instance_provider_name ON tenant_model_instance (provider_id,instance_name)").Error; err != nil {
			return err
		}
	}
	for _, legacy := range []string{"idx_tenant_model_instance_api_key_nonempty", "idx_tenant_model_instance_api_key"} {
		if db.Migrator().HasIndex(model, legacy) {
			if err := db.Migrator().DropIndex(model, legacy); err != nil {
				return err
			}
		}
	}
	return nil
}

// migrateAddUniqueEmail verifies the canonical index or creates it if migration
// of another user column stopped before GORM reached its indexes.
func migrateAddUniqueEmail(ctx context.Context, db *gorm.DB) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	db = db.WithContext(ctx)
	const indexName = "idx_user_email_unique"
	var valid bool
	if IsPostgres() {
		err := db.Raw(`
			SELECT EXISTS (
				SELECT 1 FROM pg_index i
				JOIN pg_class idx ON idx.oid = i.indexrelid
				JOIN pg_class tab ON tab.oid = i.indrelid
				JOIN pg_namespace ns ON ns.oid = tab.relnamespace
				JOIN pg_attribute col ON col.attrelid = tab.oid AND col.attnum = i.indkey[0]
				WHERE ns.nspname = current_schema() AND tab.relname = 't_ai_users'
				  AND idx.relname = ? AND col.attname = 'email' AND i.indnkeyatts = 1
				  AND i.indisunique AND i.indisvalid AND i.indpred IS NULL
			)`, indexName).Scan(&valid).Error
		if err != nil {
			return err
		}
	} else {
		err := db.Raw(`
			SELECT EXISTS (
				SELECT 1 FROM information_schema.statistics
				WHERE table_schema = DATABASE() AND table_name = 't_ai_users' AND index_name = ?
				GROUP BY index_name
				HAVING COUNT(*) = 1 AND MAX(non_unique) = 0
				   AND MAX(column_name) = 'email' AND MAX(sub_part) IS NULL
			)`, indexName).Scan(&valid).Error
		if err != nil {
			return err
		}
	}
	if valid {
		return nil
	}
	if db.Migrator().HasIndex(&entity.User{}, indexName) {
		return fmt.Errorf("index %s does not enforce email uniqueness", indexName)
	}
	return db.Migrator().CreateIndex(&entity.User{}, indexName)
}

// modifyColumnTypes modifies column types that need explicit ALTER statements
func modifyColumnTypes(ctx context.Context, db *gorm.DB) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	db = db.WithContext(ctx)
	// Helper function to check if column exists
	columnExists := func(table, column string) bool {
		var count int64
		if IsPostgres() {
			db.Raw(`SELECT COUNT(*) FROM information_schema.columns
				WHERE table_schema = current_schema() AND table_name = ? AND column_name = ?`, table, column).Scan(&count)
		} else {
			db.Raw(`SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
				WHERE TABLE_NAME = ? AND COLUMN_NAME = ?`, table, column).Scan(&count)
		}
		return count > 0
	}

	columnType := func(table, column string) string {
		var dataType string
		if IsPostgres() {
			db.Raw(`SELECT data_type FROM information_schema.columns
				WHERE table_schema = current_schema() AND table_name = ? AND column_name = ?`, table, column).Scan(&dataType)
		} else {
			db.Raw(`SELECT DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS
				WHERE TABLE_NAME = ? AND COLUMN_NAME = ?`, table, column).Scan(&dataType)
		}
		return strings.ToLower(dataType)
	}

	ensureJSONColumn := func(table, column, defaultJSON string, notNull bool) {
		if !db.Migrator().HasTable(table) || !columnExists(table, column) {
			return
		}

		if IsPostgres() {
			targetDefault := "NULL"
			if defaultJSON != "" {
				targetDefault = fmt.Sprintf("'%s'::jsonb", defaultJSON)
			}

			if columnType(table, column) != "jsonb" {
				usingExpr := fmt.Sprintf(`
					CASE
						WHEN %[1]s IS NULL OR BTRIM(%[1]s::text) = '' THEN %[2]s
						ELSE %[1]s::jsonb
					END
				`, column, targetDefault)
				if err := db.Exec(fmt.Sprintf(`
					ALTER TABLE %s
					ALTER COLUMN %s TYPE JSONB
					USING %s
				`, table, column, usingExpr)).Error; err != nil {
					common.Warn(fmt.Sprintf("Failed to modify %s.%s to JSONB", table, column), zap.Error(err))
				}
			}

			if defaultJSON != "" {
				if err := db.Exec(fmt.Sprintf(`
					ALTER TABLE %s
					ALTER COLUMN %s SET DEFAULT '%s'::jsonb
				`, table, column, defaultJSON)).Error; err != nil {
					common.Warn(fmt.Sprintf("Failed to set %s.%s default", table, column), zap.Error(err))
				}
				if err := db.Exec(fmt.Sprintf(`
					UPDATE %s
					SET %s = '%s'::jsonb
					WHERE %s IS NULL
				`, table, column, defaultJSON, column)).Error; err != nil {
					common.Warn(fmt.Sprintf("Failed to backfill %s.%s nulls", table, column), zap.Error(err))
				}
			}

			if notNull {
				if err := db.Exec(fmt.Sprintf(`
					ALTER TABLE %s
					ALTER COLUMN %s SET NOT NULL
				`, table, column)).Error; err != nil {
					common.Warn(fmt.Sprintf("Failed to set %s.%s not null", table, column), zap.Error(err))
				}
			} else {
				if err := db.Exec(fmt.Sprintf(`
					ALTER TABLE %s
					ALTER COLUMN %s DROP NOT NULL
				`, table, column)).Error; err != nil {
					common.Warn(fmt.Sprintf("Failed to drop %s.%s not null", table, column), zap.Error(err))
				}
			}
			return
		}

		if defaultJSON != "" {
			if err := db.Exec(fmt.Sprintf(`
				UPDATE %s
				SET %s = ?
				WHERE %s IS NULL OR TRIM(CAST(%s AS CHAR)) = ''
			`, table, column, column, column), defaultJSON).Error; err != nil {
				common.Warn(fmt.Sprintf("Failed to backfill %s.%s nulls", table, column), zap.Error(err))
			}
		}

		nullability := "NULL"
		if notNull {
			nullability = "NOT NULL"
		}
		if err := db.Exec(fmt.Sprintf(`
			ALTER TABLE %s
			MODIFY COLUMN %s JSON %s
		`, table, column, nullability)).Error; err != nil {
			common.Warn(fmt.Sprintf("Failed to modify %s.%s to JSON", table, column), zap.Error(err))
		}
	}

	addJSONColumnIfMissing := func(table, column, defaultJSON string, notNull bool) {
		if !db.Migrator().HasTable(table) || columnExists(table, column) {
			return
		}

		nullability := "NULL"
		if notNull {
			nullability = "NOT NULL"
		}

		if IsPostgres() {
			if err := db.Exec(fmt.Sprintf(`
				ALTER TABLE %s
				ADD COLUMN IF NOT EXISTS %s JSONB
			`, table, column)).Error; err != nil {
				common.Warn(fmt.Sprintf("Failed to add %s.%s", table, column), zap.Error(err))
				return
			}
			if defaultJSON != "" {
				if err := db.Exec(fmt.Sprintf(`
					ALTER TABLE %s
					ALTER COLUMN %s SET DEFAULT '%s'::jsonb
				`, table, column, defaultJSON)).Error; err != nil {
					common.Warn(fmt.Sprintf("Failed to set %s.%s default", table, column), zap.Error(err))
				}
				if err := db.Exec(fmt.Sprintf(`
					UPDATE %s
					SET %s = '%s'::jsonb
					WHERE %s IS NULL
				`, table, column, defaultJSON, column)).Error; err != nil {
					common.Warn(fmt.Sprintf("Failed to backfill %s.%s", table, column), zap.Error(err))
				}
			}
			if notNull {
				if err := db.Exec(fmt.Sprintf(`
					ALTER TABLE %s
					ALTER COLUMN %s SET NOT NULL
				`, table, column)).Error; err != nil {
					common.Warn(fmt.Sprintf("Failed to set %s.%s not null", table, column), zap.Error(err))
				}
			}
			return
		}

		if err := db.Exec(fmt.Sprintf(`
			ALTER TABLE %s
			ADD COLUMN %s JSON %s
		`, table, column, nullability)).Error; err != nil {
			common.Warn(fmt.Sprintf("Failed to add %s.%s", table, column), zap.Error(err))
			return
		}
		if defaultJSON != "" {
			if err := db.Exec(fmt.Sprintf(`
				UPDATE %s
				SET %s = ?
				WHERE %s IS NULL
			`, table, column, column), defaultJSON).Error; err != nil {
				common.Warn(fmt.Sprintf("Failed to backfill %s.%s", table, column), zap.Error(err))
			}
		}
	}

	// t_ai_dialogs.top_k: ensure it's INTEGER with default 1024
	if db.Migrator().HasTable("t_ai_dialogs") && columnExists("t_ai_dialogs", "top_k") {
		if IsPostgres() {
			if err := db.Exec(`ALTER TABLE t_ai_dialogs ALTER COLUMN top_k TYPE BIGINT`).Error; err != nil {
				common.Warn("Failed to modify t_ai_dialogs.top_k type", zap.Error(err))
			}
			if err := db.Exec(`ALTER TABLE t_ai_dialogs ALTER COLUMN top_k SET DEFAULT 1024`).Error; err != nil {
				common.Warn("Failed to set t_ai_dialogs.top_k default", zap.Error(err))
			}
			if err := db.Exec(`ALTER TABLE t_ai_dialogs ALTER COLUMN top_k SET NOT NULL`).Error; err != nil {
				common.Warn("Failed to set t_ai_dialogs.top_k not null", zap.Error(err))
			}
		} else {
			if err := db.Exec(`ALTER TABLE t_ai_dialogs MODIFY COLUMN top_k BIGINT NOT NULL DEFAULT 1024`).Error; err != nil {
				common.Warn("Failed to modify t_ai_dialogs.top_k", zap.Error(err))
			}
		}
	}

	if err := migrateTenantModelKey(ctx, db); err != nil {
		return fmt.Errorf("migrate tenant model key storage: %w", err)
	}

	// t_ai_api_tokens.dialog_id: ensure it's varchar(32)
	if db.Migrator().HasTable("t_ai_api_tokens") && columnExists("t_ai_api_tokens", "dialog_id") {
		if IsPostgres() {
			if err := db.Exec(`ALTER TABLE t_ai_api_tokens ALTER COLUMN dialog_id TYPE VARCHAR(32)`).Error; err != nil {
				common.Warn("Failed to modify t_ai_api_tokens.dialog_id", zap.Error(err))
			}
		} else {
			if err := db.Exec(`ALTER TABLE t_ai_api_tokens MODIFY COLUMN dialog_id VARCHAR(32)`).Error; err != nil {
				common.Warn("Failed to modify t_ai_api_tokens.dialog_id", zap.Error(err))
			}
		}
	}

	// t_ai_documents.parser_config/meta_fields: keep JSON columns aligned with Python backend
	addJSONColumnIfMissing("t_ai_dialogs", "search_mode", "", false)
	ensureJSONColumn("t_ai_dialogs", "llm_setting", `{"temperature":0.1,"top_p":0.3,"frequency_penalty":0.7,"presence_penalty":0.4,"max_tokens":512}`, true)
	ensureJSONColumn("t_ai_dialogs", "prompt_config", `{"system":"","prologue":"Hi! I'm your assistant. What can I do for you?","parameters":[],"empty_response":"Sorry! No relevant content was found in the knowledge base!"}`, true)
	ensureJSONColumn("t_ai_dialogs", "meta_data_filter", `{}`, false)
	ensureJSONColumn("t_ai_dialogs", "kb_ids", `[]`, true)
	ensureJSONColumn("t_ai_dialogs", "search_mode", "", false)

	ensureJSONColumn("t_ai_conversations", "message", "", false)
	ensureJSONColumn("t_ai_conversations", "reference", `[]`, false)

	ensureJSONColumn("t_ai_api4conversations", "message", "", false)
	ensureJSONColumn("t_ai_api4conversations", "reference", `[]`, false)
	ensureJSONColumn("t_ai_api4conversations", "dsl", `{}`, false)

	ensureJSONColumn("t_ai_documents", "parser_config", `{}`, true)
	ensureJSONColumn("t_ai_documents", "meta_fields", `{}`, true)

	ensureJSONColumn("t_ai_user_canvases", "dsl", `{}`, false)
	ensureJSONColumn("t_ai_canvas_templates", "title", `{}`, false)
	ensureJSONColumn("t_ai_canvas_templates", "description", `{}`, false)
	ensureJSONColumn("t_ai_canvas_templates", "dsl", `{}`, false)
	ensureJSONColumn("t_ai_user_canvas_version", "dsl", `{}`, false)

	ensureJSONColumn("t_ai_mcp_server", "variables", `{}`, false)
	ensureJSONColumn("t_ai_mcp_server", "headers", `{}`, false)

	ensureJSONColumn("t_ai_search", "search_config", `{}`, true)
	ensureJSONColumn("t_pipeline_operation_log", "dsl", `{}`, false)
	ensureJSONColumn("t_ai_connectors", "config", `{}`, true)

	ensureJSONColumn("t_ai_evaluation_datasets", "kb_ids", `[]`, true)
	ensureJSONColumn("t_ai_evaluation_cases", "relevant_doc_ids", "", false)
	ensureJSONColumn("t_ai_evaluation_cases", "relevant_chunk_ids", "", false)
	ensureJSONColumn("t_ai_evaluation_cases", "case_metadata", "", false)
	ensureJSONColumn("t_ai_evaluation_runs", "config_snapshot", `{}`, true)
	ensureJSONColumn("t_ai_evaluation_runs", "metrics_summary", "", false)
	ensureJSONColumn("t_ai_evaluation_results", "retrieved_chunks", `[]`, true)
	ensureJSONColumn("t_ai_evaluation_results", "metrics", `{}`, true)
	ensureJSONColumn("t_ai_evaluation_results", "token_usage", "", false)

	// t_ai_system_settings.value: ensure it's TEXT
	if db.Migrator().HasTable("t_ai_system_settings") && columnExists("t_ai_system_settings", "value") {
		if IsPostgres() {
			if err := db.Exec(`ALTER TABLE t_ai_system_settings ALTER COLUMN value TYPE TEXT`).Error; err != nil {
				common.Warn("Failed to modify t_ai_system_settings.value", zap.Error(err))
			}
			if err := db.Exec(`ALTER TABLE t_ai_system_settings ALTER COLUMN value SET NOT NULL`).Error; err != nil {
				common.Warn("Failed to set t_ai_system_settings.value not null", zap.Error(err))
			}
		} else {
			if err := db.Exec(`ALTER TABLE t_ai_system_settings MODIFY COLUMN value LONGTEXT NOT NULL`).Error; err != nil {
				common.Warn("Failed to modify t_ai_system_settings.value", zap.Error(err))
			}
		}
	}

	// t_ai_knowledgebases.raptor_task_finish_at: ensure it's DateTime/Timestamp
	if db.Migrator().HasTable("t_ai_knowledgebases") && columnExists("t_ai_knowledgebases", "raptor_task_finish_at") {
		if IsPostgres() {
			if err := db.Exec(`ALTER TABLE t_ai_knowledgebases ALTER COLUMN raptor_task_finish_at TYPE TIMESTAMP`).Error; err != nil {
				common.Warn("Failed to modify t_ai_knowledgebases.raptor_task_finish_at", zap.Error(err))
			}
		} else {
			if err := db.Exec(`ALTER TABLE t_ai_knowledgebases MODIFY COLUMN raptor_task_finish_at DATETIME`).Error; err != nil {
				common.Warn("Failed to modify t_ai_knowledgebases.raptor_task_finish_at", zap.Error(err))
			}
		}
	}

	// t_ai_knowledgebases.mindmap_task_finish_at: ensure it's DateTime/Timestamp
	if db.Migrator().HasTable("t_ai_knowledgebases") && columnExists("t_ai_knowledgebases", "mindmap_task_finish_at") {
		if IsPostgres() {
			if err := db.Exec(`ALTER TABLE t_ai_knowledgebases ALTER COLUMN mindmap_task_finish_at TYPE TIMESTAMP`).Error; err != nil {
				common.Warn("Failed to modify t_ai_knowledgebases.mindmap_task_finish_at", zap.Error(err))
			}
		} else {
			if err := db.Exec(`ALTER TABLE t_ai_knowledgebases MODIFY COLUMN mindmap_task_finish_at DATETIME`).Error; err != nil {
				common.Warn("Failed to modify t_ai_knowledgebases.mindmap_task_finish_at", zap.Error(err))
			}
		}
	}

	return nil
}

// renameColumnIfExists renames a column if it exists and the new column doesn't exist
func renameColumnIfExists(ctx context.Context, db *gorm.DB, tableName, oldName, newName string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	db = db.WithContext(ctx)
	if !db.Migrator().HasTable(tableName) {
		return nil
	}

	// Helper to check if column exists
	columnExists := func(column string) bool {
		var count int64
		if IsPostgres() {
			db.Raw(`SELECT COUNT(*) FROM information_schema.columns
				WHERE table_schema = current_schema() AND table_name = ? AND column_name = ?`, tableName, column).Scan(&count)
		} else {
			db.Raw(`SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
				WHERE TABLE_NAME = ? AND COLUMN_NAME = ?`, tableName, column).Scan(&count)
		}
		return count > 0
	}

	// Check if old column exists
	if !columnExists(oldName) {
		return nil
	}

	// Check if new column already exists
	if columnExists(newName) {
		// Both exist, drop the old one
		common.Warn("Both old and new columns exist, dropping old one",
			zap.String("table", tableName),
			zap.String("oldColumn", oldName),
			zap.String("newColumn", newName))
		return db.Migrator().DropColumn(tableName, oldName)
	}

	common.Info("Renaming column",
		zap.String("table", tableName),
		zap.String("oldColumn", oldName),
		zap.String("newColumn", newName))
	return db.Migrator().RenameColumn(tableName, oldName, newName)
}

// addColumnIfNotExists adds a column if it doesn't exist
func addColumnIfNotExists(ctx context.Context, db *gorm.DB, tableName, columnName, columnDef string) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	db = db.WithContext(ctx)
	if !db.Migrator().HasTable(tableName) {
		return nil
	}

	// Check if column exists using raw SQL
	var count int64
	if IsPostgres() {
		db.Raw(`SELECT COUNT(*) FROM information_schema.columns
			WHERE table_schema = current_schema() AND table_name = ? AND column_name = ?`, tableName, columnName).Scan(&count)
	} else {
		db.Raw(`SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
			WHERE TABLE_NAME = ? AND COLUMN_NAME = ?`, tableName, columnName).Scan(&count)
	}
	if count > 0 {
		return nil
	}

	common.Info("Adding column",
		zap.String("table", tableName),
		zap.String("column", columnName))
	sql := fmt.Sprintf("ALTER TABLE %s ADD COLUMN %s %s", tableName, columnName, columnDef)
	return db.Exec(sql).Error
}

// Do not drop the old non-unique index or discard task history to make an
// upgrade succeed. Existing duplicate documents require operator review.
func migrateIngestionTaskDocumentIDUnique(ctx context.Context, db *gorm.DB) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	db = db.WithContext(ctx)
	model := &entity.IngestionTask{}
	if !db.Migrator().HasTable(model) {
		return nil
	}
	const index = "uidx_ingestion_task_document_id"
	if db.Migrator().HasIndex(model, index) {
		return nil
	}
	var duplicateCount int64
	if err := db.Raw("SELECT COUNT(*) FROM (SELECT document_id FROM ingestion_task GROUP BY document_id HAVING COUNT(*) > 1) AS duplicate_docs").Scan(&duplicateCount).Error; err != nil {
		return err
	}
	if duplicateCount > 0 {
		return fmt.Errorf("%d documents have duplicate ingestion tasks", duplicateCount)
	}
	return db.Migrator().CreateIndex(model, index)
}
