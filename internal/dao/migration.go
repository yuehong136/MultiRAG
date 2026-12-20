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
	"fmt"
	"multirag/internal/common"
	"multirag/internal/entity"
	"strings"

	"go.uber.org/zap"
	"gorm.io/gorm"
)

// RunMigrations runs all manual database migrations
// These are migrations that cannot be handled by AutoMigrate alone
func RunMigrations(db *gorm.DB) error {
	// Check if t_ai_tenant_llms table has composite primary key and migrate to ID primary key
	if err := migrateTenantLLMPrimaryKey(db); err != nil {
		return fmt.Errorf("failed to migrate t_ai_tenant_llms primary key: %w", err)
	}

	// Rename columns (correct typos)
	if err := renameColumnIfExists(db, "t_ai_tasks", "process_duation", "process_duration"); err != nil {
		return fmt.Errorf("failed to rename t_ai_tasks.process_duation: %w", err)
	}
	if err := renameColumnIfExists(db, "t_ai_documents", "process_duation", "process_duration"); err != nil {
		return fmt.Errorf("failed to rename t_ai_documents.process_duation: %w", err)
	}
	if err := renameColumnIfExists(db, "t_ai_evaluation_cases", "metadata", "case_metadata"); err != nil {
		return fmt.Errorf("failed to rename t_ai_evaluation_cases.metadata: %w", err)
	}
	if err := renameColumnIfExists(db, "t_ai_evaluation_runs", "status", "run_status"); err != nil {
		return fmt.Errorf("failed to rename t_ai_evaluation_runs.status: %w", err)
	}

	// Add unique index on t_ai_users.email
	if err := migrateAddUniqueEmail(db); err != nil {
		return fmt.Errorf("failed to add unique index on t_ai_users.email: %w", err)
	}
	if err := migrateModelInstanceCredentials(db); err != nil {
		return fmt.Errorf("failed to migrate model instance credentials: %w", err)
	}

	if err := migrateIngestionTaskDocumentIDUnique(db); err != nil {
		return fmt.Errorf("ingestion task uniqueness: %w", err)
	}

	// Modify column types that AutoMigrate may not handle correctly
	if err := modifyColumnTypes(db); err != nil {
		return fmt.Errorf("failed to modify column types: %w", err)
	}

	common.Info("All manual migrations completed successfully")
	return nil
}

