package router

import (
	datasetsvc "multirag/internal/service/dataset"
	filesvc "multirag/internal/service/file"

	modelModule "multirag/internal/entity/models"

	"bytes"
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	rawredis "github.com/redis/go-redis/v9"
	"go.uber.org/zap"
	"gorm.io/gorm"
	"multirag/internal/common"
	"multirag/internal/dao"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/server"
	"multirag/internal/server/local"
	"multirag/internal/service"
	"multirag/internal/testsupport"
	"multirag/internal/testsupport/scratch"
	"multirag/internal/utility"
)

// after22SharedVariables keeps signing-key initialization off shared Redis.
// Authentication still uses the production JWT verifier and SQL user lookup.
type after22SharedVariables struct{ key string }

func (s *after22SharedVariables) Get(context.Context, string) (string, error) { return s.key, nil }
func (s *after22SharedVariables) Set(_ context.Context, _ string, value string, _ time.Duration) bool {
	s.key = value
	return true
}
func (s *after22SharedVariables) SetNX(_ context.Context, _ string, value string, _ time.Duration) (bool, error) {
	if s.key != "" {
		return false, nil
	}
	s.key = value
	return true, nil
}

// TestAfter22SharedRouterJWTSQLObjects exercises the actual Router.Setup and
// signed JWT middleware. PostgreSQL, MinIO and HTTP are real owned resources;
// only the remote OpenAI origin is replaced by an owned protocol fixture.
func TestAfter22SharedRouterJWTSQLObjects(t *testing.T) {
	env := scratch.New(t)
	previousDB, previousLogger := dao.DB, common.Logger
	previousKey, previousAdmin, previousMode := server.GetSecretKey(), local.GetAdminStatus(), gin.Mode()
	dao.DB, common.Logger = env.DB, zap.NewNop()
	t.Cleanup(func() {
		server.SetSecretKey(previousKey)
		local.SetAdminStatus(previousAdmin.Status, previousAdmin.Reason)
		gin.SetMode(previousMode)
		dao.DB, common.Logger = previousDB, previousLogger
	})
	key := uuid.NewString() + uuid.NewString()
	env.Journal.Event("reserve-process-signing-key", map[string]any{"storage": "process memory", "shared_redis": false})
	if err := server.InitVariables(t.Context(), &after22SharedVariables{key: key}); err != nil {
		t.Fatal("initialize process signing variables")
	}
	server.SetSecretKey(key)
	local.SetAdminStatus(0, "owned after22 shared router acceptance")
	gin.SetMode(gin.TestMode)

	projectRoot := filepath.Join("..", "..")
	if _, err := os.Stat("go.mod"); err == nil {
		projectRoot = "."
	}
	t.Chdir(projectRoot)
	env.Journal.Event("reserve-shared-schema", map[string]any{"database": env.Database, "schema": "usr_ai", "tables": []string{
		"t_ai_users", "t_ai_tenants", "t_ai_user_tenants", "t_ai_tenant_llms", "tenant_model_provider", "tenant_model_instance", "tenant_model",
		"t_ai_files", "t_ai_file2documents", "t_ai_file_commits", "t_ai_file_commit_items", "t_ai_knowledgebases", "t_ai_documents", "t_ai_compilation_versions", "t_ai_compilation_template_groups", "knowledge_compile_jobs", "knowledge_compile_docs",
		"t_ai_user_canvases", "t_ai_user_canvas_version", "t_ai_tasks",
	}})
	if err := env.DB.AutoMigrate(
		&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.TenantLLM{},
		&entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{},
		&entity.File{}, &entity.File2Document{}, &entity.FileCommit{}, &entity.FileCommitItem{}, &entity.Knowledgebase{}, &entity.Document{}, &entity.CompilationVersion{}, &entity.CompilationTemplateGroup{}, &entity.KnowledgeCompileJob{}, &entity.KnowledgeCompileDoc{},
		&entity.UserCanvas{}, &entity.UserCanvasVersion{}, &entity.Task{},
	); err != nil {
		t.Fatal("initialize owned shared-contract tables")
	}
	// Reserve generated FileCommit/FileCommitItem identities as well as fixtures
	// before GORM reaches the SQL INSERT. No credential fields enter the journal.
	callbackName := env.Prefix + "_shared_rows"
	if err := env.DB.Callback().Create().Before("gorm:create").Register(callbackName, func(tx *gorm.DB) {
		ids := []any{}
		var collect func(reflect.Value)
		collect = func(value reflect.Value) {
			if !value.IsValid() {
				return
			}
			if value.Kind() == reflect.Pointer || value.Kind() == reflect.Interface {
				if !value.IsNil() {
					collect(value.Elem())
				}
				return
			}
			if value.Kind() == reflect.Slice || value.Kind() == reflect.Array {
				for i := 0; i < value.Len(); i++ {
					collect(value.Index(i))
				}
			} else if value.Kind() == reflect.Struct {
				if id := value.FieldByName("ID"); id.IsValid() && id.CanInterface() {
					ids = append(ids, id.Interface())
				}
			}
		}
		collect(tx.Statement.ReflectValue)
		env.Journal.Event("reserve-shared-SQL-rows", map[string]any{"table": tx.Statement.Table, "ids": ids})
	}); err != nil {
		t.Fatal("register owned SQL row reservation")
	}
	t.Cleanup(func() { _ = env.DB.Callback().Create().Remove(callbackName) })

	owner, foreign, rootID, folderID, fileID := after22SharedID(), after22SharedID(), after22SharedID(), after22SharedID(), after22SharedID()
	active, modelType, modelName, credential := "1", "chat", "gpt-4o", "after22-owned-provider-key"
	create := func(row any) {
		t.Helper()
		if err := env.DB.Create(row).Error; err != nil {
			t.Fatalf("create owned fixture row (%T)", row)
		}
	}
	tokens := map[string]string{}
	for _, id := range []string{owner, foreign} {
		create(&entity.User{ID: id, Email: id + "@after22.invalid", Nickname: "owned shared router", Status: &active, IsActive: true, IsAuthenticated: true})
		create(&entity.Tenant{ID: id, Status: &active})
		create(&entity.UserTenant{ID: after22SharedID(), UserID: id, TenantID: id, InvitedBy: id, Role: "owner", Status: &active})
		token, err := utility.SignUserJWT(id, server.GetSecretKey())
		if err != nil {
			t.Fatal("sign actual user JWT")
		}
		tokens[id] = token
	}
	create(&entity.File{ID: rootID, ParentID: rootID, TenantID: owner, CreatedBy: owner, Name: "/", Type: "folder"})
	create(&entity.File{ID: folderID, ParentID: rootID, TenantID: owner, CreatedBy: owner, Name: "owned workspace", Type: "folder"})

	var providerCalls atomic.Int32
	vendor := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		providerCalls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		if req.Method != http.MethodPost || req.URL.Path != "/v1/chat/completions" {
			t.Error("provider driver used an unexpected method or path")
			w.WriteHeader(http.StatusNotFound)
			_, _ = io.WriteString(w, `{"error":{"message":"owned route mismatch"}}`)
			return
		}
		if req.Header.Get("Authorization") != "Bearer "+credential {
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = io.WriteString(w, `{"error":{"message":"owned credential rejected"}}`)
			return
		}
		_, _ = io.WriteString(w, `{"choices":[{"message":{"content":"OK"}}]}`)
	}))
	baseURL := vendor.URL + "/v1"
	create(&entity.TenantLLM{ID: 1001, TenantID: owner, LLMFactory: "OpenAI", LLMName: &modelName, ModelType: &modelType, APIKey: &credential, APIBase: &baseURL, Status: active})
	create(&entity.TenantLLM{ID: 1002, TenantID: foreign, LLMFactory: "OpenAI", LLMName: &modelName, ModelType: &modelType, APIKey: &credential, APIBase: &baseURL, Status: active})
	catalog, err := modelModule.NewProviderManager(filepath.Join("configs", "models"))
	if err != nil || catalog.FindProvider("OpenAI") == nil {
		t.Fatal("load actual OpenAI provider catalog")
	}
	// Replace only this private catalog's origin, including its fallback URL, so
	// a regression cannot send the fixture credential to a public provider.
	catalog.FindProvider("OpenAI").URL = map[string]string{"default": baseURL}
	models := service.NewModelProviderServiceWithCatalog(catalog, nil)
	r := NewRouter(handler.NewAuthHandler(), nil, handler.NewTenantHandler(service.NewTenantServiceWithModels(models), nil), nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, handler.NewProviderHandler(nil, models), nil, nil, nil, nil)
	r.datasetsHandler = handler.NewDatasetsHandler(datasetsvc.NewDatasetService())
	r.taskHandler = handler.NewTaskHandler(service.NewTaskService(env.DB, env.Redis))
	r.SetFileCommitHandler(handler.NewFileCommitHandler(&filesvc.FileCommitService{DB: env.DB, Store: env.Store}))
	app := gin.New()
	r.Setup(app)
	for _, retired := range []string{"DELETE /api/v1/agents/:agent_id/run", "PATCH /api/v1/models", "GET /api/v1/providers/:provider_name/connection"} {
		for _, route := range app.Routes() {
			if route.Method+" "+route.Path == retired {
				t.Fatalf("retired shared route remains: %s", retired)
			}
		}
	}
	api := testsupport.NewHTTP(t, app)
	client := api.Client()
	client.Timeout = 10 * time.Second
	call := func(t *testing.T, actor, method, path string, payload any) (int, []byte) {
		t.Helper()
		var body io.Reader
		if payload != nil {
			raw, err := json.Marshal(payload)
			if err != nil {
				t.Fatal("encode shared-contract request")
			}
			body = bytes.NewReader(raw)
		}
		req, err := http.NewRequestWithContext(t.Context(), method, api.URL+path, body)
		if err != nil {
			t.Fatal("construct shared-contract request")
		}
		req.Header.Set("Content-Type", "application/json")
		if actor != "" {
			req.Header.Set("Authorization", "Bearer "+tokens[actor])
		}
		response, err := client.Do(req)
		if err != nil {
			t.Fatal("shared-contract HTTP request failed")
		}
		defer response.Body.Close()
		raw, err := io.ReadAll(io.LimitReader(response.Body, 2<<20))
		if err != nil {
			t.Fatal("read shared-contract response")
		}
		if bytes.Contains(raw, []byte(credential)) || bytes.Contains(raw, []byte(baseURL)) {
			t.Fatal("shared route exposed provider credentials or private endpoint")
		}
		return response.StatusCode, raw
	}
	success := func(t *testing.T, status int, raw []byte, destination any) {
		t.Helper()
		var result struct {
			Code *common.ErrorCode `json:"code"`
			Data json.RawMessage   `json:"data"`
		}
		if status != http.StatusOK || json.Unmarshal(raw, &result) != nil || result.Code == nil || *result.Code != common.CodeSuccess {
			t.Fatalf("shared route did not succeed: status=%d", status)
		}
		if destination != nil && json.Unmarshal(result.Data, destination) != nil {
			t.Fatal("shared route returned the wrong data contract")
		}
	}

	t.Run("compilation_routes", func(t *testing.T) {
		kb := after22SharedID()
		create(&entity.Knowledgebase{ID: kb, Name: "Scoped articles", TenantID: owner, CreatedBy: owner, Permission: "me", Status: &active})
		base := "/api/v1/datasets/" + kb
		all := map[string]bool{}
		for _, r := range app.Routes() {
			all[r.Method+" "+r.Path] = true
		}
		for _, path := range []string{
			"GET /compilation-templates/builtins", "GET /compilation-templates/wiki-presets",
			"GET /compilation-template-groups", "GET /compilation-template-groups/:group_id", "POST /compilation-template-groups", "PUT /compilation-template-groups/:group_id", "DELETE /compilation-template-groups/:group_id",
			"GET /datasets/:dataset_id/artifacts", "HEAD /datasets/:dataset_id/artifacts", "GET /datasets/:dataset_id/artifacts/topics",
			"GET /datasets/:dataset_id/artifacts/graph", "GET /datasets/:dataset_id/artifacts/alteration", "GET /datasets/:dataset_id/artifacts/structure",
			"GET /datasets/:dataset_id/artifacts/:page_type/*slug", "PUT /datasets/:dataset_id/artifacts/:page_type/*slug",
			"GET /datasets/:dataset_id/navigation", "GET /datasets/:dataset_id/navigation/:name/children",
			"GET /datasets/:dataset_id/documents/:document_id/structure/graph", "DELETE /datasets/:dataset_id/documents/:document_id/structure/graph",
			"HEAD /datasets/:dataset_id/skills", "GET /datasets/:dataset_id/skills", "DELETE /datasets/:dataset_id/skills", "GET /datasets/:dataset_id/skills/*skill_kwd", "DELETE /datasets/:dataset_id/skills/*skill_kwd",
		} {
			method, suffix, _ := strings.Cut(path, " ")
			if !all[method+" /api/v1"+suffix] {
				t.Fatal("missing route", path)
			}
			real := strings.NewReplacer(":dataset_id", kb, ":group_id", "group", ":page_type", "concept", "*slug", "A/B", ":name", "group", ":document_id", "doc", "*skill_kwd", "A/B").Replace(suffix)
			if code, _ := call(t, "", method, "/api/v1"+real, nil); code != http.StatusUnauthorized {
				t.Fatal("unprotected route", path, code)
			}
		}
		for _, path := range []string{"/artifacts", "/artifacts/structure", "/navigation", "/navigation/:name"} {
			if all["DELETE /api/v1/datasets/:dataset_id"+path] {
				t.Fatal("retired mutation", path)
			}
			status, raw := call(t, owner, "DELETE", base+strings.ReplaceAll(path, ":name", "item"), nil)
			if strings.Count(path, "/") == 2 {
				if status != 404 {
					t.Fatal("unexpected retired request", path, status)
				}
			} else {
				var invalid struct{ Code common.ErrorCode }
				if status != 200 || json.Unmarshal(raw, &invalid) != nil || invalid.Code != common.CodeArgumentError {
					t.Fatal("dataset index wildcard accepted", path, status)
				}
			}
		}
		for _, path := range []string{"/api/v1/compilation-templates/builtins", "/api/v1/compilation-templates/wiki-presets", "/api/v1/compilation-template-groups", base + "/artifacts", base + "/artifacts/topics", base + "/artifacts/graph", base + "/artifacts/alteration", base + "/artifacts/structure?kind=graph"} {
			status, raw := call(t, owner, "GET", path, nil)
			success(t, status, raw, nil)
		}
		if status, raw := call(t, owner, "HEAD", base+"/artifacts", nil); status != 404 || len(raw) != 0 {
			t.Fatal("unexpected empty probe", status)
		}
		if status, _ := call(t, foreign, "GET", base+"/artifacts", nil); status != 404 {
			t.Fatal("foreign article", status)
		}
		if status, _ := call(t, owner, "GET", base+"/artifacts/graph?topN=2", nil); status != 400 {
			t.Fatal("retired graph query", status)
		}
	})

	t.Run("model_inventory_and_numeric_defaults", func(t *testing.T) {
		status, raw := call(t, "", http.MethodGet, "/api/v1/models", nil)
		if status != http.StatusUnauthorized {
			t.Fatal("model inventory bypassed real JWT authentication")
		}
		status, raw = call(t, owner, http.MethodGet, "/api/v1/models", nil)
		var inventory []struct {
			ID   int64  `json:"id"`
			Name string `json:"model_name"`
		}
		success(t, status, raw, &inventory)
		if len(inventory) != 1 || inventory[0].ID != 1001 || inventory[0].Name != modelName {
			t.Fatal("GET /models did not return the scoped numeric binding inventory")
		}
		status, raw = call(t, owner, http.MethodPatch, "/api/v1/models/default", map[string]any{"model_id": 1001, "model_type": "chat"})
		success(t, status, raw, nil)
		var selected int64
		if err := env.Read.QueryRow("SELECT tenant_llm_id FROM t_ai_tenants WHERE id=$1", owner).Scan(&selected); err != nil || selected != 1001 {
			t.Fatal("numeric default was not independently committed")
		}
		status, raw = call(t, owner, http.MethodGet, "/api/v1/models/default", nil)
		var defaults struct {
			Models []service.ModelItem `json:"models"`
		}
		success(t, status, raw, &defaults)
		found := false
		for _, item := range defaults.Models {
			if item.ModelType == "llm" && item.ModelID != nil && *item.ModelID == "1001" && item.ModelName != nil && *item.ModelName == modelName && item.Enable {
				found = true
			}
		}
		if !found {
			t.Fatal("GET /models/default lost the committed numeric binding")
		}
		before := after22SharedSQLFingerprint(t, env.Read)
		for _, actor := range []string{owner, foreign} {
			id := 1002
			if actor == foreign {
				id = 1001
			}
			status, raw = call(t, actor, http.MethodPatch, "/api/v1/models/default", map[string]any{"model_id": id, "model_type": "chat"})
			var result struct {
				Code common.ErrorCode `json:"code"`
			}
			if json.Unmarshal(raw, &result) != nil || result.Code == common.CodeSuccess || status != http.StatusOK || after22SharedSQLFingerprint(t, env.Read) != before {
				t.Fatal("cross-tenant numeric selection succeeded or changed SQL")
			}
		}
		status, _ = call(t, owner, http.MethodPatch, "/api/v1/models", map[string]any{"model_id": 1001, "model_type": "chat"})
		if status != http.StatusNotFound || after22SharedSQLFingerprint(t, env.Read) != before {
			t.Fatal("retired PATCH /models remains writable")
		}
	})

	t.Run("provider_connection_uses_real_openai_driver", func(t *testing.T) {
		before, callsBefore := after22SharedSQLFingerprint(t, env.Read), providerCalls.Load()
		status, raw := call(t, owner, http.MethodPost, "/api/v1/providers/OpenAI/connection", service.CheckConnectionRequest{APIKey: &credential, BaseURL: baseURL})
		success(t, status, raw, nil)
		if providerCalls.Load() != callsBefore+1 || after22SharedSQLFingerprint(t, env.Read) != before {
			t.Fatal("provider connection did not probe the actual driver without SQL writes")
		}
		wrong := "after22-rejected-key"
		status, raw = call(t, owner, http.MethodPost, "/api/v1/providers/OpenAI/connection", service.CheckConnectionRequest{APIKey: &wrong, BaseURL: baseURL})
		var result struct {
			Code common.ErrorCode `json:"code"`
		}
		if status != http.StatusOK || json.Unmarshal(raw, &result) != nil || result.Code == common.CodeSuccess || providerCalls.Load() != callsBefore+2 || after22SharedSQLFingerprint(t, env.Read) != before {
			t.Fatal("rejected provider credential became a success or changed SQL")
		}
		status, _ = call(t, owner, http.MethodGet, "/api/v1/providers/OpenAI/connection", nil)
		if status != http.StatusNotFound || providerCalls.Load() != callsBefore+2 || after22SharedSQLFingerprint(t, env.Read) != before {
			t.Fatal("retired GET provider connection still probes or writes")
		}
	})

	t.Run("file_commits_jwt_sql_objects_and_foreign_denial", func(t *testing.T) {
		path := "/api/v1/workspaces/" + folderID
		firstText, secondText, name := "router historical bytes ✓", "router replacement bytes ✓", "owned.txt"
		status, raw := call(t, owner, http.MethodPost, path+"/commits", entity.CreateFileCommit{Message: "owned first snapshot", Files: []entity.FileChange{{FileID: fileID, Operation: "add", FileName: &name, Content: &firstText}}})
		var first entity.FileCommit
		success(t, status, raw, &first)
		if first.ID == "" || first.FolderID != folderID || first.AuthorID != owner || first.Sequence != 1 {
			t.Fatal("actual FileCommit route returned an invalid first snapshot")
		}
		readSnapshot := func(id, want string) entity.SnapshotEntry {
			t.Helper()
			var tenant, folder, author, tree string
			if err := env.Read.QueryRow("SELECT tenant_id,folder_id,author_id,tree_state::text FROM t_ai_file_commits WHERE id=$1", id).Scan(&tenant, &folder, &author, &tree); err != nil || tenant != owner || folder != folderID || author != owner {
				t.Fatal("independent snapshot SQL identity readback failed")
			}
			var state entity.SnapshotState
			if json.Unmarshal([]byte(tree), &state) != nil {
				t.Fatal("invalid independently persisted snapshot tree")
			}
			entry, exists := state[fileID]
			if !exists || entry.Hash != fmt.Sprintf("%x", sha256.Sum256([]byte(want))) || entry.Size != int64(len(want)) || !strings.HasPrefix(entry.Location, ".file-commits/"+owner+"/"+folderID+"/") {
				t.Fatal("immutable snapshot identity or hash changed")
			}
			env.ReadObject(t, entry.Bucket, entry.Location, []byte(want))
			return entry
		}
		initial := readSnapshot(first.ID, firstText)
		status, raw = call(t, owner, http.MethodPost, path+"/commits", map[string]any{"message": "owned second snapshot", "parent_id": first.ID, "files": []entity.FileChange{{FileID: fileID, Operation: "modify", Content: &secondText}}})
		var second entity.FileCommit
		success(t, status, raw, &second)
		if second.Sequence != 2 || second.ParentID == nil || *second.ParentID != first.ID {
			t.Fatal("Router FileCommit did not extend the SQL history chain")
		}
		latest := readSnapshot(second.ID, secondText)
		var parent, working string
		if err := env.Read.QueryRow("SELECT parent_id,location FROM t_ai_files WHERE id=$1 AND tenant_id=$2", fileID, owner).Scan(&parent, &working); err != nil || !strings.HasPrefix(working, ".file-working/") || working == latest.Location || initial.Location == latest.Location {
			t.Fatal("live file aliases historical bytes or lost its own working key")
		}
		env.ReadObject(t, parent, working, []byte(secondText))
		var operation, itemLocation string
		if err := env.Read.QueryRow("SELECT operation,new_location FROM t_ai_file_commit_items WHERE commit_id=$1 AND file_id=$2", second.ID, fileID).Scan(&operation, &itemLocation); err != nil || operation != "modify" || itemLocation != latest.Location {
			t.Fatal("snapshot item SQL did not reference the immutable content")
		}
		status, raw = call(t, owner, http.MethodGet, path+"/commits/"+first.ID+"/files/"+fileID+"/content", nil)
		var content struct {
			Content string `json:"content"`
		}
		success(t, status, raw, &content)
		if content.Content != firstText {
			t.Fatal("historical HTTP content changed after a live modification")
		}
		status, raw = call(t, owner, http.MethodGet, path+"/commits", nil)
		var history struct {
			Total int64               `json:"total"`
			Items []entity.FileCommit `json:"commits"`
		}
		success(t, status, raw, &history)
		if history.Total != 2 || len(history.Items) != 2 || history.Items[0].ID != second.ID || history.Items[1].ID != first.ID {
			t.Fatal("workspace history is not backed by the committed SQL chain")
		}
		before, keys := after22SharedSQLFingerprint(t, env.Read), env.ObjectKeys(t)
		status, _ = call(t, foreign, http.MethodPost, path+"/commits", entity.CreateFileCommit{Message: "must not write", Files: []entity.FileChange{}})
		if status != http.StatusNotFound {
			t.Fatal("foreign JWT created a workspace snapshot")
		}
		for _, suffix := range []string{"/commits", "/commits/" + first.ID + "/files/" + fileID + "/content"} {
			status, _ = call(t, foreign, http.MethodGet, path+suffix, nil)
			if status != http.StatusNotFound {
				t.Fatal("foreign JWT read another tenant's snapshot")
			}
		}
		status, _ = call(t, foreign, http.MethodGet, "/api/v1/workspace-files/"+fileID+"/versions", nil)
		if status != http.StatusNotFound || after22SharedSQLFingerprint(t, env.Read) != before || !reflect.DeepEqual(env.ObjectKeys(t), keys) {
			t.Fatal("foreign snapshot denial leaked versions or changed SQL/objects")
		}
		env.Journal.Event("shared-router-readback", map[string]any{"JWT": "actual middleware", "first_commit": first.ID, "second_commit": second.ID, "history_content_preserved": true, "foreign_SQL_unchanged": true, "foreign_objects_unchanged": true})
	})

	t.Run("compilation_history_retains_snapshots_and_scope", func(t *testing.T) {
		kb, page, first, second := after22SharedID(), after22SharedID(), after22SharedID(), after22SharedID()
		create(&entity.Knowledgebase{ID: kb, Name: "Wiki without folder", TenantID: owner, CreatedBy: owner, Permission: "me", Status: &active})
		slug := "concept/mars & earth"
		create(&entity.CompilationVersion{ID: first, TenantID: owner, KbID: kb, FileID: page, Message: "Initial", CreateTime: 1001, Snapshot: entity.JSONMap{"slug": slug, "page_type_kwd": "concept", "comments": "", "diff": nil, "content_after": "Mars"}})
		create(&entity.CompilationVersion{ID: second, TenantID: owner, KbID: kb, FileID: page, AuthorID: owner, Message: "Update", CreateTime: 1002, Snapshot: entity.JSONMap{"slug": slug, "page_type_kwd": "concept", "comments": "Link Earth", "diff": "-Mars", "content_after": "New [[concept/earth]]"}})
		// A stale record carrying the other tenant's ID must not win even
		// though both the file and dataset IDs are identical.
		create(&entity.CompilationVersion{ID: after22SharedID(), TenantID: foreign, KbID: kb, FileID: page, Message: "foreign", CreateTime: 1003, Snapshot: entity.JSONMap{"slug": slug, "content_after": "not visible"}})
		var saved string
		if err := env.Read.QueryRow("SELECT snapshot->>'content_after' FROM t_ai_compilation_versions WHERE id=$1 AND tenant_id=$2", second, owner).Scan(&saved); err != nil || saved != "New [[concept/earth]]" {
			t.Fatal(saved, err)
		}
		path := "/api/v1/datasets/" + kb + "/commits"
		get := func(path string, dest any) {
			t.Helper()
			status, raw := call(t, owner, http.MethodGet, path, nil)
			success(t, status, raw, dest)
		}
		type receipt struct {
			Total   int              `json:"total"`
			Commits []map[string]any `json:"commits"`
		}
		var history receipt
		get(path+"?page_size=1&slug="+url.QueryEscape(slug), &history)
		if history.Total != 2 || len(history.Commits) != 1 {
			t.Fatal(history)
		}
		summary := history.Commits[0]
		if summary["id"] != second || summary["title"] != "Update" || summary["comments"] != "Link Earth" || summary["slug"] != slug || summary["page_type_kwd"] != "concept" {
			t.Fatal(summary)
		}
		for _, field := range []string{"diff", "content_after", "tenant_id"} {
			if _, ok := summary[field]; ok {
				t.Fatal("history exposed", field)
			}
		}
		var detail map[string]any
		get(path+"/"+second, &detail)
		if detail["diff"] != "-Mars" || detail["content_after"] != saved || detail["user_id"] != owner {
			t.Fatal(detail)
		}
		var prior map[string]any
		get(path+"/"+first, &prior)
		if prior["user_id"] != nil || prior["content_after"] != "Mars" || prior["diff"] != nil {
			t.Fatal(prior)
		}
		var absent receipt
		get(path+"?slug=missing", &absent)
		if absent.Total != 0 || absent.Commits == nil || len(absent.Commits) != 0 {
			t.Fatal(absent)
		}
		var versions []map[string]any
		versionsPath := "/api/v1/workspace-files/" + page + "/versions"
		get(versionsPath, &versions)
		digest := sha256.Sum256([]byte(saved))
		if len(versions) != 2 || versions[0]["commit_id"] != second || versions[0]["hash"] != hex.EncodeToString(digest[:]) || versions[1]["commit_id"] != first {
			t.Fatal(versions)
		}
		for _, target := range []string{path + "?slug=missing", path + "/" + second, versionsPath} {
			status, raw := call(t, foreign, http.MethodGet, target, nil)
			if status != http.StatusNotFound || bytes.Contains(raw, []byte("Mars")) {
				t.Fatal("foreign wiki access", status)
			}
		}
		status, _ := call(t, owner, http.MethodGet, path+"?page=bad&desc=false", nil)
		if status != http.StatusUnprocessableEntity {
			t.Fatal("invalid page was ignored")
		}
	})

	t.Run("agent_helpers_jwt_echo_sql_and_redis", func(t *testing.T) {
		// The production constructor reads this engine's published client. Do not
		// replace or close another test's live client; preceding owners must Close.
		if redisengine.Get() != nil {
			t.Fatal("previous Redis engine owner must close its client before this case")
		}
		if err := redisengine.InitWithConfig(t.Context(), env.Config.Redis); err != nil {
			t.Fatal("initialize actual Redis engine for public Agent execution")
		}
		client := redisengine.Get().GetClient()
		options := *env.Redis.Options()
		reader := rawredis.NewClient(&options)
		// Subtest cleanup runs before scratch.New's parent cleanup. LIFO keeps
		// both clients alive for exact-key deletion and independent absence reads.
		t.Cleanup(func() {
			if err := redisengine.Close(); err != nil {
				t.Error("close owned Agent Redis engine")
			}
			if err := reader.Close(); err != nil {
				t.Error("close independent Agent Redis reader")
			}
		})
		hook := &after22SharedRunJournal{journal: env.Journal, reader: reader, keys: map[string]bool{}}
		// The alias exists only while a turn is live. Test the foreign JWT
		// immediately before finalization, not after the alias has expired.
		var denied atomic.Bool
		hook.beforeFinalize = func(ctx context.Context, key, alias string) error {
			before, err := reader.MGet(ctx, key, alias, key+":cancel").Result()
			if err != nil {
				return err
			}
			raw, ok := before[0].(string)
			var record struct {
				SessionID string `json:"session_id"`
			}
			if !ok || json.Unmarshal([]byte(raw), &record) != nil || record.SessionID == "" || before[1] != strings.TrimPrefix(key, "agent:execution:") || before[2] != nil {
				return fmt.Errorf("missing live session binding")
			}
			req, err := http.NewRequestWithContext(ctx, http.MethodPost, api.URL+"/api/v1/tasks/"+url.PathEscape(record.SessionID)+"/cancel", nil)
			if err != nil {
				return err
			}
			req.Header.Set("Authorization", "Bearer "+tokens[foreign])
			resp, err := api.Client().Do(req)
			if err != nil {
				return err
			}
			defer resp.Body.Close()
			var denial struct {
				Code *common.ErrorCode `json:"code"`
			}
			if resp.StatusCode != http.StatusOK || json.NewDecoder(resp.Body).Decode(&denial) != nil || denial.Code == nil || *denial.Code != common.CodeAuthenticationError {
				return fmt.Errorf("foreign JWT crossed active Agent cancellation boundary")
			}
			after, err := reader.MGet(ctx, key, alias, key+":cancel").Result()
			if err != nil || !reflect.DeepEqual(before, after) {
				return fmt.Errorf("foreign request changed active session")
			}
			denied.Store(true)
			return nil
		}
		client.AddHook(hook)
		t.Cleanup(func() {
			keys := hook.reservedKeys()
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			var remaining int64
			var cleanupErr, readErr error
			if len(keys) > 0 {
				cleanupErr = client.Del(ctx, keys...).Err()
				remaining, readErr = reader.Exists(ctx, keys...).Result()
			}
			env.Journal.Event("shared-agent-redis-cleanup-readback", map[string]any{"keys": keys, "remaining": remaining, "confirmed": cleanupErr == nil && readErr == nil && remaining == 0})
			if cleanupErr != nil || readErr != nil || remaining != 0 {
				t.Error("independent exact Agent Redis key cleanup failed")
			}
		})

		dsl := json.RawMessage(`{"components":{"begin":{"obj":{"component_name":"Begin","params":{}},"downstream":["message"],"upstream":[]},"message":{"obj":{"component_name":"Message","params":{"text":"Echo {{sys.query}}"}},"downstream":[],"upstream":["begin"]}}}`)
		title, updatedTitle := "owned Router Echo", "owned Router Echo saved"
		beforeCreate := after22SharedSQLFingerprint(t, env.Read)
		status, _ := call(t, "", http.MethodPost, "/api/v1/agents", service.SaveAgentRequest{Title: &title, DSL: dsl})
		if status != http.StatusUnauthorized || after22SharedSQLFingerprint(t, env.Read) != beforeCreate || len(hook.reservedKeys()) != 0 {
			t.Fatal("Agent creation bypassed actual JWT authentication")
		}
		status, raw := call(t, owner, http.MethodPost, "/api/v1/agents", service.SaveAgentRequest{Title: &title, DSL: dsl})
		var created struct {
			ID string `json:"id"`
		}
		success(t, status, raw, &created)
		if !after22SharedValidRunID(created.ID) {
			t.Fatal("public Agent create returned an invalid identity")
		}
		path := "/api/v1/agents/" + created.ID
		var savedTitle, savedOwner, savedDSL string
		if err := env.Read.QueryRow("SELECT title,user_id,dsl::text FROM t_ai_user_canvases WHERE id=$1", created.ID).Scan(&savedTitle, &savedOwner, &savedDSL); err != nil || savedTitle != title || savedOwner != owner {
			t.Fatal("public Agent create did not independently persist its owner/title")
		}
		var savedGraph map[string]any
		if json.Unmarshal([]byte(savedDSL), &savedGraph) != nil || savedGraph["components"] == nil {
			t.Fatal("public Agent create did not preserve executable DSL in SQL")
		}
		status, raw = call(t, owner, http.MethodPut, path, service.SaveAgentRequest{Title: &updatedTitle})
		success(t, status, raw, nil)
		if err := env.Read.QueryRow("SELECT title FROM t_ai_user_canvases WHERE id=$1 AND user_id=$2", created.ID, owner).Scan(&savedTitle); err != nil || savedTitle != updatedTitle {
			t.Fatal("public Agent update was not independently committed")
		}
		status, raw = call(t, owner, http.MethodGet, path, nil)
		var fetched struct {
			ID    string `json:"id"`
			Title string `json:"title"`
		}
		success(t, status, raw, &fetched)
		if fetched.ID != created.ID || fetched.Title != updatedTitle {
			t.Fatal("actual GET Agent route did not return the saved SQL row")
		}
		status, raw = call(t, owner, http.MethodPost, path+"/publish", nil)
		var published struct {
			ID string `json:"id"`
		}
		success(t, status, raw, &published)
		var publishedCanvas string
		var released bool
		if published.ID == "" {
			t.Fatal("public Agent publish omitted its persisted version")
		}
		if err := env.Read.QueryRow("SELECT user_canvas_id,release FROM t_ai_user_canvas_version WHERE id=$1", published.ID).Scan(&publishedCanvas, &released); err != nil || publishedCanvas != created.ID || !released {
			t.Fatal("public Agent publish did not independently persist its version")
		}

		// Give the saved draft distinguishable output and create a version on
		// another canvas readable by the same owner.
		draft := json.RawMessage(bytes.Replace(dsl, []byte("Echo"), []byte("Draft"), 1))
		status, raw = call(t, owner, http.MethodPut, path, service.SaveAgentRequest{DSL: draft})
		success(t, status, raw, nil)
		if err := env.Read.QueryRow("SELECT dsl::text FROM t_ai_user_canvases WHERE id=$1", created.ID).Scan(&savedDSL); err != nil || !strings.Contains(savedDSL, "Draft {{sys.query}}") {
			t.Fatal("draft update did not independently persist different content")
		}
		status, raw = call(t, owner, http.MethodPost, "/api/v1/agents", service.SaveAgentRequest{Title: &title, DSL: draft})
		var otherCanvas struct{ ID string }
		success(t, status, raw, &otherCanvas)
		if otherCanvas.ID == "" || otherCanvas.ID == created.ID {
			t.Fatal("second canvas has no distinct identity")
		}
		status, raw = call(t, owner, http.MethodPost, "/api/v1/agents/"+otherCanvas.ID+"/publish", nil)
		var otherVersion struct{ ID string }
		success(t, status, raw, &otherVersion)
		if err := env.Read.QueryRow("SELECT user_canvas_id FROM t_ai_user_canvas_version WHERE id=$1", otherVersion.ID).Scan(&publishedCanvas); err != nil || publishedCanvas != otherCanvas.ID {
			t.Fatal("second canvas version did not independently persist")
		}
		runPath := func(version string) string {
			return path + "/run?" + url.Values{"version": {version}, "user_input": {"shared router"}}.Encode()
		}

		beforeRun, modelCalls := after22SharedSQLFingerprint(t, env.Read), providerCalls.Load()
		status, _ = call(t, "", http.MethodPost, runPath(published.ID), nil)
		if status != http.StatusUnauthorized {
			t.Fatal("new-run aliases bypassed JWT authentication")
		}
		for _, unavailableVersion := range []string{"wrong", otherVersion.ID} {
			status, raw = call(t, owner, http.MethodPost, runPath(unavailableVersion), nil)
			var denial struct {
				Code common.ErrorCode `json:"code"`
			}
			if status != http.StatusOK || json.Unmarshal(raw, &denial) != nil || denial.Code != common.CodeNotFound {
				t.Fatalf("unavailable version returned %d %s", status, raw)
			}
		}
		if len(hook.reservedKeys()) != 0 || after22SharedSQLFingerprint(t, env.Read) != beforeRun || providerCalls.Load() != modelCalls {
			t.Fatal("denied version request changed SQL/Redis or called a provider")
		}
		status, raw = call(t, owner, http.MethodPost, runPath(published.ID), nil)
		if status != http.StatusOK {
			t.Fatal("public Agent Echo run failed before SSE")
		}
		runID, sessionID := "", ""
		started, messages, finished := 0, 0, 0
		for _, line := range strings.Split(string(raw), "\n") {
			if !strings.HasPrefix(line, "data: ") {
				continue
			}
			var event service.AgentRunEvent
			if json.Unmarshal([]byte(strings.TrimPrefix(line, "data: ")), &event) != nil || !after22SharedValidRunID(event.RunID) {
				t.Fatal("public Agent SSE has an invalid run envelope")
			}
			if event.TaskID == "" || event.TaskID != event.SessionID || sessionID != "" && sessionID != event.SessionID {
				t.Fatal("inconsistent task identity")
			}
			sessionID = event.SessionID
			if runID == "" {
				runID = event.RunID
			} else if event.RunID != runID {
				t.Fatal("public Agent SSE changed run identity")
			}
			switch event.Event {
			case "workflow_started":
				started++
			case "message":
				messages++
				if event.Data["content"] != "Echo shared router" {
					t.Fatal("actual saved Echo canvas produced the wrong output")
				}
			case "workflow_finished":
				finished++
			case "error", "cancelled", "waiting_for_user":
				t.Fatalf("public Agent Echo returned unexpected terminal event %s", event.Event)
			}
		}
		if !denied.Load() {
			t.Fatal("live cancellation authorization not exercised")
		}
		digest := sha256.Sum256([]byte(sessionID))
		keys := append(after22SharedRunKeys(runID), "agent-runtime-session:v1:"+hex.EncodeToString(digest[:]))
		if runID == "" || started != 1 || messages != 1 || finished != 1 || !reflect.DeepEqual(hook.reservedKeys(), after22SharedSorted(keys)) {
			t.Fatal("public Agent Echo lacks a complete run or pre-write run and session reservation")
		}
		persisted, err := reader.Get(t.Context(), keys[0]).Bytes()
		var record struct {
			Status   string `json:"status"`
			ActorID  string `json:"actor_id"`
			CanvasID string `json:"canvas_id"`
			TenantID string `json:"tenant_id"`
		}
		if err != nil || json.Unmarshal(persisted, &record) != nil || record.Status != "succeeded" || record.ActorID != owner || record.CanvasID != created.ID || record.TenantID != owner {
			t.Fatal("independent Redis readback did not confirm the public Echo terminal state")
		}
		if n, err := reader.Exists(t.Context(), keys[1:]...).Result(); err != nil || n != 0 {
			t.Fatal("successful public Agent run retained cancel/lease/checkpoint resources")
		}
		if after22SharedSQLFingerprint(t, env.Read) != beforeRun || providerCalls.Load() != modelCalls {
			t.Fatal("Echo run changed saved SQL state or unexpectedly called a provider")
		}

		redisBefore, err := reader.MGet(t.Context(), keys...).Result()
		if err != nil {
			t.Fatal("independent pre-denial Redis readback")
		}
		for _, attempt := range []struct {
			method, suffix string
			payload        any
		}{
			{http.MethodGet, "", nil},
			{http.MethodPut, "", service.SaveAgentRequest{Title: &title}},
			{http.MethodDelete, "", nil},
			{http.MethodPost, "/publish", nil},
			{http.MethodDelete, "/versions/" + published.ID, nil},
			{http.MethodPost, "/run", service.AgentRunRequest{Query: "must not run"}},
			{http.MethodPost, strings.TrimPrefix(runPath(published.ID), path), nil},
		} {
			status, raw = call(t, foreign, attempt.method, path+attempt.suffix, attempt.payload)
			var denial struct {
				Code *common.ErrorCode `json:"code"`
			}
			if status != http.StatusOK || json.Unmarshal(raw, &denial) != nil || denial.Code == nil || *denial.Code == common.CodeSuccess || bytes.Contains(raw, []byte("data: ")) {
				t.Fatalf("foreign JWT crossed Agent authorization at %s %s", attempt.method, attempt.suffix)
			}
		}
		redisAfter, err := reader.MGet(t.Context(), keys...).Result()
		if err != nil || !reflect.DeepEqual(redisBefore, redisAfter) || !reflect.DeepEqual(hook.reservedKeys(), after22SharedSorted(keys)) || after22SharedSQLFingerprint(t, env.Read) != beforeRun || providerCalls.Load() != modelCalls {
			t.Fatal("foreign Agent denial changed SQL/Redis or called a provider")
		}
		status, raw = call(t, owner, http.MethodPost, "/api/v1/tasks/"+url.PathEscape(sessionID)+"/cancel", nil)
		success(t, status, raw, nil)
		afterCancel, err := reader.Get(t.Context(), keys[0]).Bytes()
		if err != nil || !bytes.Equal(persisted, afterCancel) {
			t.Fatal("cancel of terminal public run rewrote its succeeded state")
		}
		status, raw = call(t, owner, http.MethodDelete, path+"/versions/"+published.ID, nil)
		success(t, status, raw, nil)
		var remaining int
		if err := env.Read.QueryRow("SELECT count(*) FROM t_ai_user_canvas_version WHERE id=$1", published.ID).Scan(&remaining); err != nil || remaining != 0 {
			t.Fatal("public Agent version deletion was not independently committed")
		}
		status, raw = call(t, owner, http.MethodDelete, path, nil)
		success(t, status, raw, nil)
		if err := env.Read.QueryRow("SELECT count(*) FROM t_ai_user_canvases WHERE id=$1", created.ID).Scan(&remaining); err != nil || remaining != 0 {
			t.Fatal("public Agent deletion was not independently committed")
		}
		env.Journal.Event("shared-agent-public-echo-readback", map[string]any{"canvas_id": created.ID, "version_id": published.ID, "run_id": runID, "keys": keys, "actual_JWT": true, "actual_Router_Setup": true, "actual_Redis_terminal": "succeeded", "foreign_SQL_Redis_unchanged": true, "model_called": false, "query_aliases": true, "draft_output_distinct": true, "missing_and_cross_canvas_versions": "not_found"})
	})
	t.Run("owned_registered_model_mask_repair", func(t *testing.T) {
		initialCalls := providerCalls.Load()
		provider, instance, otherProvider, otherInstance := after22SharedID(), after22SharedID(), after22SharedID(), after22SharedID()
		for _, rec := range []struct{ tenant, p, i string }{{owner, provider, instance}, {foreign, otherProvider, otherInstance}} {
			create(&entity.TenantModelProvider{ID: rec.p, TenantID: rec.tenant, ProviderName: "OpenAI"})
			create(&entity.TenantModelInstance{ID: rec.i, ProviderID: rec.p, InstanceName: "media", APIKey: credential, Extra: fmt.Sprintf(`{"base_url":%q}`, baseURL)})
		}
		add := func(p, i, name string, mask int) string {
			id := after22SharedID()
			create(&entity.TenantModel{ID: id, ProviderID: p, InstanceID: i, ModelName: name, ModelType: mask})
			return id
		}
		asr, tts := add(provider, instance, "whisper-1", 0), add(provider, instance, "tts-1", 0)
		vision, explicit := add(provider, instance, "gpt-5.5", 0), add(provider, instance, "gpt-6.1-sol", 2)
		unknown, other := add(provider, instance, "missing-declaration", 0), add(otherProvider, otherInstance, "whisper-1", 0)
		duplicate := add(provider, instance, "gpt-6.1-terra", 0)
		add(provider, instance, "gpt-6.1-terra", 2)
		mask := func(id string, want int) {
			t.Helper()
			var got int
			if err := env.Read.QueryRow("SELECT model_type FROM tenant_model WHERE id=$1", id).Scan(&got); err != nil || got != want {
				t.Fatal("capability readback", got, want, err)
			}
		}
		const inventory = "/api/v1/models?page=1&page_size=32"
		const defaults = "/api/v1/models/default"
		const perInstance = "/api/v1/providers/OpenAI/instances/media/models?page=1&page_size=32"
		type page struct {
			Total int
			Items []struct {
				ID    string
				Types []string `json:"model_types"`
			}
		}
		code := func(data []byte) common.ErrorCode {
			var result struct{ Code common.ErrorCode }
			if json.Unmarshal(data, &result) != nil {
				t.Fatal("invalid response")
			}
			return result.Code
		}
		// An unauthorized request and an ordinary shared reader cannot migrate
		// another tenant, and an invalid selector rolls back its own repair.
		_, raw := call(t, foreign, http.MethodGet, inventory+"&owner_tenant_id="+owner, nil)
		if code(raw) == common.CodeSuccess {
			t.Fatal("foreign inventory was readable")
		}
		create(&entity.UserTenant{ID: after22SharedID(), UserID: foreign, TenantID: owner, Role: "normal", InvitedBy: owner, Status: &active})
		if _, err := env.Read.Exec("UPDATE t_ai_tenants SET status='0' WHERE id=$1", owner); err != nil {
			t.Fatal(err)
		}
		_, raw = call(t, owner, http.MethodGet, perInstance, nil)
		if code(raw) == common.CodeSuccess {
			t.Fatal("inactive tenant could list instance models")
		}
		mask(asr, 0)
		if _, err := env.Read.Exec("UPDATE t_ai_tenants SET status='1' WHERE id=$1", owner); err != nil {
			t.Fatal(err)
		}
		status, raw := call(t, foreign, http.MethodGet, inventory+"&model_type=asr&owner_tenant_id="+owner, nil)
		var shared page
		success(t, status, raw, &shared)
		if shared.Total != 0 {
			t.Fatal("shared reader repaired a model")
		}
		_, raw = call(t, owner, http.MethodPatch, defaults, map[string]any{"model_id": tts, "model_type": "asr"})
		if code(raw) == common.CodeSuccess {
			t.Fatal("selected TTS as speech recognition")
		}
		mask(tts, 0)
		mask(asr, 0)
		if _, err := env.Read.Exec("ALTER TABLE tenant_model ADD CONSTRAINT reject_owned_migration CHECK (model_type<>4) NOT VALID"); err != nil {
			t.Fatal(err)
		}
		for _, path := range []string{inventory, perInstance, defaults} {
			status, raw = call(t, owner, http.MethodGet, path, nil)
			if status != http.StatusInternalServerError || code(raw) != common.CodeServerError || bytes.Contains(raw, []byte("reject_owned_migration")) || bytes.Contains(raw, []byte("SQLSTATE")) {
				t.Fatalf("unexpected migration failure response for %s: %d %s", path, status, raw)
			}
			mask(tts, 0)
			mask(asr, 0)
			mask(vision, 0)
		}
		status, raw = call(t, owner, http.MethodPatch, defaults, map[string]any{"model_id": asr, "model_type": "asr"})
		if status != http.StatusInternalServerError || code(raw) != common.CodeServerError || bytes.Contains(raw, []byte("reject_owned_migration")) {
			t.Fatal("default model repair failure was masked")
		}
		_, raw = call(t, owner, http.MethodGet, strings.Replace(perInstance, "/media/", "/absent/", 1), nil)
		if code(raw) != common.CodeNotFound {
			t.Fatal("missing instance must not report a write failure")
		}
		if _, err := env.Read.Exec("ALTER TABLE tenant_model DROP CONSTRAINT reject_owned_migration"); err != nil {
			t.Fatal(err)
		}
		status, raw = call(t, owner, http.MethodPatch, defaults, map[string]any{"model_id": tts, "model_type": "tts"})
		success(t, status, raw, nil)
		mask(tts, 32)
		mask(asr, 0)
		for _, test := range []struct{ kind, id, label string }{
			{"asr", asr, "asr"}, {"speech2text", asr, "asr"}, {"vision", vision, "vision"}, {"image2text", vision, "vision"}, {"tts", tts, "tts"},
		} {
			status, raw = call(t, owner, http.MethodGet, inventory+"&model_type="+test.kind, nil)
			var rows page
			success(t, status, raw, &rows)
			if rows.Total != 1 || len(rows.Items) != 1 || rows.Items[0].ID != test.id || !slices.Contains(rows.Items[0].Types, test.label) {
				t.Fatalf("%s projection = %v", test.kind, rows)
			}
			status, raw = call(t, owner, http.MethodPatch, defaults, map[string]any{"model_id": test.id, "model_type": test.kind})
			success(t, status, raw, nil)
		}
		status, raw = call(t, owner, http.MethodGet, defaults, nil)
		var saved struct{ Models []service.ModelItem }
		success(t, status, raw, &saved)
		selected := map[string]string{}
		for _, item := range saved.Models {
			if item.ModelID != nil && item.Enable {
				selected[item.ModelType] = string(*item.ModelID)
			}
		}
		if selected["tts"] != tts || selected["asr"] != asr || selected["vision"] != vision || selected["ocr"] != "" {
			t.Fatal("selection with no OCR default was lost", selected)
		}
		status, raw = call(t, owner, http.MethodPatch, defaults, map[string]any{"model_id": "", "model_type": "tts"})
		success(t, status, raw, nil)
		var cleared bool
		if err := env.Read.QueryRow("SELECT tts_id IS NULL AND tenant_tts_id IS NULL AND tenant_asr_id=$2 AND tenant_img2txt_id=$3 FROM t_ai_tenants WHERE id=$1", owner, asr, vision).Scan(&cleared); err != nil || !cleared {
			t.Fatal("incorrect SQL after clearing TTS", err)
		}
		mask(tts, 32)
		mask(asr, 4)
		mask(vision, 9)
		mask(explicit, 2)
		mask(unknown, 0)
		mask(other, 0)
		mask(duplicate, 0)
		if providerCalls.Load() != initialCalls {
			t.Fatal("inventory repair contacted the provider")
		}
		env.Journal.Event("model-mask-repair-readback", map[string]any{"owner": owner, "zero_ids": []string{unknown, other}, "explicit": explicit, "asr": asr, "vision": vision, "tts": tts, "rollback": true, "shared_read_only": true, "default_cleared": true})
	})
	t.Run("numeric_capability_aliases_keep_stored_labels", func(t *testing.T) {
		for i, test := range []struct {
			stored, selector string
			typ              entity.ModelType
		}{
			{"speech2text", "asr", entity.ModelTypeSpeech2Text},
			{"vision", "image2text", entity.ModelTypeImage2Text},
			{"asr", "speech2text", entity.ModelTypeSpeech2Text},
			{"image2text", "vision", entity.ModelTypeImage2Text},
		} {
			id := int64(5000 + i)
			name := fmt.Sprintf("legacy-%d", id)
			factory := fmt.Sprintf("vendor-%d", id)
			create(&entity.TenantLLM{ID: id, TenantID: owner, LLMFactory: factory, LLMName: &name, ModelType: &test.stored, Status: active})
			bindings := &dao.TenantLLMDAO{}
			if row, err := bindings.GetByTenantNameAndType(t.Context(), dao.DB, owner, name, test.typ); err != nil || row.ID != id {
				t.Fatal("missing numeric binding by name", test, err)
			}
			if row, err := bindings.GetByTenantAndFactory(t.Context(), dao.DB, owner, test.typ, factory); err != nil || row.ID != id {
				t.Fatal("missing numeric binding by provider", test, err)
			}
			if row, err := bindings.GetByTenantAndType(t.Context(), dao.DB, owner, test.typ); err != nil || row.ModelType == nil || entity.ModelTypeFromString(*row.ModelType) != test.typ {
				t.Fatal("missing typed binding", test, err)
			}
			status, raw := call(t, owner, http.MethodPatch, "/api/v1/models/default", map[string]any{"model_id": id, "model_type": test.selector})
			success(t, status, raw, nil)
			var stored string
			if err := env.Read.QueryRow("SELECT mdl_type FROM t_ai_tenant_llms WHERE tenant_id=$1 AND id=$2", owner, id).Scan(&stored); err != nil || stored != test.stored {
				t.Fatal("changed historical numeric capability", test, err)
			}
		}
	})
}

