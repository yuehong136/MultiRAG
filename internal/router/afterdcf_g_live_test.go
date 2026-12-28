package router

import (
	docsvc "multirag/internal/service/document"
	filesvc "multirag/internal/service/file"

	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"image/png"
	"io"
	"net/http"
	"net/http/cookiejar"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/gin-gonic/gin"
	"multirag/internal/cli"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine/elasticsearch"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/server"
	"multirag/internal/server/local"
	"multirag/internal/service"
	"multirag/internal/storage"
	"multirag/internal/testsupport"
	"multirag/internal/testsupport/scratch"
	"multirag/internal/utility"
)

func TestAfterDCFRouterScratch(t *testing.T) {
	f := scratch.New(t)
	previous := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = previous })
	if err := f.DB.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.APIToken{}, &entity.Memory{}, &entity.File{}, &entity.Knowledgebase{}, &entity.Document{}, &entity.File2Document{}, &entity.Task{}, &entity.UserCanvas{}, &entity.TenantLLM{}); err != nil {
		t.Fatal(err)
	}
	p := f.Prefix
	owner, member, foreign := p+"owner", p+"member", p+"foreign"
	active := "1"
	credentialsByActor := map[string]string{}
	previousSecret := server.GetSecretKey()
	keyPath := filepath.Join(os.Getenv("TMPDIR"), p+"-signing.yaml")
	f.Journal.Event("reserve-signing-config", map[string]any{"path": keyPath})
	keyFile, err := os.OpenFile(keyPath, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		t.Fatal("create owned signing config")
	}
	if _, err = keyFile.WriteString("multirag:\n  secret_key: " + p + "controlled-signing-secret\n"); err != nil {
		keyFile.Close()
		t.Fatal("write signing config")
	}
	if err = keyFile.Sync(); err != nil {
		keyFile.Close()
		t.Fatal(err)
	}
	keyFile.Close()
	t.Cleanup(func() {
		if err := os.Remove(keyPath); err != nil {
			t.Error(err)
		}
		_, err := os.Stat(keyPath)
		f.Journal.Event("cleanup-signing-config", map[string]any{"path": keyPath, "absent": os.IsNotExist(err)})
		if !os.IsNotExist(err) {
			t.Error("signing config survived cleanup")
		}
	})
	if err = server.FromConfigFile(keyPath); err != nil {
		t.Fatal("read owned signing config")
	}
	if err = server.InitVariables(nil); err != nil {
		t.Fatal("initialize signing config")
	}
	t.Cleanup(func() { server.SetSecretKey(previousSecret) })
	previousAdmin := local.GetAdminStatus()
	local.SetAdminStatus(0, "owned Go API acceptance")
	t.Cleanup(func() { local.SetAdminStatus(previousAdmin.Status, previousAdmin.Reason) })
	for _, id := range []string{owner, member, foreign} {
		token := p + "session"
		if err := f.DB.Create(&entity.User{ID: id, Email: id + "@example.test", Nickname: id, AccessToken: &token, Status: &active, AccountKind: "local"}).Error; err != nil {
			t.Fatal(err)
		}
		credential, err := utility.SignUserJWT(id, server.GetSecretKey())
		if err != nil {
			t.Fatal("sign controlled JWT")
		}
		credentialsByActor[id] = credential
	}
	for _, id := range []string{owner, foreign} {
		if err := f.DB.Create(&entity.Tenant{ID: id, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
		if err := f.DB.Create(&entity.UserTenant{ID: id, UserID: id, TenantID: id, Role: "owner", Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := f.DB.Create(&entity.UserTenant{ID: member, UserID: member, TenantID: owner, Role: "normal", Status: &active}).Error; err != nil {
		t.Fatal(err)
	}
	apiToken := "multirag-" + p
	f.Journal.Event("reserve-api-credential", map[string]any{"tenant": owner, "kind": "API-token"})
	if err := f.DB.Create(&entity.APIToken{TenantID: owner, Token: apiToken}).Error; err != nil {
		t.Fatal(err)
	}
	credentialsByActor["api"] = apiToken
	if f.Config.Elasticsearch.Hosts == "" {
		t.Fatal("real loopback Elasticsearch config required")
	}
	esURL, err := url.Parse(f.Config.Elasticsearch.Hosts)
	if err != nil || (esURL.Hostname() != "127.0.0.1" && esURL.Hostname() != "localhost") {
		t.Fatal("loopback ES endpoint required")
	}
	transport := http.DefaultTransport.(*http.Transport).Clone()
	t.Cleanup(transport.CloseIdleConnections)
	client := &http.Client{Transport: transport, Timeout: 10 * time.Second}
	doES := func(ctx context.Context, method, path string, body any) (int, []byte) {
		t.Helper()
		var data []byte
		if body != nil {
			data, err = json.Marshal(body)
			if err != nil {
				t.Fatal(err)
			}
		}
		req, err := http.NewRequestWithContext(ctx, method, strings.TrimSuffix(f.Config.Elasticsearch.Hosts, "/")+path, bytes.NewReader(data))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Content-Type", "application/json")
		if f.Config.Elasticsearch.Username != "" {
			req.SetBasicAuth(f.Config.Elasticsearch.Username, f.Config.Elasticsearch.Password)
		}
		res, err := client.Do(req)
		if err != nil {
			t.Fatal("real ES request failed")
		}
		defer res.Body.Close()
		raw, err := io.ReadAll(res.Body)
		if err != nil {
			t.Fatal("ES readback failed")
		}
		return res.StatusCode, raw
	}
	index := "memory_" + owner
	f.Journal.Event("reserve-memory-index", map[string]any{"endpoint": esURL.Scheme + "://" + esURL.Host, "index": index, "schema": "memory_id keyword/message_id long/forget_at keyword; no kb_id or source id"})
	if status, _ := doES(t.Context(), "HEAD", "/"+index, nil); status != 404 {
		t.Fatal("scratch ES index precondition", status)
	}
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		status, _ := doES(ctx, "DELETE", "/"+index, nil)
		if status != 200 && status != 404 {
			t.Error("delete scratch ES index")
		}
		status, _ = doES(ctx, "HEAD", "/"+index, nil)
		f.Journal.Event("cleanup-memory-index", map[string]any{"endpoint": esURL.Scheme + "://" + esURL.Host, "index": index, "absent": status == 404})
		if status != 404 {
			t.Error("independent ES cleanup readback")
		}
	})
	properties := map[string]any{
		"message_id":             map[string]any{"type": "long"},
		"source_id":              map[string]any{"type": "long"},
		"status_int":             map[string]any{"type": "integer"},
		"content_ltks":           map[string]any{"type": "text"},
		"tokenized_content_ltks": map[string]any{"type": "text"},
		"q_4_vec":                map[string]any{"type": "dense_vector", "dims": 4, "index": true, "similarity": "cosine"},
	}
	for _, key := range []string{"memory_id", "forget_at", "valid_at", "message_type_kwd", "agent_id", "session_id", "user_id"} {
		properties[key] = map[string]any{"type": "keyword"}
	}
	mapping := map[string]any{"mappings": map[string]any{"dynamic": "strict", "properties": properties}}
	if status, _ := doES(t.Context(), "PUT", "/"+index, mapping); status != 200 {
		t.Fatal("create exact message schema", status)
	}
	memoryID, neighbor := p+"memory", p+"neighbor"
	for _, id := range []string{memoryID, neighbor} {
		if err := f.DB.Create(&entity.Memory{ID: id, TenantID: owner, Name: id, EmbdID: "", LLMID: "", Permissions: "team"}).Error; err != nil {
			t.Fatal(err)
		}
		if status, _ := doES(t.Context(), "PUT", "/"+index+"/_doc/"+id+"_0?refresh=true", map[string]any{"memory_id": id, "message_id": 0, "source_id": 0, "valid_at": "2026-01-01 00:00:00", "agent_id": p + "agent", "session_id": "session", "user_id": "author", "message_type_kwd": "raw", "status_int": 1, "content_ltks": "fixture body", "tokenized_content_ltks": "lighthouse", "q_4_vec": []float64{1, 0, 0, 0}}); status != 200 && status != 201 {
			t.Fatal("seed exact memory message", status)
		}
	}
	engine, err := elasticsearch.NewEngine(&f.Config.Elasticsearch)
	if err != nil {
		t.Fatal("create actual ES message adapter")
	}
	t.Cleanup(func() { engine.Close() })
	previousStore := storage.GetStorageFactory().GetStorage()
	storage.GetStorageFactory().SetStorage(f.Store)
	t.Cleanup(func() { storage.GetStorageFactory().SetStorage(previousStore) })
	id := strings.Repeat("a", 32)
	raw, _ := json.Marshal(service.AgentUploadDescriptor{ID: id, CreatedBy: owner, Name: "active.html", Size: 3, Extension: "html", MIMEType: "text/html", CreatedAt: 1})
	for key, data := range map[string][]byte{id: []byte("abc"), id + ".upload.json": raw} {
		if err := f.Store.Put(owner+"-downloads", key, data); err != nil {
			t.Fatal(err)
		}
	}
	smtp := testsupport.NewSMTP(t)
	smtpHost, smtpPort := smtp.HostPort()
	users := service.NewUserService()
	users.SetPasswordRecoveryService(service.NewPasswordRecoveryService(f.DB, f.Redis, common.SMTPConfig{MailServer: smtpHost, MailPort: smtpPort, MailFromAddress: "no-reply@example.test", TimeoutSeconds: 2}))
	gin.SetMode(gin.TestMode)
	app := gin.New()
	r := NewRouter(handler.NewAuthHandler(), handler.NewUserHandler(users), nil, handler.NewDocumentHandler(docsvc.NewDocumentService()), nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, nil, handler.NewFileHandler(filesvc.NewFileService(), users), handler.NewMemoryHandler(service.NewMemoryService(engine)), nil, nil, nil, nil, nil)
	r.Setup(app)
	httpServer := testsupport.NewHTTP(t, app)
	config := server.GetConfig()
	priorOrigins := config.Authentication.PasswordRecoveryOrigins
	config.Authentication.PasswordRecoveryOrigins = []string{"http://localhost:5173"}
	t.Cleanup(func() { config.Authentication.PasswordRecoveryOrigins = priorOrigins })
	preflight, _ := http.NewRequest("OPTIONS", httpServer.URL+"/api/v1/auth/password/reset", nil)
	preflight.Header.Set("Origin", "http://localhost:5173")
	preflight.Header.Set("Sec-Fetch-Site", "same-site")
	preflight.Header.Set("Access-Control-Request-Method", "POST")
	preflight.Header.Set("Access-Control-Request-Headers", "content-type")
	preflightResponse, err := client.Do(preflight)
	if err != nil {
		t.Fatal("exact configured recovery preflight")
	}
	preflightResponse.Body.Close()
	if preflightResponse.StatusCode != 204 || preflightResponse.Header.Get("Access-Control-Allow-Origin") != "http://localhost:5173" || preflightResponse.Header.Get("Access-Control-Allow-Credentials") != "true" {
		t.Fatal("exact credentialed recovery CORS")
	}
	preflight.Header.Set("Sec-Fetch-Site", "cross-site")
	preflightResponse, err = client.Do(preflight)
	if err != nil {
		t.Fatal(err)
	}
	preflightResponse.Body.Close()
	if preflightResponse.StatusCode != 403 {
		t.Fatal("cross-site recovery allowed")
	}
	jarA, _ := cookiejar.New(nil)
	jarB, _ := cookiejar.New(nil)
	clientA := &http.Client{Transport: transport, Timeout: 10 * time.Second, Jar: jarA}
	clientB := &http.Client{Transport: transport, Timeout: 10 * time.Second, Jar: jarB}
	requestAs := func(httpClient *http.Client, method, path, actor string, body any, origin string) (int, http.Header, []byte) {
		t.Helper()
		var data []byte
		if body != nil {
			data, err = json.Marshal(body)
			if err != nil {
				t.Fatal(err)
			}
		}
		req, err := http.NewRequest(method, httpServer.URL+path, bytes.NewReader(data))
		if err != nil {
			t.Fatal(err)
		}
		if actor != "" {
			req.Header.Set("Authorization", "Bearer "+credentialsByActor[actor])
		}
		if body != nil {
			req.Header.Set("Content-Type", "application/json")
		}
		if origin != "" {
			req.Header.Set("Origin", origin)
		}
		res, err := httpClient.Do(req)
		if err != nil {
			t.Fatal("actual router HTTP request failed")
		}
		defer res.Body.Close()
		raw, err := io.ReadAll(res.Body)
		if err != nil {
			t.Fatal(err)
		}
		return res.StatusCode, res.Header, raw
	}
	request := func(method, path, actor string, body any) (int, http.Header, []byte) {
		return requestAs(clientA, method, path, actor, body, "")
	}
	jsonRequest := func(method, path, actor string, body any, want common.ErrorCode, wantData any) http.Header {
		t.Helper()
		status, headers, raw := request(method, path, actor, body)
		var result struct {
			Code common.ErrorCode `json:"code"`
			Data any              `json:"data"`
		}
		if json.Unmarshal(raw, &result) != nil || status != 200 || result.Code != want {
			t.Fatalf("business route %s returned status=%d code=%d want=%d", path, status, result.Code, want)
		}
		if wantData != nil && result.Data != wantData {
			t.Fatal("unexpected route data")
		}
		if strings.HasPrefix(path, "/api/v1/auth/password/") && headers.Get("Authorization") != "" {
			t.Fatal("recovery route issued a login")
		}
		return headers
	}
	for _, actor := range []string{owner, "api"} {
		status, headers, body := request("GET", "/api/v1/agents/download?id="+id, actor, nil)
		if status != 200 || string(body) != "abc" || headers.Get("Content-Type") != "application/octet-stream" || headers.Get("Cache-Control") != "no-store" || headers.Get("X-Content-Type-Options") != "nosniff" {
			t.Fatal("binary download contract")
		}
	}
	objectKeys := f.ObjectKeys(t)
	status, headers, body := request("GET", "/api/v1/agents/download?id="+id, foreign, nil)
	if status != 404 || len(body) != 0 || headers.Get("Cache-Control") != "no-store" || fmt.Sprint(objectKeys) != fmt.Sprint(f.ObjectKeys(t)) {
		t.Fatal("foreign download side effect")
	}
	status, headers, _ = request("GET", "/api/v1/agents/download?id="+id, "", nil)
	if status != 401 || headers.Get("Cache-Control") != "no-store" {
		t.Fatal("download auth denial cache contract")
	}
	t.Run("memory queries and status", func(t *testing.T) {
		title, digest := "Fixture agent", "0"
		if err := f.DB.Create(&entity.UserCanvas{ID: p + "agent", UserID: owner, Title: &title}).Error; err != nil {
			t.Fatal(err)
		}
		if err := f.DB.Create(&entity.Task{ID: p + "task", DocID: memoryID, Digest: &digest}).Error; err != nil {
			t.Fatal(err)
		}
		const highID int64 = 9007199254740993
		if status, _ := doES(t.Context(), "PUT", "/"+index+"/_doc/"+memoryID+"_9007199254740993?refresh=true", map[string]any{"memory_id": memoryID, "message_id": highID, "source_id": 0, "valid_at": "2026-01-02 00:00:00", "message_type_kwd": "semantic", "agent_id": p + "agent", "session_id": "extracted", "status_int": 1, "content_ltks": "extract"}); status != 201 {
			t.Fatal("seed extract", status)
		}
		uri := "/api/v1/messages/" + memoryID + ":0"
		recent := "/api/v1/messages?memory_id=" + memoryID
		search := "/api/v1/messages/search?memory_id=" + memoryID + "&user_id=author&session_id=session"
		list := "/api/v1/memories/" + memoryID + "?page_size=1&agent_id=" + p + "agent&keywords=essi"
		read := func(path, actor string) any {
			t.Helper()
			status, _, body := request("GET", path, actor, nil)
			var result struct {
				Code common.ErrorCode `json:"code"`
				Data any              `json:"data"`
			}
			if status != 200 || json.Unmarshal(body, &result) != nil || result.Code != common.CodeSuccess || result.Data == nil {
				t.Fatal("message read", path, status, result.Code)
			}
			if bytes.Contains(body, []byte("q_4_vec")) || bytes.Contains(body, []byte("content_embed")) || bytes.Contains(body, []byte("status_int")) {
				t.Fatal("physical fields exposed")
			}
			return result.Data
		}
		for _, path := range []string{recent, search, list, uri + "/content"} {
			if status, _, _ := request("GET", path, "", nil); status != 401 {
				t.Errorf("anonymous message access %s: %d", path, status)
			}
		}
		if status, _, _ := request("PUT", uri, "", map[string]any{"status": false}); status != 401 {
			t.Error("anonymous status update", status)
		}
		jsonRequest("GET", uri+"/content", foreign, nil, common.CodeNotFound, nil)
		jsonRequest("GET", list, foreign, nil, common.CodeNotFound, nil)
		jsonRequest("PUT", uri, foreign, map[string]any{"status": false}, common.CodeNotFound, nil)
		jsonRequest("PUT", uri+"x", member, map[string]any{"status": false}, common.CodeArgumentError, nil)
		jsonRequest("PUT", uri, member, map[string]any{"status": 0}, common.CodeArgumentError, nil)
		jsonRequest("PUT", uri, member, map[string]any{}, common.CodeArgumentError, nil)
		jsonRequest("GET", search+"&similarity_threshold=NaN", member, nil, common.CodeArgumentError, nil)
		jsonRequest("GET", recent+"&limit=0", member, nil, common.CodeArgumentError, nil)
		jsonRequest("GET", recent+"&limit=101", member, nil, common.CodeArgumentError, nil)
		jsonRequest("GET", uri+"1/content", member, nil, common.CodeNotFound, nil)
		jsonRequest("PUT", uri+"1", member, map[string]any{"status": true}, common.CodeNotFound, nil)
		if len(read(recent, foreign).([]any)) != 0 || len(read(search, foreign).([]any)) != 0 {
			t.Fatal("foreign read leaked")
		}
		rows := read(recent+"&memory_id="+neighbor+",missing&limit=2", member).([]any)
		if len(rows) != 2 || rows[0].(map[string]any)["message_id"] != "9007199254740993" {
			t.Fatal("merged recent or identifier precision", rows)
		}
		page := read(list, member).(map[string]any)["messages"].(map[string]any)
		raw := page["message_list"].([]any)[0].(map[string]any)
		if page["total_count"] != float64(1) || raw["agent_name"] != title || raw["task"].(map[string]any)["id"] != p+"task" || len(raw["extract"].([]any)) != 1 || raw["extract"].([]any)[0].(map[string]any)["message_id"] != "9007199254740993" {
			t.Fatal("message details", page)
		}
		hit := read(uri+"/content", "api").(map[string]any)
		if hit["content"] != "fixture body" || hit["status"] != true || hit["message_type"] != "raw" {
			t.Fatal("message content contract", hit)
		}
		if len(read(search, member).([]any)) != 1 || len(read(search+"&agent_id=nope", member).([]any)) != 0 {
			t.Fatal("message search filter")
		}
		var calls atomic.Int64
		tei := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			calls.Add(1)
			var body struct {
				Inputs []string `json:"inputs"`
			}
			if r.Method != "POST" || r.URL.Path != "/embed" || r.Header.Get("Authorization") != "" || json.NewDecoder(r.Body).Decode(&body) != nil || len(body.Inputs) != 1 || body.Inputs[0] != "lighthouse" {
				t.Error("model query was not tenant-bound")
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			fmt.Fprint(w, "[[1,0,0,0]]")
		}))
		name, kind := "memory-test-tei", "embedding"
		t.Setenv("COMPOSE_PROFILES", "tei-cpu")
		t.Setenv("TEI_MODEL", name)
		t.Setenv("TEI_BASE_URL", tei.URL)
		for _, tenant := range []string{foreign, owner} {
			model := &entity.TenantLLM{TenantID: tenant, LLMFactory: "Builtin", LLMName: &name, ModelType: &kind, Status: active}
			if err := f.DB.Create(model).Error; err != nil {
				t.Fatal(err)
			}
			if err := f.DB.Model(&entity.Memory{}).Where("id=?", memoryID).Update("tenant_embd_id", fmt.Sprint(model.ID)).Error; err != nil {
				t.Fatal(err)
			}
			if tenant == foreign {
				jsonRequest("GET", search+"&query=lighthouse", member, nil, common.CodeServerError, nil)
				if calls.Load() != 0 {
					t.Fatal("foreign binding reached model")
				}
			}
		}
		jsonRequest("GET", search+"&memory_id="+neighbor+"&query=lighthouse", member, nil, common.CodeArgumentError, nil)
		if len(read(recent+"&session_id=essi", owner).([]any)) != 0 {
			t.Fatal("partial session matched a recent query")
		}
		if len(read(search+"&query=lighthouse", member).([]any)) != 1 || calls.Load() != 1 {
			t.Fatal("model-backed search")
		}
		hybrid, err := engine.Search(t.Context(), &types.SearchRequest{IndexNames: []string{index}, Limit: 5, SelectFields: []string{"memory_id", "message_type", "status", "content"}, Filter: map[string]any{"memory_id": []string{memoryID}, "status": 1}, MatchExprs: []any{
			&types.MatchTextExpr{Fields: []string{"content"}, MatchingText: "lighthouse", TopN: 5},
			&types.MatchDenseExpr{VectorColumnName: "q_4_vec", EmbeddingData: []float64{1, 0, 0, 0}, EmbeddingDataType: "float", DistanceType: "cosine", TopN: 5},
			&types.FusionExpr{Method: "weighted_sum", TopN: 5, FusionParams: map[string]any{"weights": "0.7,0.3"}},
		}})
		if err != nil || len(hybrid.Chunks) != 1 || hybrid.Chunks[0]["content"] != "fixture body" || hybrid.Chunks[0]["status"] != true {
			t.Fatal("hybrid", err, hybrid)
		}
		for _, enabled := range []bool{false, true} {
			jsonRequest("PUT", uri, member, map[string]any{"status": enabled}, common.CodeSuccess, nil)
			_, bytes := doES(t.Context(), "GET", "/"+index+"/_doc/"+memoryID+"_0", nil)
			var stored struct {
				Source struct {
					Status  *int   `json:"status_int"`
					Content string `json:"content_ltks"`
				} `json:"_source"`
			}
			if json.Unmarshal(bytes, &stored) != nil || stored.Source.Status == nil || (*stored.Source.Status == 1) != enabled || stored.Source.Content != "fixture body" {
				t.Fatal("independent ES status readback")
			}
			if (len(read(search, owner).([]any)) == 1) != enabled || len(read(recent+"&session_id=session", owner).([]any)) != 1 {
				t.Fatal("search vs recent status defaults")
			}
		}
	})
	t.Run("managed memory is served exclusively by the revision gate", func(t *testing.T) {
		for _, statement := range []string{
			"CREATE TABLE t_ai_memory_managed_states(memory_id text PRIMARY KEY)",
			"CREATE TABLE t_ai_memory_source_states(memory_id text PRIMARY KEY)",
			"CREATE TABLE t_ai_memory_writer_admissions(memory_id text PRIMARY KEY,tenant_id text NOT NULL,publication_state text NOT NULL)",
		} {
			if err := f.DB.Exec(statement).Error; err != nil {
				t.Fatal(err)
			}
		}
		for _, table := range []string{"t_ai_memory_managed_states", "t_ai_memory_source_states", "t_ai_memory_writer_admissions"} {
			row := map[string]any{"memory_id": memoryID}
			if table == "t_ai_memory_writer_admissions" {
				row["tenant_id"] = owner
				row["publication_state"] = "pending"
			}
			if err := f.DB.Table(table).Create(row).Error; err != nil {
				t.Fatal(err)
			}
			jsonRequest("GET", "/api/v1/messages/"+memoryID+":0/content", member, nil, common.CodeNotFound, nil)
			jsonRequest("GET", "/api/v1/memories/"+memoryID, owner, nil, common.CodeNotFound, nil)
			jsonRequest("PUT", "/api/v1/messages/"+memoryID+":0", owner, map[string]any{"status": false}, common.CodeNotFound, nil)
			jsonRequest("DELETE", "/api/v1/messages/"+memoryID+":0", member, nil, common.CodeNotFound, false)
			status, _, body := request("GET", "/api/v1/messages?memory_id="+memoryID+","+neighbor, member, nil)
			var recent struct {
				Code common.ErrorCode `json:"code"`
				Data []map[string]any `json:"data"`
			}
			if status != 200 || json.Unmarshal(body, &recent) != nil || recent.Code != common.CodeSuccess || len(recent.Data) != 1 || recent.Data[0]["memory_id"] != neighbor {
				t.Fatal("managed or pending memory bypass", table)
			}
			if err := f.DB.Table(table).Where("memory_id=?", memoryID).Delete(map[string]any{}).Error; err != nil {
				t.Fatal(err)
			}
		}
		_, body := doES(t.Context(), "GET", "/"+index+"/_doc/"+memoryID+"_0", nil)
		var stored struct {
			Source map[string]any `json:"_source"`
		}
		if json.Unmarshal(body, &stored) != nil || stored.Source["forget_at"] != nil || stored.Source["status_int"] != float64(1) {
			t.Fatal("blocked memory write reached ES")
		}
	})
	jsonRequest("DELETE", "/api/v1/messages/"+memoryID+":0", owner, nil, common.CodeSuccess, true)
	for _, path := range []string{"/api/v1/messages?memory_id=" + memoryID + "&session_id=session", "/api/v1/messages/search?memory_id=" + memoryID + "&session_id=session"} {
		status, _, response := request("GET", path, member, nil)
		var result struct {
			Code common.ErrorCode `json:"code"`
			Data []any            `json:"data"`
		}
		if status != 200 || json.Unmarshal(response, &result) != nil || result.Code != common.CodeSuccess || result.Data == nil || len(result.Data) != 0 {
			t.Fatal("forgotten message exposed", path)
		}
	}
	_, firstRaw := doES(t.Context(), "GET", "/"+index+"/_doc/"+memoryID+"_0", nil)
	var first struct {
		Source struct {
			ForgetAt string `json:"forget_at"`
		} `json:"_source"`
	}
	if json.Unmarshal(firstRaw, &first) != nil || first.Source.ForgetAt == "" {
		t.Fatal("real ES forget did not persist")
	}
	jsonRequest("DELETE", "/api/v1/messages/"+memoryID+":0", member, nil, common.CodeSuccess, true)
	_, secondRaw := doES(t.Context(), "GET", "/"+index+"/_doc/"+memoryID+"_0", nil)
	var second struct {
		Source struct {
			ForgetAt string `json:"forget_at"`
		} `json:"_source"`
	}
	json.Unmarshal(secondRaw, &second)
	if second.Source.ForgetAt != first.Source.ForgetAt {
		t.Fatal("repeated forget changed timestamp")
	}
	jsonRequest("DELETE", "/api/v1/messages/"+neighbor+":0", foreign, nil, common.CodeNotFound, false)
	_, neighborRaw := doES(t.Context(), "GET", "/"+index+"/_doc/"+neighbor+"_0", nil)
	var otherDoc map[string]any
	json.Unmarshal(neighborRaw, &otherDoc)
	if _, exists := otherDoc["_source"].(map[string]any)["forget_at"]; exists {
		t.Fatal("foreign message write")
	}
	jsonRequest("DELETE", "/api/v1/messages/"+memoryID+":+1", owner, nil, common.CodeArgumentError, nil)
	// A real SQL/object consumer reads the document created through the router.
	root, file, kb := p+"root", p+"file", p+"kb"
	location := "source.txt"
	for _, row := range []any{&entity.File{ID: root, ParentID: root, TenantID: owner, CreatedBy: owner, Name: "/", Type: "folder"}, &entity.File{ID: file, ParentID: root, TenantID: owner, CreatedBy: owner, Name: location, Type: "doc", Location: &location, SourceType: "local", Size: 3}, &entity.Knowledgebase{ID: kb, TenantID: owner, CreatedBy: owner, Name: kb, EmbdID: "", ParserID: "naive", ParserConfig: entity.JSONMap{}, Permission: "team", Status: &active}} {
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := f.Store.Put(root, location, []byte("xyz")); err != nil {
		t.Fatal(err)
	}
	jsonRequest("POST", "/api/v1/files/link-to-datasets?mode=add", owner, map[string]any{"file_ids": []string{file}, "kb_ids": []string{kb}}, common.CodeSuccess, true)
	var docID string
	if err := f.Read.QueryRow("SELECT id FROM t_ai_documents WHERE kb_id=$1", kb).Scan(&docID); err != nil {
		t.Fatal("independent converted SQL readback")
	}
	status, _, body = request("GET", "/api/v1/datasets/"+kb+"/documents/"+docID, "api", nil)
	if status != 200 || string(body) != "xyz" {
		t.Fatal("actual converted-document HTTP consumer")
	}
	email := owner + "@example.test"
	status, headers, body = request("POST", "/api/v1/auth/password/forgot/captcha?email="+url.QueryEscape(email), "", nil)
	if status != 200 || headers.Get("Content-Type") != "image/png" {
		t.Fatal("raw captcha HTTP contract")
	}
	if _, err := png.Decode(bytes.NewReader(body)); err != nil {
		t.Fatal("captcha Blob is not an image")
	}
	captcha, err := f.Redis.Get(t.Context(), utility.CaptchaRedisKey(email)).Result()
	if err != nil {
		t.Fatal("email-key captcha state")
	}
	jsonRequest("POST", "/api/v1/auth/password/forgot/otp", "", map[string]any{"email": email, "captcha": captcha}, common.CodeSuccess, true)
	messages := smtp.Messages()
	if len(messages) != 1 {
		t.Fatal("controlled SMTP receipt missing")
	}
	match := regexp.MustCompile(`reset code is: ([A-Z]{4})`).FindStringSubmatch(messages[0])
	if len(match) != 2 {
		t.Fatal("controlled SMTP code missing")
	}
	verifyHeaders := jsonRequest("POST", "/api/v1/auth/password/forgot/otp/verify", "", map[string]any{"email": email, "otp": match[1]}, common.CodeSuccess, true)
	cookies := (&http.Response{Header: verifyHeaders}).Cookies()
	if len(cookies) != 1 || cookies[0].Name != "multirag_recovery" || len(cookies[0].Value) != 64 || !cookies[0].HttpOnly || cookies[0].SameSite != http.SameSiteStrictMode || cookies[0].MaxAge != 300 || cookies[0].Path != "/api/v1/auth/password" || cookies[0].Domain != "" || cookies[0].Secure {
		t.Fatal("bound loopback recovery cookie contract")
	}
	oldCookie := *cookies[0]
	boundProof, err := f.Redis.Get(t.Context(), utility.OTPVerifiedRedisKey(email)).Result()
	if err != nil || boundProof == oldCookie.Value || !strings.HasPrefix(boundProof, "session:") {
		t.Fatal("bound proof digest not persisted")
	}
	beforePassword := ""
	if err := f.Read.QueryRow("SELECT COALESCE(password,'') FROM t_ai_users WHERE id=$1", owner).Scan(&beforePassword); err != nil {
		t.Fatal(err)
	}
	resetBody := map[string]any{"email": email, "new_password": "new plain password", "confirm_new_password": "new plain password"}
	assertDenied := func(httpClient *http.Client, origin string, wantStatus int, want common.ErrorCode) {
		t.Helper()
		status, _, body := requestAs(httpClient, "POST", "/api/v1/auth/password/reset", "", resetBody, origin)
		var result struct {
			Code common.ErrorCode `json:"code"`
			Data bool             `json:"data"`
		}
		if status != wantStatus || json.Unmarshal(body, &result) != nil || result.Code != want || result.Data {
			t.Fatal("unauthorized recovery client accepted", status, result.Code)
		}
		var password string
		if err := f.Read.QueryRow("SELECT COALESCE(password,'') FROM t_ai_users WHERE id=$1", owner).Scan(&password); err != nil || password != beforePassword {
			t.Fatal("unauthorized recovery changed SQL password")
		}
		if proof, err := f.Redis.Get(t.Context(), utility.OTPVerifiedRedisKey(email)).Result(); err != nil || proof != boundProof {
			t.Fatal("unauthorized recovery consumed another client's proof")
		}
	}
	assertDenied(clientB, "", 200, common.CodeAuthenticationError)
	apiURL, _ := url.Parse(httpServer.URL)
	wrongCookie := oldCookie
	wrongCookie.Value = strings.Repeat("0", 64)
	jarB.SetCookies(apiURL, []*http.Cookie{&wrongCookie})
	assertDenied(clientB, "", 200, common.CodeAuthenticationError)
	assertDenied(clientA, "https://hostile.example.test", 403, common.CodeForbidden)
	// Expiry is enforced by Redis even while the browser still has its cookie.
	if err := f.Redis.PExpireAt(t.Context(), utility.OTPVerifiedRedisKey(email), time.Now().Add(-time.Second)).Err(); err != nil {
		t.Fatal(err)
	}
	jsonRequest("POST", "/api/v1/auth/password/reset", "", resetBody, common.CodeAuthenticationError, false)
	var afterExpired string
	if err := f.Read.QueryRow("SELECT COALESCE(password,'') FROM t_ai_users WHERE id=$1", owner).Scan(&afterExpired); err != nil || afterExpired != beforePassword {
		t.Fatal("expired HTTP recovery changed SQL")
	}
	if exists, err := f.Redis.Exists(t.Context(), utility.OTPVerifiedRedisKey(email)).Result(); err != nil || exists != 0 {
		t.Fatal("expired proof still available")
	}
	// A new actual captcha/SMTP/OTP verification rotates the browser token.
	status, _, _ = request("POST", "/api/v1/auth/password/forgot/captcha?email="+url.QueryEscape(email), "", nil)
	if status != 200 {
		t.Fatal("new recovery captcha")
	}
	captcha, err = f.Redis.Get(t.Context(), utility.CaptchaRedisKey(email)).Result()
	if err != nil {
		t.Fatal(err)
	}
	jsonRequest("POST", "/api/v1/auth/password/forgot/otp", "", map[string]any{"email": email, "captcha": captcha}, common.CodeSuccess, true)
	messages = smtp.Messages()
	if len(messages) != 2 {
		t.Fatal("rotated recovery SMTP receipt")
	}
	match = regexp.MustCompile(`reset code is: ([A-Z]{4})`).FindStringSubmatch(messages[1])
	if len(match) != 2 {
		t.Fatal("rotated recovery SMTP code")
	}
	verifyHeaders = jsonRequest("POST", "/api/v1/auth/password/forgot/otp/verify", "", map[string]any{"email": email, "otp": match[1]}, common.CodeSuccess, true)
	newCookies := (&http.Response{Header: verifyHeaders}).Cookies()
	if len(newCookies) != 1 || newCookies[0].Value == oldCookie.Value {
		t.Fatal("new OTP did not rotate client credential")
	}
	boundProof, err = f.Redis.Get(t.Context(), utility.OTPVerifiedRedisKey(email)).Result()
	if err != nil {
		t.Fatal(err)
	}
	jarB.SetCookies(apiURL, []*http.Cookie{&oldCookie})
	assertDenied(clientB, "", 200, common.CodeAuthenticationError)
	oldCookie = *newCookies[0]
	// A real SQL failure must leave this same browser credential retryable.
	if err := f.DB.Exec(`CREATE FUNCTION reject_g_http_reset() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'controlled password failure'; END $$; CREATE TRIGGER reject_g_http_reset BEFORE UPDATE OF password ON t_ai_users FOR EACH ROW EXECUTE FUNCTION reject_g_http_reset()`).Error; err != nil {
		t.Fatal(err)
	}
	jsonRequest("POST", "/api/v1/auth/password/reset", "", resetBody, common.CodeServerError, false)
	if proof, err := f.Redis.Get(t.Context(), utility.OTPVerifiedRedisKey(email)).Result(); err != nil || proof != boundProof {
		t.Fatal("HTTP SQL failure did not restore bound proof")
	}
	if err := f.DB.Exec("DROP TRIGGER reject_g_http_reset ON t_ai_users; DROP FUNCTION reject_g_http_reset()").Error; err != nil {
		t.Fatal(err)
	}
	resetHeaders := jsonRequest("POST", "/api/v1/auth/password/reset", "", resetBody, common.CodeSuccess, true)
	clearedCookies := (&http.Response{Header: resetHeaders}).Cookies()
	if len(clearedCookies) != 1 || clearedCookies[0].Name != "multirag_recovery" || clearedCookies[0].MaxAge >= 0 || !clearedCookies[0].HttpOnly {
		t.Fatal("recovery cookie not cleared")
	}
	jarB.SetCookies(apiURL, []*http.Cookie{&oldCookie})
	status, _, body = requestAs(clientB, "POST", "/api/v1/auth/password/reset", "", resetBody, "")
	var replay struct {
		Code common.ErrorCode `json:"code"`
		Data bool             `json:"data"`
	}
	if status != 200 || json.Unmarshal(body, &replay) != nil || replay.Code != common.CodeAuthenticationError || replay.Data {
		t.Fatal("consumed recovery credential replayed")
	}

	var password, session string
	if err := f.Read.QueryRow("SELECT password,access_token FROM t_ai_users WHERE id=$1", owner).Scan(&password, &session); err != nil || !common.VerifyPassword("new plain password", password) || !strings.HasPrefix(session, "INVALID_") {
		t.Fatal("reset must change the password and revoke the session")
	}
	// The earlier login ends with the reset; only a login with the new password works.
	status, _, _ = request("DELETE", "/api/v1/messages/"+memoryID+":0", owner, nil)
	if status != http.StatusUnauthorized {
		t.Fatal("credential issued before the reset still accepted", status)
	}
	t.Chdir(filepath.Join("..", "..")) // Login reads configs/private.pem.
	encrypted, err := cli.EncryptPassword("new plain password", []byte(cli.DefaultPublicKeyPEM))
	if err != nil {
		t.Fatal(err)
	}
	loginHeaders := jsonRequest("POST", "/api/v1/auth/login", "", map[string]any{"username": email, "password": encrypted}, common.CodeSuccess, nil)
	credentialsByActor[owner] = loginHeaders.Get("Authorization")
	if status, _ := doES(t.Context(), "DELETE", "/"+index, nil); status != 200 {
		t.Fatal("remove scratch message store")
	}
	jsonRequest("DELETE", "/api/v1/messages/"+memoryID+":0", owner, nil, common.CodeServerError, false)
}