// Credentials may be shared across tenants and endpoint instances. Identity is
// the provider-scoped instance name; install that constraint before retiring keys.
func migrateModelInstanceCredentials(db *gorm.DB) error {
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

// migrateTenantLLMPrimaryKey migrates t_ai_tenant_llms from composite primary key to ID primary key
// This corresponds to Python's update_tenant_llm_to_id_primary_key function
func migrateTenantLLMPrimaryKey(db *gorm.DB) error {
	// Check if t_ai_tenant_llms table exists
	if !db.Migrator().HasTable("t_ai_tenant_llms") {
		return nil
	}

	// Check if 'id' column already exists using raw SQL
	var idColumnExists int64
	if IsPostgres() {
		err := db.Raw(`
			SELECT COUNT(*) FROM information_schema.columns
			WHERE table_schema = current_schema() AND table_name = 't_ai_tenant_llms' AND column_name = 'id'
		`).Scan(&idColumnExists).Error
		if err != nil {
			return err
		}
	} else {
		err := db.Raw(`
			SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
			WHERE TABLE_NAME = 't_ai_tenant_llms' AND COLUMN_NAME = 'id'
		`).Scan(&idColumnExists).Error
		if err != nil {
			return err
		}
	}

	if idColumnExists > 0 {
		// Check if id is already a primary key with auto_increment
		var count int64
		if IsPostgres() {
			err := db.Raw(`
				SELECT COUNT(*) FROM information_schema.columns
				WHERE table_schema = current_schema()
				AND table_name = 't_ai_tenant_llms'
				AND column_name = 'id'
				AND column_default LIKE 'nextval%'
			`).Scan(&count).Error
			if err != nil {
				return err
			}
		} else {
			err := db.Raw(`
				SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
				WHERE TABLE_NAME = 't_ai_tenant_llms'
				AND COLUMN_NAME = 'id'
				AND EXTRA LIKE '%auto_increment%'
			`).Scan(&count).Error
			if err != nil {
				return err
			}
		}
		if count > 0 {
			// Already migrated
			return nil
		}
	}

	common.Info("Migrating t_ai_tenant_llms to use ID primary key...")

	// Start transaction
	return db.Transaction(func(tx *gorm.DB) error {
		// Check for temp_id column and drop it if exists
		var tempIdExists int64
		if IsPostgres() {
			tx.Raw(`SELECT COUNT(*) FROM information_schema.columns
				WHERE table_schema = current_schema() AND table_name = 't_ai_tenant_llms' AND column_name = 'temp_id'`).Scan(&tempIdExists)
		} else {
			tx.Raw(`SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
				WHERE TABLE_NAME = 't_ai_tenant_llms' AND COLUMN_NAME = 'temp_id'`).Scan(&tempIdExists)
		}
		if tempIdExists > 0 {
			if err := tx.Exec("ALTER TABLE t_ai_tenant_llms DROP COLUMN temp_id").Error; err != nil {
				common.Warn("Failed to drop temp_id column", zap.Error(err))
			}
		}

		// Check if there's already an 'id' column
		if IsPostgres() {
			// Drop existing composite primary key constraint first
			if err := tx.Exec(`
				ALTER TABLE t_ai_tenant_llms DROP CONSTRAINT IF EXISTS t_ai_tenant_llms_pkey
			`).Error; err != nil {
				common.Warn("Failed to drop existing primary key constraint", zap.Error(err))
			}

			if idColumnExists > 0 {
				// Check id column data type: if varchar, must drop and recreate
				var idDataType string
				tx.Raw(`
					SELECT data_type FROM information_schema.columns
					WHERE table_schema = current_schema() AND table_name = 't_ai_tenant_llms' AND column_name = 'id'
				`).Scan(&idDataType)

				if idDataType == "bigint" || idDataType == "integer" {
					// Integer id exists, just add identity and primary key
					if err := tx.Exec(`
						ALTER TABLE t_ai_tenant_llms
						ALTER COLUMN id SET NOT NULL,
						ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY,
						ADD PRIMARY KEY (id)
					`).Error; err != nil {
						return fmt.Errorf("failed to modify id column to identity: %w", err)
					}
				} else {
					// id is varchar or other type, drop and recreate as BIGSERIAL
					if err := tx.Exec(`ALTER TABLE t_ai_tenant_llms DROP COLUMN id`).Error; err != nil {
						return fmt.Errorf("failed to drop varchar id column: %w", err)
					}
					if err := tx.Exec(`ALTER TABLE t_ai_tenant_llms ADD COLUMN id BIGSERIAL PRIMARY KEY`).Error; err != nil {
						return fmt.Errorf("failed to add id column as BIGSERIAL: %w", err)
					}
				}
			} else {
				// Add id column as BIGSERIAL primary key
				if err := tx.Exec(`
					ALTER TABLE t_ai_tenant_llms ADD COLUMN id BIGSERIAL PRIMARY KEY
				`).Error; err != nil {
					return fmt.Errorf("failed to add id column: %w", err)
				}
			}
		} else {
			if idColumnExists > 0 {
				// Modify existing id column to be auto_increment primary key
				if err := tx.Exec(`
					ALTER TABLE t_ai_tenant_llms
					MODIFY COLUMN id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY
				`).Error; err != nil {
					return fmt.Errorf("failed to modify id column: %w", err)
				}
			} else {
				// Add id column as auto_increment primary key
				if err := tx.Exec(`
					ALTER TABLE t_ai_tenant_llms
					ADD COLUMN id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY FIRST
				`).Error; err != nil {
					return fmt.Errorf("failed to add id column: %w", err)
				}
			}
		}

		// Add unique index on (tenant_id, llm_factory, llm_name)
		var idxExists int64
		if IsPostgres() {
			tx.Raw(`SELECT COUNT(*) FROM pg_indexes
				WHERE schemaname = current_schema() AND tablename = 't_ai_tenant_llms' AND indexname = 'idx_tenant_llm_unique'`).Scan(&idxExists)
		} else {
			tx.Raw(`SELECT COUNT(*) FROM INFORMATION_SCHEMA.STATISTICS
				WHERE TABLE_NAME = 't_ai_tenant_llms' AND INDEX_NAME = 'idx_tenant_llm_unique'`).Scan(&idxExists)
		}
		if idxExists == 0 {
			if IsPostgres() {
				if err := tx.Exec(`
					CREATE UNIQUE INDEX IF NOT EXISTS idx_tenant_llm_unique
					ON t_ai_tenant_llms (tenant_id, llm_factory, llm_name)
				`).Error; err != nil {
					common.Warn("Failed to add unique index idx_tenant_llm_unique", zap.Error(err))
				}
			} else {
				if err := tx.Exec(`
					ALTER TABLE t_ai_tenant_llms
					ADD UNIQUE INDEX idx_tenant_llm_unique (tenant_id, llm_factory, llm_name)
				`).Error; err != nil {
					common.Warn("Failed to add unique index idx_tenant_llm_unique", zap.Error(err))
				}
			}
		}

		common.Info("t_ai_tenant_llms primary key migration completed")
		return nil
	})
}

// migrateAddUniqueEmail verifies the canonical index or creates it if migration
// of another user column stopped before GORM reached its indexes.
func migrateAddUniqueEmail(db *gorm.DB) error {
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
func modifyColumnTypes(db *gorm.DB) error {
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

	// t_ai_tenant_llms.api_key: ensure it's TEXT type
	if db.Migrator().HasTable("t_ai_tenant_llms") && columnExists("t_ai_tenant_llms", "api_key") {
		if IsPostgres() {
			if err := db.Exec(`ALTER TABLE t_ai_tenant_llms ALTER COLUMN api_key TYPE TEXT`).Error; err != nil {
				common.Warn("Failed to modify t_ai_tenant_llms.api_key", zap.Error(err))
			}
		} else {
			if err := db.Exec(`ALTER TABLE t_ai_tenant_llms MODIFY COLUMN api_key LONGTEXT`).Error; err != nil {
				common.Warn("Failed to modify t_ai_tenant_llms.api_key", zap.Error(err))
			}
		}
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
func renameColumnIfExists(db *gorm.DB, tableName, oldName, newName string) error {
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
func addColumnIfNotExists(db *gorm.DB, tableName, columnName, columnDef string) error {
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
func migrateIngestionTaskDocumentIDUnique(db *gorm.DB) error {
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