func after22SharedID() string { return strings.ReplaceAll(uuid.NewString(), "-", "") }

// Read only known tables inside scratch.New's exclusively owned database.
// Fingerprints retain evidence of updates without logging stored credentials.
func after22SharedSQLFingerprint(t testing.TB, reader *sql.DB) [32]byte {
	t.Helper()
	var state strings.Builder
	for _, table := range []string{"t_ai_users", "t_ai_tenants", "t_ai_user_tenants", "t_ai_tenant_llms", "tenant_model_provider", "tenant_model_instance", "tenant_model", "t_ai_files", "t_ai_file_commits", "t_ai_file_commit_items", "t_ai_knowledgebases", "t_ai_documents", "t_ai_compilation_versions", "t_ai_user_canvases", "t_ai_user_canvas_version"} {
		var rows string
		query := "SELECT COALESCE(jsonb_agg(to_jsonb(r) ORDER BY to_jsonb(r)::text)::text,'[]') FROM " + table + " r"
		if err := reader.QueryRowContext(t.Context(), query).Scan(&rows); err != nil {
			t.Fatalf("independent SQL fingerprint failed for %s", table)
		}
		state.WriteString(table)
		state.WriteByte('\n')
		state.WriteString(rows)
		state.WriteByte('\n')
	}
	return sha256.Sum256([]byte(state.String()))
}

