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
	"errors"
	"fmt"
	"net"
	"net/url"
	"path/filepath"
	"regexp"
	"strconv"
	"time"

	"multirag/internal/common"
	"multirag/internal/entity"
	modelModule "multirag/internal/entity/models"
	"multirag/internal/server"
	serverconfig "multirag/internal/server/config"
	"os"
	"sync"

	mysqldriver "github.com/go-sql-driver/mysql"
	"github.com/jackc/pgx/v5/pgconn"
	"go.uber.org/zap"
	gormLogger "gorm.io/gorm/logger"

	"gorm.io/driver/mysql"
	"gorm.io/driver/postgres"
	"gorm.io/gorm"
)

var DB *gorm.DB
var modelProviderManagerMu sync.Mutex
var modelProviderManager *modelModule.ProviderManager

// ConnectDB opens the configured pool without applying schema migrations.
func ConnectDB(ctx context.Context) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	cfg := server.GetConfig()
	dbCfg := cfg.Database()

	var gormLogLevel gormLogger.LogLevel
	if cfg.Server().Mode == "debug" {
		gormLogLevel = gormLogger.Info
	} else {
		gormLogLevel = gormLogger.Silent
	}

	gormConfig := &gorm.Config{
		// Debug SQL must never interpolate access tokens or provider credentials.
		Logger: gormLogger.New(zap.NewStdLog(common.Logger), gormLogger.Config{
			LogLevel:             gormLogLevel,
			ParameterizedQueries: true,
		}),
		NowFunc: func() time.Time {
			return time.Now().Local()
		},
		TranslateError:       true,
		DisableAutomaticPing: true,
	}

	var pool *gorm.DB
	var err error
	switch dbCfg.Driver {
	case "postgres", "postgresql":
		dsn, err := PostgresDSN(dbCfg)
		if err != nil {
			return err
		}
		pool, err = gorm.Open(postgres.Open(dsn), gormConfig)
		if err != nil {
			return fmt.Errorf("failed to connect postgres database: %w", err)
		}
	case "mysql", "":
		dsn := fmt.Sprintf("%s:%s@tcp(%s:%d)/%s?charset=%s&parseTime=True&loc=Local",
			dbCfg.Username, dbCfg.Password, dbCfg.Host, dbCfg.Port, dbCfg.Database, dbCfg.Charset)
		pool, err = gorm.Open(mysql.Open(dsn), gormConfig)
		if err != nil {
			return fmt.Errorf("failed to connect mysql database: %w", err)
		}
	default:
		return fmt.Errorf("unsupported database driver: %s", dbCfg.Driver)
	}

	// Get general database object sql.DB
	sqlDB, err := pool.DB()
	if err != nil {
		return fmt.Errorf("failed to get database instance: %w", err)
	}

	if err := sqlDB.PingContext(ctx); err != nil {
		return errors.Join(fmt.Errorf("ping database: %w", err), sqlDB.Close())
	}
	// Set connection pool
	sqlDB.SetMaxIdleConns(10)
	sqlDB.SetMaxOpenConns(100)
	sqlDB.SetConnMaxLifetime(time.Hour)
	DB = pool

	return nil
}

// InitDB always seeds templates and loads providers. Only explicit startup migrations may issue DDL.
func InitDB(ctx context.Context, migrateDB bool) error {
	if err := ConnectDB(ctx); err != nil {
		return err
	}
	if migrateDB {
		if err := migrateDatabase(ctx); err != nil {
			return err
		}
		common.Info("Database schema migrated successfully")
	}
	if err := SeedCanvasTemplates(ctx, DB); err != nil {
		return fmt.Errorf("seed canvas templates: %w", err)
	}
	common.Info("Database connected successfully")

	_, err := LoadModelProviderManager()
	if err != nil {
		return fmt.Errorf("failed to load model providers: %w", err)
	}
	common.Info("Model providers loaded successfully")
	return nil
}

