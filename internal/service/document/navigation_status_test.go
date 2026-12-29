package document

import (
	"context"
	"errors"
	"testing"

	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/engine"
	"multirag/internal/entity"
	"multirag/internal/ingestion/knowledge_compile"
	serverconfig "multirag/internal/server/config"
	"multirag/internal/testsupport/scratch"
)

type visibilityIndex struct {
	engine.DocEngine
	available int
	fail      bool
	writes    int
}

func (s *visibilityIndex) ChunkStoreExists(context.Context, string, string) (bool, error) {
	return true, nil
}
func (s *visibilityIndex) DocumentChunkCount(context.Context, string, string, string) (int64, error) {
	return 1, nil
}
func (s *visibilityIndex) UpdateChunks(ctx context.Context, condition, fields map[string]any, base, dataset string) error {
	if condition["doc_id"] != "published" || dataset != "kb" || base != "multirag_owner" {
		return errors.New("wrong scope")
	}
	s.writes++
	s.available = fields["available_int"].(int)
	if s.fail {
		s.fail = false
		return errors.New("lost response")
	}
	return ctx.Err()
}

func TestDocumentNavigationRefreshScratch(t *testing.T) {
	f := scratch.New(t)
	db := f.DB
	if err := db.AutoMigrate(&entity.Knowledgebase{}, &entity.Document{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.KnowledgeCompileDoc{}, &entity.KnowledgeCompileJob{}); err != nil {
		t.Fatal(err)
	}
	active := "1"
	for _, row := range []any{
		&entity.Tenant{ID: "owner", Status: &active},
		&entity.Knowledgebase{ID: "kb", TenantID: "owner", CreatedBy: "owner", Status: &active, Name: "papers", ParserConfig: entity.JSONMap{}},
		&entity.Document{ID: "published", KbID: "kb", CreatedBy: "owner", Status: &active, ParserConfig: entity.JSONMap{}},
	} {
		if err := db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := db.Transaction(func(tx *gorm.DB) error {
		_, err := knowledgecompile.Stage(tx, "owner", "kb", "published", "initial", []map[string]any{{
			"tenant_id": "owner", "kb_id": "kb", "doc_id": "published", "scope_kwd": "doc", "compile_kwd": "tree", "available_int": 0, "id": "root",
		}})
		return err
	}); err != nil {
		t.Fatal(err)
	}
	idx := &visibilityIndex{available: 1}
	service := NewDocumentStatusService(db, idx, serverconfig.EngineElasticsearch)
	service.deletion = NewDocumentDeleteService(db, nil, idx, nil, serverconfig.EngineElasticsearch)
	read := func(status int, seq int64, writes int) {
		t.Helper()
		var state int
		var applied, revision int64
		err := f.Read.QueryRow(`SELECT d.status::int,c.revision,j.revision FROM t_ai_documents d
            JOIN knowledge_compile_docs c ON d.id=c.doc_id AND d.kb_id=c.dataset_id
            JOIN knowledge_compile_jobs j USING(tenant_id,dataset_id)
            WHERE d.id='published' AND c.tenant_id='owner'`).Scan(&state, &applied, &revision)
		if err != nil || state != status || idx.available != status || revision != seq || applied != seq || idx.writes != writes {
			t.Fatal(state, idx.available, revision, applied, idx.writes, err)
		}
	}
	read(1, 1, 0)
	change := func(actor, status string, expected common.ErrorCode) {
		t.Helper()
		_, code, err := service.BatchUpdateDocumentStatus(t.Context(), actor, "kb", status, []string{"published", "published"})
		if code != expected || (err == nil) != (code == common.CodeSuccess) {
			t.Fatal(code, err)
		}
	}
	change("outsider", "0", common.CodeAuthenticationError)
	read(1, 1, 0)
	idx.fail = true
	change("owner", "0", common.CodeServerError)
	read(1, 1, 2)
	change("owner", "0", common.CodeSuccess)
	read(0, 2, 3)
	change("owner", "0", common.CodeSuccess)
	read(0, 2, 4)
	for i := range 2 {
		enabled := 1
		if _, code, err := service.UpdateDatasetDocument(t.Context(), "owner", "kb", "published", &UpdateDatasetDocumentRequest{Enabled: &enabled}, map[string]bool{"enabled": true}); err != nil || code != common.CodeSuccess {
			t.Fatal(code, err)
		}
		read(1, 3, 5+i)
	}
}

func (*visibilityIndex) MetadataStoreExists(context.Context, string) (bool, error) { return false, nil }
