package service_test

import (
	serverconfig "multirag/internal/server/config"
	docsvc "multirag/internal/service/document"

	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/gin-gonic/gin"
	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/router"

	"multirag/internal/server/local"
	"multirag/internal/service"
	"multirag/internal/testsupport"
	"multirag/internal/testsupport/scratch"
	"multirag/internal/utility"
)

// Registration starts with no indexed rows. Exercise the real reset and
// authorization path with an empty chunk and metadata store.
type emptySnapshotIndex struct{ engine.DocEngine }

func (emptySnapshotIndex) MetadataStoreExists(ctx context.Context, _ string) (bool, error) {
	return false, ctx.Err()
}
func (emptySnapshotIndex) ChunkStoreExists(ctx context.Context, _, _ string) (bool, error) {
	return false, ctx.Err()
}

type documentSnapshotAPI struct {
	*scratch.Services
	api      *httptest.Server
	outsider string
	keys     map[string]string
}

func (f *documentSnapshotAPI) add(t *testing.T, row any) {
	t.Helper()
	if err := f.DB.Create(row).Error; err != nil {
		t.Fatal(err)
	}
}

func newDocumentSnapshotAPI(t *testing.T) *documentSnapshotAPI {
	t.Helper()
	f := scratch.New(t)
	oldDB, admin := dao.DB, local.GetAdminStatus()
	dao.DB = f.DB
	local.SetAdminStatus(0, "isolated document registration")
	t.Cleanup(func() { dao.DB = oldDB; local.SetAdminStatus(admin.Status, admin.Reason) })
	if err := f.DB.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.APIToken{}, &entity.Knowledgebase{}, &entity.Document{}, &entity.UserCanvas{}, &entity.File{}, &entity.File2Document{}); err != nil {
		t.Fatal(err)
	}
	owner, outsider, active := f.Prefix, utility.GenerateUUID(), "1"
	keys := map[string]string{owner: utility.GenerateUUID(), outsider: utility.GenerateUUID()}
	fixture := &documentSnapshotAPI{Services: f, outsider: outsider, keys: keys}
	for id, key := range keys {
		fixture.add(t, &entity.User{ID: id, Nickname: id, Email: id + "@test.invalid", AccessToken: &key, Status: &active, IsActive: true, IsAuthenticated: true})
		fixture.add(t, &entity.Tenant{ID: id, Status: &active})
		fixture.add(t, &entity.UserTenant{ID: utility.GenerateUUID(), UserID: id, TenantID: id, Role: "owner", Status: &active})
		fixture.add(t, &entity.APIToken{TenantID: id, Token: key})
	}

	index := emptySnapshotIndex{}
	svc := docsvc.NewDocumentService(index)
	svc.SetDocumentDeleteService(docsvc.NewDocumentDeleteService(f.DB, f.Redis, index, f.Store, serverconfig.EngineElasticsearch))
	app := gin.New()
	router.NewRouter(handler.NewAuthHandler(), nil, nil, handler.NewDocumentHandler(svc), nil, handler.NewSystemHandler(service.NewSystemService()), nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil).Setup(app)
	fixture.api = testsupport.NewHTTP(t, app)

	return fixture
}