func migrateDatabase(ctx context.Context) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	db := DB.WithContext(ctx)
	if db.Dialector.Name() == "postgres" {
		// Detect Python-owned databases before the first DDL, even if search_path
		// points to a different schema. A separate schema is not an independent db.
		var managed bool
		if err := db.Raw(`SELECT EXISTS (
            SELECT FROM pg_catalog.pg_tables
            WHERE tablename IN ('alembic_version', 't_ai_tenant_model_providers')
        )`).Scan(&managed).Error; err != nil {
			return fmt.Errorf("check database ownership: %w", err)
		}
		if managed {
			return fmt.Errorf("--migrate requires an independent Go database; Python schema detected")
		}
		if err := checkSkillOwnership(db); err != nil {
			return err
		}
	}

	// Auto migrate all models
	models := []interface{}{
		&entity.User{},
		&entity.Tenant{},
		&entity.UserTenant{},
		&entity.File{},
		&entity.File2Document{},
		&entity.FileCommit{},
		&entity.FileCommitItem{},
		&entity.TenantLLM{},
		&entity.Chat{},
		&entity.ChatSession{},
		&entity.Task{},
		&entity.IngestionTask{},
		&entity.IngestionTaskLog{},
		&entity.APIToken{},
		&entity.API4Conversation{},
		&entity.Knowledgebase{},
		&entity.CompilationVersion{},
		&entity.CompilationTemplateGroup{},
		&entity.KnowledgeCompileDoc{},
		&entity.KnowledgeCompileJob{},
		&entity.Document{},
		&entity.UserCanvas{},
		&entity.CanvasTemplate{},
		&entity.UserCanvasVersion{},
		&entity.LLMFactories{},
		&entity.LLM{},
		&entity.TenantLangfuse{},
		&entity.SystemSettings{},
		&entity.Connector{},
		&entity.Connector2Kb{},
		&entity.SyncLogs{},
		&entity.MCPServer{},
		&entity.Memory{},
		&entity.MemoryTask{},
		&entity.Search{},
		&entity.PipelineOperationLog{},
		&entity.EvaluationDataset{},
		&entity.EvaluationCase{},
		&entity.EvaluationRun{},
		&entity.EvaluationResult{},
		&entity.TimeRecord{},
		&entity.License{},
		&entity.TenantModelInstance{},
		&entity.TenantModel{},
		&entity.TenantModelGroupMapping{},
		&entity.TenantModelProvider{},
		&entity.TenantModelGroup{},
	}

	// Bootstrap a missing channel table, but never remigrate Python's managed schema.
	if db.Dialector.Name() == "postgres" && !db.Migrator().HasTable(&entity.ChatChannel{}) {
		models = append(models, &entity.ChatChannel{})
	}

	for _, m := range models {
		if err := ctx.Err(); err != nil {
			return err
		}
		if err := autoMigrateSafely(ctx, db, m); err != nil {
			return fmt.Errorf("failed to migrate model %T: %w", m, err)
		}
	}

	// Run manual migrations for complex schema changes
	if err := RunMigrations(ctx, db); err != nil {
		return fmt.Errorf("failed to run manual migrations: %w", err)
	}

	if db.Dialector.Name() == "postgres" {
		return MigrateSkillCore(db)
	}
	return nil
}

