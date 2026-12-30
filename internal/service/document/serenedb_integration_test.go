//go:build integration

package document

import (
	"context"
	"database/sql"
	"errors"
	"os"
	"strings"
	"testing"

	"github.com/google/uuid"
	"multirag/internal/common"
	"multirag/internal/engine/serenedb"
	"multirag/internal/entity"
	serverconfig "multirag/internal/server/config"
	"multirag/internal/testsupport/scratch"
)

// Verify that changes are scoped and compensated against two independent readers.
func TestSereneDBDocumentStatus(t *testing.T) {
	dsn := os.Getenv("SERENEDB_TEST_DSN")
	if dsn == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("requires a dedicated SERENEDB_TEST_DSN")
		}
		t.Skip("requires a dedicated SERENEDB_TEST_DSN")
	}
	t.Setenv("SERENEDB_DSN", dsn)
	owner := strings.ReplaceAll(uuid.NewString(), "-", "")
	table := "multirag_" + owner
	reader, err := sql.Open("postgres", dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer reader.Close()
	defer func() {
		if _, err := reader.Exec("DROP TABLE IF EXISTS " + table); err != nil {
			t.Error(err)
		}
	}()
	idx, err := serenedb.NewEngine(serverconfig.SereneDBConfig{})
	if err != nil {
		t.Fatal(err)
	}
	defer idx.Close()
	f := scratch.New(t)
	db := f.DB
	if err := db.AutoMigrate(&entity.Knowledgebase{}, &entity.Document{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.KnowledgeCompileDoc{}, &entity.KnowledgeCompileJob{}); err != nil {
		t.Fatal(err)
	}
	active := "1"
	for _, row := range []any{
		&entity.Tenant{ID: owner, Status: &active},
		&entity.Knowledgebase{ID: "kb", TenantID: owner, CreatedBy: owner, Status: &active, Name: "papers", ParserConfig: entity.JSONMap{}},
		&entity.Document{ID: "published", KbID: "kb", CreatedBy: owner, Status: &active, ParserConfig: entity.JSONMap{}},
	} {
		if err := db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}

	ctx := t.Context()
	if err := idx.CreateChunkStore(ctx, table, "kb", 4, ""); err != nil {
		t.Fatal(err)
	}
	for kb, key := range map[string]string{"kb": "chunk", "next": "untouched"} {
		if _, err := idx.InsertChunks(ctx, []map[string]any{{"id": key, "doc_id": "published", "available_int": 1, "_order_id": 23, "q_4_vec": []float64{1, 2, 0, 0}}}, table, kb); err != nil {
			t.Fatal(err)
		}
	}
	service := NewDocumentStatusService(db, idx, serverconfig.EngineSereneDB)
	service.deletion = NewDocumentDeleteService(db, nil, idx, nil, serverconfig.EngineSereneDB)
	read := func(status int) {
		t.Helper()
		var source, neighbor, sqlStatus int
		if err := f.Read.QueryRow("SELECT status::int FROM t_ai_documents WHERE id='published'").Scan(&sqlStatus); err != nil {
			t.Fatal(err)
		}
		if err := reader.QueryRow("SELECT available_int FROM " + table + " WHERE id='chunk'").Scan(&source); err != nil {
			t.Fatal(err)
		}
		if err := reader.QueryRow("SELECT available_int FROM " + table + " WHERE id='untouched'").Scan(&neighbor); err != nil {
			t.Fatal(err)
		}
		if source != status || source != sqlStatus || neighbor != 1 {
			t.Fatal(source, sqlStatus, neighbor)
		}
		got, err := idx.GetChunk(ctx, table, "chunk", []string{"kb"})
		if err != nil || (got == nil) != (status == 0) {
			t.Fatal(got, err)
		}
		history, err := service.parseChunkHistory(ctx, table, "kb", []string{"published"})
		if err != nil || len(history) != 1 || history[0]["id"] != "chunk" || history[0]["_order_id"] == nil {
			t.Fatal(history, err)
		}
	}
	change := func(actor, status string, expected common.ErrorCode) {
		t.Helper()
		_, code, err := service.BatchUpdateDocumentStatus(ctx, actor, "kb", status, []string{"published", "published"})
		if code != expected || (err == nil) != (code == common.CodeSuccess) {
			t.Fatal(code, err)
		}
	}
	read(1)
	change("outsider", "0", common.CodeAuthenticationError)
	read(1)
	if err := db.Exec("ALTER TABLE t_ai_documents ADD CONSTRAINT force_failure CHECK(status='1')").Error; err != nil {
		t.Fatal(err)
	}
	change(owner, "0", common.CodeServerError)
	read(1)
	if err := db.Exec("ALTER TABLE t_ai_documents DROP CONSTRAINT force_failure").Error; err != nil {
		t.Fatal(err)
	}
	change(owner, "0", common.CodeSuccess)
	read(0)
	if _, err := idx.InsertChunks(ctx, []map[string]any{{"id": "parent", "doc_id": "published", "available_int": 0}, {"id": "derived", "doc_id": "published", "available_int": 0, "compile_kwd": "tree"}}, table, "kb"); err != nil {
		t.Fatal(err)
	}
	if err := idx.UpdateChunks(ctx, map[string]any{"id": "chunk"}, map[string]any{"mom_id": "parent"}, table, "kb"); err != nil {
		t.Fatal(err)
	}
	enabled := 1
	if _, code, err := service.UpdateDatasetDocument(ctx, owner, "kb", "published", &UpdateDatasetDocumentRequest{Enabled: &enabled}, map[string]bool{"enabled": true}); err != nil || code != common.CodeSuccess {
		t.Fatal(code, err)
	}
	var enabledCount int
	if err := reader.QueryRow("SELECT count(*) FROM " + table + " WHERE kb_id='kb' AND available_int=1 AND id<>'chunk'").Scan(&enabledCount); err != nil || enabledCount != 0 {
		t.Fatal(enabledCount, err)
	}
	if err := reader.QueryRow("SELECT available_int FROM " + table + " WHERE id='chunk'").Scan(&enabledCount); err != nil || enabledCount != 1 {
		t.Fatal(enabledCount, err)
	}
	// Rename and retire the source with the production deletion service.
	// SQL counters can lag the external writes and must never skip cleanup.
	if err := db.AutoMigrate(&entity.Task{}, &entity.File{}, &entity.File2Document{}); err != nil {
		t.Fatal(err)
	}
	if err := db.Model(&entity.Knowledgebase{}).Where("id=?", "kb").Updates(map[string]any{"name": "renamed", "doc_num": 1}).Error; err != nil {
		t.Fatal(err)
	}
	if err := idx.CreateMetadataStore(ctx, owner); err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := idx.DropMetadataStore(context.Background(), owner); err != nil {
			t.Error(err)
		}
	}()
	if _, err := idx.InsertMetadata(ctx, []map[string]any{{"id": "published", "kb_id": "kb", "meta_fields": map[string]any{"status": "current"}}, {"id": "neighbor", "kb_id": "next", "meta_fields": map[string]any{"status": "kept"}}}, owner); err != nil {
		t.Fatal(err)
	}
	deleter := NewDocumentDeleteService(db, f.Redis, idx, f.Store, serverconfig.EngineSereneDB)
	cancelled, cancel := context.WithCancel(ctx)
	cancel()
	if n, err := deleter.DeleteDocuments(cancelled, "kb", owner, []string{"published"}, false); n != 0 || !errors.Is(err, context.Canceled) {
		t.Fatal(n, err)
	}
	if n, err := deleter.DeleteDocuments(ctx, "kb", "outsider", []string{"published"}, false); n != 0 || !errors.Is(err, ErrDocumentDeleteForbidden) {
		t.Fatal(n, err)
	}
	if err := reader.QueryRow("SELECT count(*) FROM " + table + " WHERE kb_id='kb'").Scan(&enabledCount); err != nil || enabledCount != 3 {
		t.Fatal(enabledCount, err)
	}
	if n, err := deleter.DeleteDocuments(ctx, "kb", owner, []string{"published", "published"}, false); n != 1 || err != nil {
		t.Fatal(n, err)
	}
	var count int
	if err := f.Read.QueryRow("SELECT doc_num FROM t_ai_knowledgebases WHERE id='kb'").Scan(&count); err != nil || count != 0 {
		t.Fatal(count, err)
	}
	if err := f.Read.QueryRow("SELECT count(*) FROM t_ai_documents WHERE id='published'").Scan(&count); err != nil || count != 0 {
		t.Fatal(count, err)
	}
	if err := reader.QueryRow("SELECT count(*) FROM " + table + " WHERE kb_id='kb'").Scan(&count); err != nil || count != 0 {
		t.Fatal(count, err)
	}
	var retained string
	if err := reader.QueryRow("SELECT id FROM multirag_doc_meta_" + owner).Scan(&retained); err != nil || retained != "neighbor" {
		t.Fatal(retained, err)
	}
	if err := idx.DropChunkStore(ctx, table, "kb"); err != nil {
		t.Fatal(err)
	}
	var key string
	if err := reader.QueryRow("SELECT id FROM " + table).Scan(&key); err != nil || key != "untouched" {
		t.Fatal(key, err)
	}
}