func TestCreateDocumentPipelineSnapshotHTTP(t *testing.T) {
	f := newDocumentSnapshotAPI(t)
	owner, outsider, active := f.Prefix, f.outsider, "1"
	id, first, second := utility.GenerateUUID(), "first-canvas", "second-canvas"
	initial := entity.JSONMap{"Parser:initial": map[string]any{"pdf": map[string]any{"layout_recognize": "Plain Text"}}}
	changed := entity.JSONMap{"Extractor:next": map[string]any{"llm_id": "org/model @revision", "enabled": false}, "Parser:next": map[string]any{"pdf": map[string]any{"pages": []any{float64(1), float64(4)}}}}
	f.add(t, &entity.Knowledgebase{ID: id, TenantID: owner, CreatedBy: owner, Name: "documents", Status: &active, Permission: "me", ParserID: "naive", PipelineID: &first, ParserConfig: initial})
	endpoint := "/api/v1/datasets/" + id + "/documents?type=empty"
	post := func(path, actor, name string, want int, code common.ErrorCode) entity.Document {
		t.Helper()
		raw, err := json.Marshal(map[string]any{"name": name, "kb_id": id, "type": "virtual", "parser_id": "manual", "created_by": outsider, "pipeline_id": "forged", "parser_config": map[string]any{"Parser:forged": true}})
		if err != nil {
			t.Fatal(err)
		}
		req, err := http.NewRequestWithContext(t.Context(), http.MethodPost, f.api.URL+path, bytes.NewReader(raw))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Content-Type", "application/json")
		if actor != "" {
			req.Header.Set("Authorization", "Bearer "+f.keys[actor])
		}
		resp, err := f.api.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		if want == http.StatusNotFound {
			if resp.StatusCode != want {
				t.Fatalf("retired route: HTTP %d", resp.StatusCode)
			}
			return entity.Document{}
		}
		var result struct {
			Code common.ErrorCode `json:"code"`
			Data struct {
				entity.Document
				DatasetID string `json:"dataset_id"`
			} `json:"data"`
		}
		if err := json.NewDecoder(resp.Body).Decode(&result); err != nil || resp.StatusCode != want {
			t.Fatalf("registration: HTTP %d, want %d, decode=%v", resp.StatusCode, want, err)
		}
		if want == http.StatusOK && result.Code != code {
			t.Fatalf("%s: response code %d, want %d", name, result.Code, code)
		}
		result.Data.Document.KbID = result.Data.DatasetID
		return result.Data.Document
	}
	post("/api/v1/documents", owner, "retired", http.StatusNotFound, 0)
	post(endpoint, "", "anonymous", http.StatusUnauthorized, 0)
	post(endpoint, outsider, "denied", http.StatusOK, common.CodeAuthenticationError)
	var unauthorized int
	if err := f.Read.QueryRow("SELECT count(*) FROM t_ai_documents WHERE kb_id=$1", id).Scan(&unauthorized); err != nil || unauthorized != 0 {
		t.Fatal("unauthorized document created", unauthorized, err)
	}
	check := func(doc entity.Document, expected string, config entity.JSONMap, count int) {
		t.Helper()
		if doc.ID == "" || doc.CreatedBy != owner || doc.KbID != id || doc.ParserID != "" || doc.PipelineID == nil || *doc.PipelineID != expected || !reflect.DeepEqual(doc.ParserConfig, config) {
			t.Errorf("wrong HTTP snapshot: parser=%s pipeline=%v config=%v", doc.ParserID, doc.PipelineID, doc.ParserConfig)
		}
		raw, err := json.Marshal(config)
		if err != nil {
			t.Fatal(err)
		}
		var ok bool
		err = f.Read.QueryRowContext(t.Context(), `SELECT d.created_by=$3 AND d.parser_id='' AND d.pipeline_id=$4 AND d.parser_config=$5::jsonb
     AND k.pipeline_id=$4 AND k.parser_config=$5::jsonb AND k.doc_num=$6
     AND (SELECT count(*) FROM t_ai_documents WHERE kb_id=$1)=$6
     FROM t_ai_documents d JOIN t_ai_knowledgebases k ON d.kb_id=k.id WHERE d.kb_id=$1 AND d.id=$2`, id, doc.ID, owner, expected, string(raw), count).Scan(&ok)
		if err != nil || !ok {
			t.Errorf("independent document and dataset snapshot mismatch for %s: %v", expected, err)
		}
	}
	saved := post(endpoint, owner, "first", http.StatusOK, common.CodeSuccess)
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
	check(post(endpoint, owner, "second", http.StatusOK, common.CodeSuccess), second, changed, 2)
	if !switched.Load() {
		t.Fatal("dataset never switched before registration")
	}
	var unchanged bool
	if err := f.Read.QueryRow("SELECT pipeline_id=$1 AND parser_config ? 'Parser:initial' FROM t_ai_documents WHERE id=$2", first, saved.ID).Scan(&unchanged); err != nil || !unchanged {
		t.Error("previous document snapshot changed", err)
	}
}