// PostgresDSN configures search_path on every pooled connection, including
// connections opened after initialization. Never interpolate SQL identifiers.
func PostgresDSN(cfg serverconfig.DatabaseConfig) (string, error) {
	schema := cfg.Schema
	if schema == "" {
		schema = "usr_ai"
	}
	if len(schema) > 63 || !regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*$`).MatchString(schema) {
		return "", errors.New("invalid PostgreSQL schema")
	}
	u := url.URL{Scheme: "postgres", User: url.UserPassword(cfg.Username, cfg.Password), Host: net.JoinHostPort(cfg.Host, strconv.Itoa(cfg.Port)), Path: "/" + cfg.Database}
	query := url.Values{"sslmode": {"disable"}, "search_path": {schema + ",public"}}
	u.RawQuery = query.Encode()
	return u.String(), nil
}

// GetDB get database instance
func GetDB() *gorm.DB {
	return DB
}

// GetModelProviderManager get model provider manager instance
func GetModelProviderManager() *modelModule.ProviderManager {
	manager, err := LoadModelProviderManager()
	if err != nil {
		common.Fatal("Failed to load model providers", zap.Error(err))
	}
	return manager
}

// LoadModelProviderManager shares the catalog without terminating a worker
// when configuration is unavailable.
func LoadModelProviderManager() (*modelModule.ProviderManager, error) {
	modelProviderManagerMu.Lock()
	defer modelProviderManagerMu.Unlock()
	if modelProviderManager != nil {
		return modelProviderManager, nil
	}
	dir, err := findModelConfigDir()
	if err != nil {
		return nil, err
	}
	modelProviderManager, err = modelModule.NewProviderManager(dir)
	return modelProviderManager, err
}

func findModelConfigDir() (string, error) {
	for _, root := range []string{".", "..", "../..", "../../.."} {
		dir := filepath.Join(root, "configs", "models")
		if st, err := os.Stat(dir); err == nil && st.IsDir() {
			return dir, nil
		}
	}
	return "", errors.New("configs/models not found")
}

// Keep the MySQL mapping in sync with the explicit migration. Otherwise
// AutoMigrate would narrow LONGTEXT and rewrite VARCHAR to TEXT on each boot.
type mysqlTenantLLM struct {
	entity.TenantLLM
	APIKey *string `gorm:"column:api_key;size:8192"`
}

// autoMigrateSafely tolerates known schema drift before manual migrations.
func autoMigrateSafely(ctx context.Context, db *gorm.DB, model any) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	db = db.WithContext(ctx)
	if _, ok := model.(*entity.TenantLLM); ok {
		// Resolve historic composite keys before AutoMigrate can add a new
		// identity column or rewrite existing IDs behind the migration.
		if db.Dialector.Name() == "mysql" {
			if err := migrateTenantModelKey(ctx, db); err != nil {
				return err
			}
			model = &mysqlTenantLLM{}
		}
		if err := migrateTenantLLMPrimaryKey(ctx, db); err != nil {
			return err
		}
	}
	if _, ok := model.(*entity.SyncLogs); ok && db.Dialector.Name() == "postgres" && db.Migrator().HasTable(model) {
		// Pre-timestamp Go databases used varchar cursors. Convert both in
		// one transaction: invalid checkpoints must abort, never restart a
		// sync from the beginning. Legacy values without an offset were UTC.
		return db.Transaction(func(tx *gorm.DB) error {
			cols, err := tx.Migrator().ColumnTypes(model)
			if err != nil {
				return err
			}
			for _, col := range cols {
				name := col.Name()
				if name != "poll_range_start" && name != "poll_range_end" {
					continue
				}
				switch col.DatabaseTypeName() {
				case "varchar", "text", "timestamp":
					if err := tx.Exec("SET LOCAL TIME ZONE 'UTC'").Error; err != nil {
						return err
					}
					sql := fmt.Sprintf("ALTER TABLE t_ai_sync_logs ALTER COLUMN %s TYPE timestamptz USING NULLIF(btrim(%s::text), '')::timestamptz", name, name)
					if err := tx.Exec(sql).Error; err != nil {
						return fmt.Errorf("convert %s: %w", name, err)
					}
				}
			}
			return tx.AutoMigrate(model)
		})
	}
	if _, ok := model.(*entity.TenantModel); ok {
		if err := migrateModelCapabilities(db); err != nil {
			return err
		}
	}
	err := db.AutoMigrate(model)
	if err == nil {
		return nil
	}

	var mysqlErr *mysqldriver.MySQLError
	if errors.As(err, &mysqlErr) {
		switch mysqlErr.Number {
		case 1061:
			common.Warn("Index already exists, skipping", zap.Error(err))
			return nil
		case 1060:
			common.Warn("Column already exists, skipping", zap.Error(err))
			return nil
		case 1050:
			common.Warn("Table already exists, skipping", zap.Error(err))
			return nil
		case 1091:
			common.Warn("Index or column already dropped, skipping", zap.Error(err))
			return nil
		case 1138:
			common.Warn("NULL value in existing rows, skipping migration change", zap.Error(err))
			return nil
		}
	}

	var postgresErr *pgconn.PgError
	if errors.As(err, &postgresErr) {
		switch postgresErr.Code {
		case "42P07", "42701", "42P16", "23502":
			common.Warn("Schema conflict (will be handled by migrations), skipping", zap.Error(err))
			return nil
		}
	}
	return err
}

// IsPostgres reports the active SQL dialect for the shared migration callers.
func IsPostgres() bool {
	cfg := server.GetConfig()
	return cfg.Database().Driver == "postgres" || cfg.Database().Driver == "postgresql"
}