func after22SharedValidRunID(id string) bool {
	if len(id) != 32 || strings.ToLower(id) != id {
		return false
	}
	_, err := hex.DecodeString(id)
	return err == nil
}

func after22SharedRunKeys(id string) []string {
	return []string{"agent:execution:" + id, "agent:execution:" + id + ":cancel", "agent:execution:" + id + ":lock", "agent:cp:" + id}
}

func after22SharedSorted(values []string) []string {
	result := append([]string(nil), values...)
	sort.Strings(result)
	return result
}

// Reserve the four run keys and session alias before their first write.
// The finalization hook lets a foreign HTTP client try to cancel a live turn.
type after22SharedRunJournal struct {
	beforeFinalize func(context.Context, string, string) error
	mu             sync.Mutex
	journal        *testsupport.CaseJournal
	reader         *rawredis.Client
	keys           map[string]bool
}

func (h *after22SharedRunJournal) DialHook(next rawredis.DialHook) rawredis.DialHook {
	return next
}

func (h *after22SharedRunJournal) ProcessHook(next rawredis.ProcessHook) rawredis.ProcessHook {
	return func(ctx context.Context, command rawredis.Cmder) error {
		if err := h.reserve(ctx, command); err != nil {
			return err
		}
		return next(ctx, command)
	}
}