func TestSwitchDocumentPipelineSnapshotHTTP(t *testing.T) {
	f := newDocumentSnapshotAPI(t)
	owner, active, kb, doc := f.Prefix, "1", utility.GenerateUUID(), utility.GenerateUUID()
	old, selected, other, name := "deleted-canvas", "dataset-canvas", "other-canvas", "fixture.txt"
	node := func(component string) any {
		return map[string]any{"obj": map[string]any{"component_name": component, "params": map[string]any{"mode": "canvas", "enabled": false, "pdf": map[string]any{}, "llm_id": ""}}}
	}
	graph := map[string]any{"components": map[string]any{"File": node("File"), "Parser:initial": node("Parser"), "prep": node("Extractor"), "chunker": node("TokenChunker")}}
	f.add(t, &entity.UserCanvas{ID: selected, UserID: owner, CanvasCategory: "dataflow_canvas", DSL: entity.JSONMap{"dsl": graph}})
	f.add(t, &entity.UserCanvas{ID: other, UserID: owner, CanvasCategory: "dataflow_canvas", DSL: graph})
	f.add(t, &entity.UserCanvas{ID: "chat", UserID: owner, CanvasCategory: "agent_canvas", DSL: graph})
	f.add(t, &entity.UserCanvas{ID: "foreign", UserID: f.outsider, CanvasCategory: "dataflow_canvas", DSL: graph})
	f.add(t, &entity.UserCanvas{ID: "colliding", UserID: owner, CanvasCategory: "dataflow_canvas", DSL: entity.JSONMap{"components": map[string]any{"metadata": node("Parser")}}})
	kbConfig := entity.JSONMap{
		"Parser:initial": map[string]any{"pdf": map[string]any{"layout": "dataset", "keep": true}},
		"prep":           map[string]any{"llm_id": "tenant @revision"}, "llm_id": "dataset-model",
	}
	f.add(t, &entity.Knowledgebase{ID: kb, TenantID: owner, CreatedBy: owner, Name: "documents", Status: &active, Permission: "me", ParserID: "naive", PipelineID: &selected, ParserConfig: kbConfig})
	global := entity.JSONMap{"llm_id": "document-model", "metadata": map[string]any{"label": "keep"}, "raptor": map[string]any{"use_raptor": false}, "Parser:unused": map[string]any{"hidden": true}, "ext": map[string]any{"one": "kept"}}
	initial := common.DeepMergeMaps(global, map[string]any{"Parser:initial": map[string]any{"pdf": map[string]any{"layout": "stale", "old": true}}, "prep": map[string]any{"llm_id": "stale"}, "chunker": map[string]any{"mode": "stale"}})
	f.add(t, &entity.Document{ID: doc, KbID: kb, CreatedBy: owner, Status: &active, Name: &name, ParserID: "manual", PipelineID: &old, ParserConfig: initial})
	endpoint := f.api.URL + "/api/v1/datasets/" + kb + "/documents/" + doc
	check := func(body string, wantCode common.ErrorCode, pipeline *string, config entity.JSONMap) {
		t.Helper()
		req, err := http.NewRequestWithContext(t.Context(), http.MethodPatch, endpoint, strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer "+f.keys[owner])
		resp, err := f.api.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		var result struct {
			Code common.ErrorCode `json:"code"`
			Data struct {
				PipelineID   *string        `json:"pipeline_id"`
				ParserConfig entity.JSONMap `json:"parser_config"`
			} `json:"data"`
		}
		if err := json.NewDecoder(resp.Body).Decode(&result); err != nil || resp.StatusCode != http.StatusOK || result.Code != wantCode {
			t.Fatalf("PATCH %s got HTTP %d code %d want %d: %v", body, resp.StatusCode, result.Code, wantCode, err)
		}
		if wantCode == common.CodeSuccess && (!reflect.DeepEqual(result.Data.PipelineID, pipeline) || !reflect.DeepEqual(result.Data.ParserConfig, config)) {
			t.Errorf("PATCH %s returned stale or incomplete parameters: %v", body, result.Data.ParserConfig)
		}
		expected, err := json.Marshal(config)
		if err != nil {
			t.Fatal(err)
		}
		original, err := json.Marshal(kbConfig)
		if err != nil {
			t.Fatal(err)
		}
		var ok bool
		err = f.Read.QueryRowContext(t.Context(), `SELECT (d.pipeline_id IS NOT DISTINCT FROM $2::varchar) AND d.parser_config=$3::jsonb
  AND k.pipeline_id=$4 AND k.parser_config=$5::jsonb
  FROM t_ai_documents d JOIN t_ai_knowledgebases k ON k.id=d.kb_id WHERE d.id=$1`, doc, pipeline, string(expected), selected, string(original)).Scan(&ok)
		if err != nil || !ok {
			t.Errorf("PATCH %s independent SQL mismatch: %v", body, err)
		}
	}
	// A legacy selector must not silently switch the document or its mode.
	check(`{"pipeline_id":"other-canvas","parser_config":{"prep":{"enabled":true}}}`, common.CodeDataError, &old, initial)
	check(`{"parse_type":2,"pipeline_id":"foreign"}`, common.CodeDataError, &old, initial)
	check(`{"parse_type":2,"pipeline_id":"chat"}`, common.CodeDataError, &old, initial)
	check(`{"parse_type":2,"pipeline_id":"missing"}`, common.CodeDataError, &old, initial)
	plain := common.DeepMergeMaps(global, map[string]any{"prep": map[string]any{"enabled": true}})
	check(`{"parse_type":2,"pipeline_id":"other-canvas","parser_config":{"prep":{"enabled":true}}}`, 0, &other, plain)
	check(`{"parse_type":2,"pipeline_id":"other-canvas"}`, 0, &other, plain)
	check(`{"parser_config":{"prep":{"outputs":{}}}}`, common.CodeDataError, &other, plain)
	check(`{"parser_config":{"prep":{"enabled":true,"wire":"bad"},"Parser:unknown":{"x":true}}}`, common.CodeDataError, &other, plain)
	check(`{"parser_config":{"prep":{"enabled":false,"wire":"bad"}}}`, common.CodeDataError, &other, plain)
	check(`{"parser_config":{"Parser:unknown":{"x":true}}}`, common.CodeDataError, &other, plain)
	check(`{"parse_type":2,"pipeline_id":"other-canvas","parser_config":{"File":{"location":"bad"}}}`, common.CodeDataError, &other, plain)
	inherited := common.DeepMergeMaps(global, map[string]any{"Parser:initial": kbConfig["Parser:initial"], "prep": kbConfig["prep"]})
	check(`{"pipeline_id":null}`, common.CodeDataError, &other, plain)
	check(`{"parse_type":2,"pipeline_id":null}`, common.CodeDataError, &other, plain)
	check(`{"parse_type":2,"pipeline_id":"dataset-canvas"}`, 0, &selected, inherited)
	check(`{"parse_type":2,"pipeline_id":"other-canvas"}`, 0, &other, global)
	edited := common.DeepMergeMaps(inherited, map[string]any{"Parser:initial": map[string]any{"pdf": map[string]any{"layout": "document"}}})
	check(`{"parse_type":2,"pipeline_id":"dataset-canvas","parser_config":{"Parser:initial":{"pdf":{"layout":"document"}}}}`, 0, &selected, edited)
	check(`{"parse_type":2,"pipeline_id":"colliding"}`, common.CodeDataError, &selected, edited)
	check(`{"parse_type":2,"pipeline_id":"other-canvas","parser_config":{"File":{"location":"forged"}}}`, common.CodeDataError, &selected, edited)
	check(`{"parse_type":2,"pipeline_id":"other-canvas","parser_config":{"prep":{"outputs":{}}}}`, common.CodeDataError, &selected, edited)
	check(`{"parse_type":2,"pipeline_id":"other-canvas","parser_config":{"prep":false}}`, common.CodeDataError, &selected, edited)
	check(`{"parse_type":2,"pipeline_id":"other-canvas"}`, 0, &other, global)
	for _, invalid := range []entity.JSONMap{
		{"File": map[string]any{"location": "forged"}},
		{"prep": map[string]any{"outputs": map[string]any{}}},
		{"prep": false},
	} {
		kbConfig = invalid
		if err := f.DB.Model(&entity.Knowledgebase{}).Where("id=?", kb).Update("parser_config", invalid).Error; err != nil {
			t.Fatal(err)
		}
		check(`{"parse_type":2,"pipeline_id":"dataset-canvas"}`, common.CodeDataError, &other, global)
	}

}
