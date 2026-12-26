package service_test

import (
	"bytes"
	"encoding/json"
	"net/http"
	"reflect"
	"sync/atomic"
	"testing"

	"github.com/gin-gonic/gin"
	"gorm.io/gorm"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/router"
	"multirag/internal/server/local"
	"multirag/internal/service"
	"multirag/internal/testsupport"
	"multirag/internal/testsupport/scratch"
	"multirag/internal/utility"
)

func TestCreateDocumentPipelineSnapshotHTTP(t *testing.T) {
	f := scratch.New(t)
	oldDB, admin := dao.DB, local.GetAdminStatus()
	dao.DB = f.DB
	local.SetAdminStatus(0, "isolated document registration")
	t.Cleanup(func() { dao.DB = oldDB; local.SetAdminStatus(admin.Status, admin.Reason) })
	if err := f.DB.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.APIToken{}, &entity.Knowledgebase{}, &entity.Document{}, &entity.File{}, &entity.File2Document{}); err != nil {
		t.Fatal(err)
	}
	owner, outsider, active := f.Prefix, utility.GenerateUUID(), "1"
	add := func(row any) {
		t.Helper()
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	keys := map[string]string{owner: utility.GenerateUUID(), outsider: utility.GenerateUUID()}
	for id, key := range keys {
		add(&entity.User{ID: id, Nickname: id, Email: id + "@test.invalid", AccessToken: &key, Status: &active, IsActive: true, IsAuthenticated: true})
		add(&entity.Tenant{ID: id, Status: &active})
		add(&entity.UserTenant{ID: utility.GenerateUUID(), UserID: id, TenantID: id, Role: "owner", Status: &active})
		add(&entity.APIToken{TenantID: id, Token: key})
	}
	id, first, second := utility.GenerateUUID(), "first-canvas", "second-canvas"
	initial := entity.JSONMap{"Parser:initial": map[string]any{"pdf": map[string]any{"layout_recognize": "Plain Text"}}}
	changed := entity.JSONMap{"Extractor:next": map[string]any{"llm_id": "org/model @revision", "enabled": false}, "Parser:next": map[string]any{"pdf": map[string]any{"pages": []any{float64(1), float64(4)}}}}
	add(&entity.Knowledgebase{ID: id, TenantID: owner, CreatedBy: owner, Name: "documents", Status: &active, Permission: "me", ParserID: "naive", PipelineID: &first, ParserConfig: initial})
	app := gin.New()
	router.NewRouter(handler.NewAuthHandler(), nil, nil, handler.NewDocumentHandler(service.NewDocumentService()), nil, handler.NewSystemHandler(service.NewSystemService()), nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil).Setup(app)
	api := testsupport.NewHTTP(t, app)
	post := func(actor, name string, want int) entity.Document {
		t.Helper()
		raw, err := json.Marshal(map[string]any{"name": name, "kb_id": id, "type": "virtual", "parser_id": "manual", "created_by": outsider, "pipeline_id": "forged", "parser_config": map[string]any{"Parser:forged": true}})
		if err != nil {
			t.Fatal(err)
		}
		req, err := http.NewRequestWithContext(t.Context(), http.MethodPost, api.URL+"/api/v1/documents", bytes.NewReader(raw))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Content-Type", "application/json")
		if actor != "" {
			req.Header.Set("Authorization", "Bearer "+keys[actor])
		}
		resp, err := api.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		var result struct {
			Data entity.Document `json:"data"`
		}
		if err := json.NewDecoder(resp.Body).Decode(&result); err != nil || resp.StatusCode != want {
			t.Fatalf("registration: HTTP %d, want %d, decode=%v", resp.StatusCode, want, err)
		}
		return result.Data
	}
	post("", "anonymous", http.StatusUnauthorized)
	post(outsider, "denied", http.StatusInternalServerError)
	check := func(doc entity.Document, expected string, config entity.JSONMap, count int) {
		t.Helper()
		if doc.ID == "" || doc.CreatedBy != owner || doc.KbID != id || doc.ParserID != "manual" || doc.PipelineID == nil || *doc.PipelineID != expected || !reflect.DeepEqual(doc.ParserConfig, config) {
			t.Errorf("wrong HTTP snapshot: parser=%s pipeline=%v config=%v", doc.ParserID, doc.PipelineID, doc.ParserConfig)
		}
		raw, err := json.Marshal(config)
		if err != nil {
			t.Fatal(err)
		}
		var ok bool
		err = f.Read.QueryRowContext(t.Context(), `SELECT d.created_by=$3 AND d.pipeline_id=$4 AND d.parser_config=$5::jsonb
     AND k.pipeline_id=$4 AND k.parser_config=$5::jsonb AND k.doc_num=$6
     AND (SELECT count(*) FROM t_ai_documents WHERE kb_id=$1)=$6
     FROM t_ai_documents d JOIN t_ai_knowledgebases k ON d.kb_id=k.id WHERE d.kb_id=$1 AND d.id=$2`, id, doc.ID, owner, expected, string(raw), count).Scan(&ok)
		if err != nil || !ok {
			t.Errorf("independent document and dataset snapshot mismatch for %s: %v", expected, err)
		}
	}
	saved := post(owner, "first", http.StatusOK)
	check(saved, first, initial, 1)
	// Commit a dataset switch between the preliminary visibility read and the
	// write lock. The document must take both fields from the locked version.
	var switched atomic.Bool
	if err := f.DB.Callback().Query().After("gorm:query").Register("test:switch-dataset-pipeline", func(tx *gorm.DB) {
		kb, ok := tx.Statement.Dest.(*entity.Knowledgebase)
		if !ok || kb.ID != id || tx.Statement.Clauses["FOR"].Expression != nil || !switched.CompareAndSwap(false, true) {
			return
		}
		raw, err := json.Marshal(changed)
		if err == nil {
			_, err = f.Read.ExecContext(tx.Statement.Context, "UPDATE t_ai_knowledgebases SET pipeline_id=$1, parser_config=$2::jsonb WHERE id=$3", second, string(raw), id)
		}
		if err != nil {
			tx.AddError(err)
		}
	}); err != nil {
		t.Fatal(err)
	}
	check(post(owner, "second", http.StatusOK), second, changed, 2)
	if !switched.Load() {
		t.Fatal("dataset never switched before registration")
	}
	var unchanged bool
	if err := f.Read.QueryRow("SELECT pipeline_id=$1 AND parser_config ? 'Parser:initial' FROM t_ai_documents WHERE id=$2", first, saved.ID).Scan(&unchanged); err != nil || !unchanged {
		t.Error("previous document snapshot changed", err)
	}
}