func (h *after22SharedRunJournal) ProcessPipelineHook(next rawredis.ProcessPipelineHook) rawredis.ProcessPipelineHook {
	return func(ctx context.Context, commands []rawredis.Cmder) error {
		for _, command := range commands {
			if err := h.reserve(ctx, command); err != nil {
				return err
			}
		}
		return next(ctx, commands)
	}
}

func (h *after22SharedRunJournal) reserve(ctx context.Context, command rawredis.Cmder) error {
	args := command.Args()
	if command.Name() == "eval" && len(args) >= 8 && h.beforeFinalize != nil {
		if script, ok := args[1].(string); ok && strings.HasPrefix(script, "-- multirag.agent.finalize") {
			return h.beforeFinalize(ctx, fmt.Sprint(args[3]), fmt.Sprint(args[7]))
		}
	}
	if len(args) < 3 || (strings.ToLower(command.Name()) != "set" && strings.ToLower(command.Name()) != "setnx") {
		return nil
	}
	key, ok := args[1].(string)
	if ok && strings.HasPrefix(key, "agent-runtime-session:v1:") {
		h.mu.Lock()
		defer h.mu.Unlock()
		if h.keys[key] {
			return nil
		}
		h.journal.Event("reserve-shared-agent-session", map[string]any{"key": key})
		if n, err := h.reader.Exists(ctx, key).Result(); err != nil || n != 0 {
			return fmt.Errorf("session key already exists")
		}
		h.keys[key] = true
		return nil
	}
	if !ok || (!strings.HasPrefix(key, "agent:execution:") && !strings.HasPrefix(key, "agent:cp:")) {
		return nil
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.keys[key] {
		return nil
	}
	claimedKey, claims := after22SharedLockClaim(command)
	if !claims || claimedKey != key || !strings.HasPrefix(key, "agent:execution:") || !strings.HasSuffix(key, ":lock") {
		return fmt.Errorf("public Agent attempted an unreserved Redis write")
	}
	id := strings.TrimSuffix(strings.TrimPrefix(key, "agent:execution:"), ":lock")
	if !after22SharedValidRunID(id) {
		return fmt.Errorf("public Agent attempted an invalid run identity")
	}
	keys := after22SharedRunKeys(id)
	h.journal.Event("reserve-shared-agent-run-before-redis-write", map[string]any{"run_id": id, "keys": keys})
	count, err := h.reader.Exists(ctx, keys...).Result()
	if err != nil || count != 0 {
		// Existing keys are never adopted or cleaned. The command has not reached
		// next, so a collision cannot become a write to an unknown resource.
		return fmt.Errorf("public Agent exact Redis key absence precondition failed")
	}
	for _, reserved := range keys {
		h.keys[reserved] = true
	}
	return nil
}

func (h *after22SharedRunJournal) reservedKeys() []string {
	h.mu.Lock()
	defer h.mu.Unlock()
	keys := make([]string, 0, len(h.keys))
	for key := range h.keys {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	return keys
}

// Parse options, never the value or an expiry operand, when finding NX. Real
// go-redis SetNX with a TTL is encoded as SET rather than the SETNX command.
func after22SharedLockClaim(command rawredis.Cmder) (string, bool) {
	args := command.Args()
	if len(args) < 3 {
		return "", false
	}
	key, ok := args[1].(string)
	if !ok {
		return "", false
	}
	switch strings.ToLower(command.Name()) {
	case "setnx":
		return key, len(args) == 3
	case "set":
		nx := false
		for i := 3; i < len(args); i++ {
			var option string
			switch value := args[i].(type) {
			case string:
				option = value
			case []byte:
				option = string(value)
			default:
				return "", false
			}
			switch strings.ToUpper(option) {
			case "NX":
				if nx {
					return "", false
				}
				nx = true
			case "EX", "PX", "EXAT", "PXAT":
				if i+1 >= len(args) {
					return "", false
				}
				i++
			case "KEEPTTL", "GET":
			default:
				return "", false
			}
		}
		return key, nx
	default:
		return "", false
	}
}
