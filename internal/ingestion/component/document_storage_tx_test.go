package component

import (
	"context"
	"errors"
	"net/url"
	"os"
	"strings"
	"testing"

	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/service"
	"multirag/internal/storage"
)

func documentComponentDB(t *testing.T, dsn string) *gorm.DB {
	t.Helper()
	if dsn == "" {
		return withFileComponentTestDB(t)
	}
	u, err := url.Parse(dsn)
	if err != nil || !strings.HasPrefix(u.Path, "/multirag_test_") || u.Hostname() != "127.0.0.1" {
		t.Fatal("requires owned scratch document database")
	}
	db, err := gorm.Open(postgres.Open(dsn), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal("connect document database")
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	old := dao.DB
	dao.DB = db
	t.Cleanup(func() {
		dao.DB = old
		if err := pool.Close(); err != nil {
			t.Error(err)
		}
	})
	if err := db.AutoMigrate(&entity.Document{}, &entity.File{}, &entity.File2Document{}); err != nil {
		t.Fatal(err)
	}
	return db
}

func TestDocumentStorageTransaction(t *testing.T) {
	db := documentComponentDB(t, os.Getenv("MULTIRAG_GO_DOCUMENT_DSN"))
	for _, q := range []string{
		"CREATE TABLE t_ai_knowledgebases(id text, tenant_id text, permission text, created_by text, status text)",
		"INSERT INTO t_ai_knowledgebases VALUES('kb','tenant','team','owner','1')",
		"CREATE TABLE t_ai_tenants(id text,status text)",
		"INSERT INTO t_ai_tenants VALUES('tenant','1')",
		"CREATE TABLE t_ai_user_tenants(tenant_id text,user_id text,status text,role text)",
		"INSERT INTO t_ai_user_tenants VALUES('tenant','reader','1','normal')",
	} {
		if err := db.Exec(q).Error; err != nil {
			t.Fatal(err)
		}
	}
	store := withMemoryStorage(t)
	ctx := WithTaskDocument(t.Context(), "reader", "kb", "doc", nil)
	docID, fallback, status := "doc", "fallback", "1"
	if err := db.Create(&entity.Document{ID: docID, KbID: "kb", Location: &fallback, Status: &status, ParserConfig: entity.JSONMap{}}).Error; err != nil {
		t.Fatal(err)
	}
	if err := store.Put("kb", fallback, []byte("previous")); err != nil {
		t.Fatal(err)
	}
	read := func(source *gorm.DB, want string) {
		t.Helper()
		data, err := readParserBinary(ctx, source, map[string]any{"doc_id": docID})
		if err != nil || string(data) != want {
			t.Fatalf("read %q, want %q: %v", data, want, err)
		}
	}
	read(db, "previous")
	tx := db.Begin()
	if tx.Error != nil {
		t.Fatal(tx.Error)
	}
	rolledBack := false
	defer func() {
		if !rolledBack {
			tx.Rollback()
		}
	}()
	for _, id := range []string{"second", "first"} {
		location := "path/" + id
		if err := tx.Create(&entity.File{ID: id, TenantID: "tenant", ParentID: "folder", Location: &location, Name: id, Type: "file"}).Error; err != nil {
			t.Fatal(err)
		}
		if err := tx.Create(&entity.File2Document{ID: "map" + id, FileID: &id, DocumentID: &docID}).Error; err != nil {
			t.Fatal(err)
		}
		if err := store.Put("folder", location, []byte(id)); err != nil {
			t.Fatal(err)
		}
	}
	read(tx, "first")
	if db.Dialector.Name() == "postgres" {
		read(db, "previous")
	}
	if err := tx.Model(&entity.File{}).Where("id=?", "first").Update("tenant_id", "other").Error; err != nil {
		t.Fatal(err)
	}
	old := SetStorageFactoryOverride
	t.Cleanup(func() { SetStorageFactoryOverride = old })
	SetStorageFactoryOverride = func() storage.Storage { t.Fatal("unauthorized storage access"); return nil }
	if _, err := readParserBinary(ctx, tx, map[string]any{"doc_id": docID}); err == nil {
		t.Fatal("cross-tenant file accepted")
	}
	cancelled, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := FetchBinary(cancelled, tx, "folder", "path/second"); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled read: %v", err)
	}
	if err := tx.Rollback().Error; err != nil {
		t.Fatal(err)
	}
	rolledBack = true
	SetStorageFactoryOverride = old
	read(db, "previous")
	var count int64
	if err := db.Model(&entity.File2Document{}).Count(&count).Error; err != nil || count != 0 {
		t.Fatalf("rollback: %d mappings: %v", count, err)
	}
}

// A task may be started inside a transaction that changed the tenant's
// defaults. None of its resolvers should consult another database handle.
func TestModelResolversUseDocumentTransaction(t *testing.T) {
	db := documentComponentDB(t, os.Getenv("MULTIRAG_GO_MODEL_DSN"))
	if err := db.AutoMigrate(&entity.Tenant{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatal(err)
	}
	tx := db.Begin()
	if tx.Error != nil {
		t.Fatal(tx.Error)
	}
	defer tx.Rollback()
	ctx := t.Context()
	chat, vision, embedding := strings.Repeat("1", 32), strings.Repeat("2", 32), strings.Repeat("3", 32)
	status := "1"
	extra, err := service.EncodeProviderInstanceExtra("default", "http://127.0.0.1:33331/v1/")
	if err != nil {
		t.Fatal(err)
	}
	for _, record := range []any{
		&entity.Tenant{ID: "owner", Status: &status, TenantEmbdID: &embedding, TenantImg2TxtID: &vision},
		&entity.TenantModelProvider{ID: "provider", TenantID: "owner", ProviderName: "OpenAI"},
		&entity.TenantModelInstance{ID: "instance", ProviderID: "provider", InstanceName: "east", APIKey: "fixture", Extra: extra, Status: "active"},
		&entity.TenantModel{ID: chat, ProviderID: "provider", InstanceID: "instance", ModelName: "gpt-4o-mini", ModelType: int(entity.ModelTypeChat), Status: "active", Extra: `{"max_tokens":1024,"model_types":["chat"]}`},
		&entity.TenantModel{ID: vision, ProviderID: "provider", InstanceID: "instance", ModelName: "gpt-4o", ModelType: int(entity.ModelTypeImage2Text), Status: "active", Extra: `{"max_tokens":1024,"model_types":["image2text"]}`},
		&entity.TenantModel{ID: embedding, ProviderID: "provider", InstanceID: "instance", ModelName: "text-embedding-3-small", ModelType: int(entity.ModelTypeEmbedding), Status: "active", Extra: `{"max_tokens":8192,"model_types":["embedding"]}`},
	} {
		if err := tx.Create(record).Error; err != nil {
			t.Fatal(err)
		}
	}
	kb := &entity.Knowledgebase{ID: "kb", TenantID: "owner"}
	rejected := func() {
		t.Helper()
		if bound, err := service.ResolveIngestionModel(ctx, db, "owner", "gpt-4o-mini@OpenAI"); err == nil || bound != nil {
			t.Fatal("uncommitted chat model escaped transaction")
		}
		if bound, err := service.IngestionEmbeddingModel(ctx, db, kb); err == nil || bound != nil {
			t.Fatal("uncommitted embedding escaped transaction")
		}
		if _, _, api, err := service.ResolveIngestionMediaModel(ctx, db, "owner", entity.ModelTypeImage2Text); err == nil || api != nil {
			t.Fatal("uncommitted media escaped transaction")
		}
	}
	if db.Dialector.Name() == "postgres" {
		rejected()
	}
	if chatModel, err := service.ResolveIngestionModel(ctx, tx, "owner", "gpt-4o-mini@OpenAI"); err != nil || chatModel == nil {
		t.Fatalf("transaction chat binding: %v", err)
	}
	if _, _, api, err := service.ResolveIngestionMediaModel(ctx, tx, "owner", entity.ModelTypeImage2Text); err != nil || api == nil || api.RegisteredModelID != vision {
		t.Fatalf("transaction vision binding: %v", err)
	}
	if _, _, api, err := service.ResolveIngestionPDFModel(ctx, tx, "owner", "model:"+vision); err != nil || api == nil || api.RegisteredModelID != vision {
		t.Fatalf("transaction PDF binding: %v", err)
	}
	for _, id := range []*string{nil, &embedding} {
		kb.TenantEmbdID = id
		model, err := service.IngestionEmbeddingModel(ctx, tx, kb)
		if err != nil || model == nil || model.APIConfig == nil || model.APIConfig.RegisteredModelID != embedding || kb.TenantEmbdID != id {
			t.Fatalf("transaction dataset binding: %v", err)
		}
	}
	if err := tx.Rollback().Error; err != nil {
		t.Fatal(err)
	}
	kb.TenantEmbdID = nil
	rejected()
}
