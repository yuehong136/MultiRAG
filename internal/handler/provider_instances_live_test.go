package handler_test

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/handler"
	"multirag/internal/server"
	"multirag/internal/service"
	"multirag/internal/testsupport"
)

// Opt-in uses a private PostgreSQL database, controlled identities and real HTTP listeners.
func TestProviderInstancesLiveHTTPAndSQL(t *testing.T) {
	configPath := os.Getenv("MULTIRAG_PROVIDER_INSTANCES_CONFIG")
	if configPath == "" {
		t.Skip("requires owned provider-instance scratch config")
	}
	t.Chdir(filepath.Join("..", ".."))
	if err := common.InitLogger("error", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	if err := server.Init(configPath); err != nil {
		t.Fatal("read owned config failed")
	}
	if !strings.HasPrefix(server.GetConfig().Database().Database, "multirag_provider_instances_") {
		t.Fatal("requires owned scratch DB")
	}
	if err := dao.InitDB(t.Context(), true); err != nil {
		t.Fatal("initialize owned DB failed")
	}
	pool, err := dao.DB.DB()
	if err != nil {
		t.Fatal(err)
	}
	defer pool.Close()
	dsn, err := dao.PostgresDSN(server.GetConfig().Database())
	if err != nil {
		t.Fatal(err)
	}
	readback, err := sql.Open("pgx", dsn)
	if err != nil {
		t.Fatal("open readback failed")
	}
	defer readback.Close()
	active := "1"
	for _, user := range []string{"owner", "other"} {
		if err := dao.DB.Create(&entity.Tenant{ID: user + "-tenant", Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
		if err := dao.DB.Create(&entity.UserTenant{ID: user, UserID: user, TenantID: user + "-tenant", Role: "owner", InvitedBy: user, Status: &active}).Error; err != nil {
			t.Fatal(err)
		}
	}
	var calls [2]atomic.Int32
	var received [2]atomic.Value
	fixtures := make([]*httptest.Server, 2)
	for i := range fixtures {
		fixtures[i] = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			calls[i].Add(1)
			if r.URL.Path == "/v1/models" {
				if r.Method != "GET" || r.ContentLength > 0 || r.Header.Get("Authorization") != fmt.Sprintf("Bearer fixture-key-%d", i) {
					t.Error("invalid discovery request")
				}
				fmt.Fprint(w, `{"data":[{"id":"Qwen/custom"}]}`)
				return
			}
			if r.URL.Path != "/v1/chat/completions" {
				t.Errorf("bad path %s", r.URL.Path)
				w.WriteHeader(404)
				return
			}
			if r.Header.Get("Authorization") != fmt.Sprintf("Bearer fixture-key-%d", i) {
				t.Error("credential cross-contamination")
			}
			var body map[string]interface{}
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				t.Error(err)
			}
			received[i].Store(body["messages"])
			if body["model"] != "Qwen/custom" {
				t.Errorf("model %v", body)
			}
			if body["chat_template_kwargs"].(map[string]interface{})["enable_thinking"] != false {
				t.Errorf("explicit false lost: %v", body)
			}
			if body["stream"] == true {
				fmt.Fprintf(w, "data: {\"choices\":[{\"delta\":{\"reasoning_content\":\"reason-%d\",\"content\":\"answer-%d\"}}]}\n\ndata: {\"choices\":[],\"usage\":{\"prompt_tokens\":%d,\"completion_tokens\":0}}\n\ndata: [DONE]\n\n", i, i, i)
			} else {
				fmt.Fprintf(w, `{"choices":[{"message":{"content":"answer-%d","reasoning_content":"reason-%d"}}],"usage":{"prompt_tokens":%d,"completion_tokens":3,"total_tokens":%d}}`, i, i, 7+i, 10+i)
			}
		}))
		defer fixtures[i].Close()
	}
	svc := service.NewModelProviderService()
	if code, err := svc.AddModelProvider(t.Context(), "vllm", "owner"); code != common.CodeSuccess || err != nil {
		t.Fatalf("add provider %d %v", code, err)
	}
	h := handler.NewProviderHandler(nil, svc)
	gin.SetMode(gin.ReleaseMode)
	var observed atomic.Pointer[common.ModelUsage]
	router := gin.New()
	router.Use(func(c *gin.Context) {
		user := c.GetHeader("X-Fixture-User")
		if user != "" {
			c.Set("user", &entity.User{ID: user})
			c.Set("user_id", user)
		}
		c.Next()
		if snapshot, ok := c.Get("model_usage"); ok {
			usage := snapshot.(common.ModelUsage)
			observed.Store(&usage)
		}
	})
	router.PATCH("/api/v1/models/default", handler.NewTenantHandler(service.NewTenantService(), nil).SetModels)
	router.POST("/api/v1/providers/:provider_name/models/discovery", h.DiscoverProviderModels)
	router.POST("/api/v1/providers/:provider_name/connection", h.CheckConnection)
	router.GET("/api/v1/providers/:provider_name/instances/:instance_name/connection", h.CheckInstanceConnection)
	router.POST("/api/v1/providers/:provider_name/instances", h.CreateProviderInstance)
	router.PUT("/api/v1/providers/:provider_name/instances/:instance_name", h.AlterProviderInstance)
	router.POST("/api/v1/providers/:provider_name/instances/:instance_name/models", h.AddModel)
	router.PATCH("/api/v1/providers/:provider_name/instances/:instance_name/models/*model_name", h.AlterModel)
	router.GET("/api/v1/providers/:provider_name/instances/:instance_name/models", h.ListInstanceModels)
	router.POST("/api/v1/chat/to_model", h.ChatToModel)
	router.DELETE("/api/v1/providers/:provider_name/instances/:instance_name/models", h.DropInstanceModels)
	router.DELETE("/api/v1/providers/:provider_name/instances", h.DropProviderInstance)
	api := httptest.NewServer(router)
	defer api.Close()
	request := func(method, path, user string, body map[string]interface{}) (int, map[string]interface{}) {
		t.Helper()
		raw, err := json.Marshal(body)
		if err != nil {
			t.Fatal(err)
		}
		req, err := http.NewRequest(method, api.URL+path, bytes.NewReader(raw))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("X-Fixture-User", user)
		response, err := api.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer response.Body.Close()
		var result map[string]interface{}
		if err := json.NewDecoder(response.Body).Decode(&result); err != nil {
			t.Fatal(err)
		}
		return response.StatusCode, result
	}
	for i := range fixtures {
		path := "/api/v1/providers/vllm/instances"
		instance := fmt.Sprintf("local-%d", i)
		status, result := request("POST", path, "owner", map[string]interface{}{"instance_name": instance, "api_key": fmt.Sprintf("fixture-key-%d", i), "base_url": fixtures[i].URL + "/v1", "region": "private"})
		if status != 200 || result["code"] != float64(0) {
			t.Fatalf("create instance %d %v", status, result)
		}
		_, duplicateInstance := request("POST", path, "owner", map[string]interface{}{"instance_name": instance, "api_key": fmt.Sprintf("different-key-%d", i), "base_url": fixtures[i].URL + "/v1"})
		if duplicateInstance["code"] != float64(common.CodeConflict) {
			t.Fatalf("ambiguous duplicate instance: %v", duplicateInstance)
		}
		path += "/" + instance + "/models"
		beforeCalls := calls[i].Load()
		_, result = request("POST", path, "owner", map[string]interface{}{"model_name": "Qwen/custom", "message": "legacy chat payload"})
		if result["code"] != float64(common.CodeBadRequest) || calls[i].Load() != beforeCalls {
			t.Fatalf("legacy chat payload reached provider or was accepted: %v", result)
		}
		var declarationCount int
		if err := readback.QueryRow(`SELECT count(*) FROM tenant_model m JOIN tenant_model_instance i ON i.id=m.instance_id WHERE m.model_name=$1 AND i.instance_name=$2`, "Qwen/custom", instance).Scan(&declarationCount); err != nil || declarationCount != 0 {
			t.Fatalf("legacy chat payload wrote a model declaration: count=%d, err=%v", declarationCount, err)
		}
		_, result = request("POST", path, "owner", map[string]interface{}{"model_name": "Qwen/custom", "model_type": "chat", "max_tokens": 131072, "thinking": true})
		if result["code"] != float64(0) {
			t.Fatalf("add model %v", result)
		}
		_, result = request("POST", path, "owner", map[string]interface{}{"model_name": "Qwen/custom", "model_type": "chat", "max_tokens": 131072})
		if result["code"] != float64(common.CodeConflict) {
			t.Fatalf("duplicate %v", result)
		}
		_, result = request("POST", path, "other", map[string]interface{}{"model_name": "foreign", "model_type": "chat", "max_tokens": 1024})
		if result["code"] == float64(0) {
			t.Fatal("cross-tenant model creation allowed")
		}
		_, result = request("POST", path, "owner", map[string]interface{}{"provider_name": "GiteeAI", "model_name": "mismatch", "model_type": "chat", "max_tokens": 1024})
		if result["code"] != float64(common.CodeBadRequest) {
			t.Fatalf("route mismatch %v", result)
		}
		_, result = request("GET", path, "owner", nil)
		rows := result["data"].([]interface{})
		if len(rows) != 1 {
			t.Fatalf("list %v", result)
		}
		row := rows[0].(map[string]interface{})
		if row["status"] != "active" || row["max_tokens"] != float64(131072) || row["thinking"] != true {
			t.Fatalf("model metadata %v", row)
		}
		modelID, _ := row["model_id"].(string)
		if !models.IsRegisteredModelID(modelID) {
			t.Fatal("registered ID missing from instance inventory")
		}
		names, err := svc.ListSupportedModels(t.Context(), "vllm", instance, "owner")
		if err != nil || len(names) != 1 || names[0]["name"] != "Qwen/custom" {
			t.Fatalf("discovery %v %v", names, err)
		}
		_, probe := request("GET", "/api/v1/providers/vllm/instances/"+instance+"/connection", "owner", map[string]interface{}{"api_key": "unused"})
		if probe["code"] != float64(common.CodeSuccess) || probe["data"].(map[string]any)["model_name"] != "Qwen/custom" {
			t.Fatalf("stored instance probe: %v", probe)
		}
		var receipt bool
		if err := readback.QueryRow("SELECT extra::jsonb->>'verify'='success' AND (extra::jsonb->>'max_tokens')::int=131072 AND extra::jsonb->>'thinking'='true' FROM tenant_model WHERE id=$1", modelID).Scan(&receipt); err != nil || !receipt {
			t.Fatal("wrong verification or lost model settings", err)
		}
		var instanceID, canonicalProvider string
		if err := readback.QueryRow("SELECT m.instance_id,p.provider_name FROM tenant_model m JOIN tenant_model_provider p ON p.id=m.provider_id WHERE m.id=$1 AND p.tenant_id='owner-tenant'", modelID).Scan(&instanceID, &canonicalProvider); err != nil {
			t.Fatal(err)
		}
		// The API accepts case-insensitive selectors and persists catalog spelling.
		if canonicalProvider != "VLLM" {
			t.Fatal("expected canonical provider name")
		}
		assertUsage := func(prompt, completion int) {
			t.Helper()
			u := observed.Swap(nil)
			if u == nil || u.TenantID != "owner-tenant" || u.UserID != "owner" || u.InstanceID != instanceID || u.ModelName != "Qwen/custom" || u.ProviderName != canonicalProvider || u.Type != "chat" || u.ErrorMessage != "" || u.StartAt.IsZero() || u.ResponseTimeMS < 0 {
				t.Fatal("missing or incorrect request identity")
			}
			if !u.Reported || u.InputTokens != prompt || u.OutputTokens != completion || u.TotalTokens != prompt+completion {
				t.Fatal("usage does not match provider snapshot")
			}
			raw, _ := json.Marshal(u)
			if bytes.Contains(raw, []byte("fixture-key")) || bytes.Contains(raw, []byte("api_key")) {
				t.Fatal("usage contains credentials")
			}
		}
		body := map[string]interface{}{"provider_name": "vllm", "instance_name": instance, "model_name": "Qwen/custom", "message": "q", "thinking": false}
		_, result = request("POST", "/api/v1/chat/to_model", "owner", body)
		if result["code"] != float64(0) || result["answer"] != fmt.Sprintf("answer-%d", i) {
			t.Fatalf("chat %v", result)
		}
		usage := map[string]any{"prompt_tokens": float64(7 + i), "completion_tokens": float64(3), "total_tokens": float64(10 + i)}
		if !reflect.DeepEqual(result["usage"], usage) {
			t.Fatal("wrong tenant model usage", result)
		}
		assertUsage(7+i, 3)

		body = map[string]interface{}{"model_id": modelID, "message": "q", "thinking": false}
		_, result = request("POST", "/api/v1/chat/to_model", "owner", body)
		if result["code"] != float64(0) || result["answer"] != fmt.Sprintf("answer-%d", i) || !reflect.DeepEqual(result["usage"], usage) {
			t.Fatalf("registered chat %v", result)
		}
		assertUsage(7+i, 3)

		multimodal := []map[string]interface{}{{"role": "system", "content": "rules"}, {"role": "assistant", "content": "previous", "reasoning_content": "thought"}, {"role": "user", "content": []interface{}{map[string]interface{}{"type": "text", "text": "describe"}, map[string]interface{}{"type": "image_url", "image_url": map[string]interface{}{"url": "https://example.com/a.png"}}}}}
		delete(body, "message")
		body["messages"] = multimodal
		_, result = request("POST", "/api/v1/chat/to_model", "owner", body)
		encoded, _ := json.Marshal(multimodal)
		var expected interface{}
		json.Unmarshal(encoded, &expected)
		if result["code"] != float64(0) || result["answer"] != fmt.Sprintf("answer-%d", i) || !reflect.DeepEqual(received[i].Load(), expected) {
			t.Fatalf("multimodal history/response lost: %v %v", result, received[i].Load())
		}
		assertUsage(7+i, 3)
		body["stream"] = true
		raw, _ := json.Marshal(body)
		streamRequest, _ := http.NewRequest("POST", api.URL+"/api/v1/chat/to_model", bytes.NewReader(raw))
		streamRequest.Header.Set("Content-Type", "application/json")
		streamRequest.Header.Set("X-Fixture-User", "owner")
		streamResponse, err := http.DefaultClient.Do(streamRequest)
		if err != nil {
			t.Fatal(err)
		}
		streamBody, err := io.ReadAll(streamResponse.Body)
		streamResponse.Body.Close()
		if err != nil {
			t.Fatal(err)
		}
		encoded, _ = json.Marshal(multimodal)
		json.Unmarshal(encoded, &expected)
		if streamResponse.StatusCode != 200 || !strings.Contains(string(streamBody), "[DONE]") || !strings.Contains(string(streamBody), fmt.Sprintf("answer-%d", i)) || !reflect.DeepEqual(received[i].Load(), expected) {
			t.Fatalf("stream history lost: %s %v", streamBody, received[i].Load())
		}
		assertUsage(i, 0)
		body["stream"] = false
		_, result = request("POST", "/api/v1/chat/to_model", "other", body)
		if result["code"] == float64(0) {
			t.Fatal("cross-tenant chat allowed")
		}
		failure := observed.Swap(nil)
		if failure == nil || failure.Reported || failure.UserID != "other" || failure.ErrorMessage != "model request failed" || failure.TenantID != "" || failure.InstanceID != "" || failure.TotalTokens != 0 {
			t.Fatal("failed authorization exposed usage or binding")
		}
		body["stream"] = true
		_, result = request("POST", "/api/v1/chat/to_model", "other", body)
		if result["code"] == float64(0) {
			t.Fatal("cross-tenant streaming allowed")
		}
		if u := observed.Swap(nil); u == nil || u.ErrorMessage == "" || u.Reported || u.InstanceID != "" {
			t.Fatal("stream authorization did not fail before SSE")
		}
		body["stream"] = false
		bound, err := svc.GetChatModel(t.Context(), "owner-tenant", "Qwen/custom@"+instance+"@vllm")
		if err != nil {
			t.Fatal(err)
		}
		if bound.ModelConfig.Thinking == nil || !*bound.ModelConfig.Thinking {
			t.Fatal("stored thinking default lost")
		}
		if _, err := svc.GetEmbeddingModel(t.Context(), "owner-tenant", "Qwen/custom@"+instance+"@vllm"); err == nil {
			t.Fatal("capability mismatch allowed")
		}
		answer, err := bound.Chat(t.Context(), "system", []map[string]string{{"role": "assistant", "content": "history"}, {"role": "user", "content": "q"}}, map[string]interface{}{"thinking": false, "max_tokens": 64, "stop": []string{"STOP"}})
		if err != nil || answer != fmt.Sprintf("answer-%d", i) {
			t.Fatalf("bound %q %v", answer, err)
		}
		var frames []string
		err = bound.ChatStreamlyWithSender(t.Context(), []models.Message{{Role: "system", Content: "system"}, {Role: "user", Content: "q"}}, map[string]interface{}{"thinking": false}, nil, func(content, reason *string) error {
			if content != nil {
				frames = append(frames, *content)
			}
			if reason != nil {
				frames = append(frames, *reason)
			}
			return nil
		})
		if err != nil || len(frames) != 3 || frames[2] != "[DONE]" {
			t.Fatalf("stream %v %v", frames, err)
		}
		ctx, cancel := context.WithCancel(context.Background())
		cancel()
		_, err = bound.Chat(ctx, "", []map[string]string{{"role": "user", "content": "q"}}, map[string]interface{}{"thinking": false})
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("cancel %v", err)
		}
		_, result = request("PATCH", path+"/Qwen/custom", "owner", map[string]interface{}{"status": "inactive"})
		if result["code"] != float64(0) {
			t.Fatalf("disable %v", result)
		}
		if _, err := svc.GetChatModel(t.Context(), "owner-tenant", "Qwen/custom@"+instance+"@vllm"); err == nil {
			t.Fatal("disabled custom model resolved")
		}
		if _, _, name, enabled, err := service.NewTenantService().GetModelInfo(t.Context(), "owner-tenant", "Qwen/custom@"+instance+"@vllm", "chat"); err != nil || enabled || name == nil || *name != "Qwen/custom" {
			t.Fatalf("disabled default display: name=%v enabled=%v err=%v", name, enabled, err)
		}
		_, result = request("GET", path, "owner", nil)
		if result["data"].([]interface{})[0].(map[string]interface{})["status"] != "inactive" {
			t.Fatal("disabled list status incorrect")
		}
		_, result = request("PATCH", path+"/Qwen/custom", "owner", map[string]interface{}{"status": "active"})
		if result["code"] != float64(0) {
			t.Fatalf("enable %v", result)
		}
		var extra, statusDB, instanceExtra string
		if err := readback.QueryRow(`SELECT m.extra,m.status,i.extra FROM tenant_model m JOIN tenant_model_instance i ON i.id=m.instance_id WHERE m.model_name=$1 AND i.instance_name=$2`, "Qwen/custom", instance).Scan(&extra, &statusDB, &instanceExtra); err != nil {
			t.Fatal(err)
		}
		var fields map[string]interface{}
		json.Unmarshal([]byte(extra), &fields)
		if fields["max_tokens"] != float64(131072) || fields["thinking"] != true || statusDB != "active" || !strings.Contains(instanceExtra, fixtures[i].URL) {
			t.Fatalf("SQL readback %s %s %s", extra, statusDB, instanceExtra)
		}
	}
	// Concurrent duplicate declarations have one physical winner in this instance.
	var outcomes [6]common.ErrorCode
	var group sync.WaitGroup
	for i := range outcomes {
		group.Add(1)
		go func() {
			defer group.Done()
			outcomes[i], _ = svc.AddCustomModel(t.Context(), &service.ModelRequest{ProviderName: "vllm", InstanceName: "local-0", ModelName: "concurrent", ModelType: "chat", MaxTokens: 1024}, "owner")
		}()
	}
	group.Wait()
	winners := 0
	for _, code := range outcomes {
		if code == common.CodeSuccess {
			winners++
		} else if code != common.CodeConflict {
			t.Fatalf("concurrent add code %d", code)
		}
	}
	var physical int
	if err := readback.QueryRow("SELECT count(*) FROM tenant_model WHERE model_name='concurrent'").Scan(&physical); err != nil || physical != 1 || winners != 1 {
		t.Fatalf("duplicate winners %d rows %d %v", winners, physical, err)
	}
	if err := dao.DB.Model(&entity.Tenant{}).Where("id = ?", "owner-tenant").Update("llm_id", "Qwen/custom@local-0@vllm").Error; err != nil {
		t.Fatal(err)
	}
	temporary := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer temporary-fixture" {
			t.Error("wrong temporary credential")
		}
		switch r.URL.Path {
		case "/v1/models":
			fmt.Fprint(w, `{"data":[{"id":"Qwen/custom"}]}`)
		case "/v1/chat/completions":
			var body struct{ Model string }
			if json.NewDecoder(r.Body).Decode(&body) != nil || body.Model != "Qwen/custom" {
				t.Error("did not probe the discovered model")
			}
			fmt.Fprint(w, `{"choices":[{"message":{"content":"OK"}}]}`)
		default:
			t.Error("wrong temporary probe endpoint")
		}
	}))
	defer temporary.Close()
	_, probe := request("POST", "/api/v1/providers/vllm/connection", "owner", map[string]interface{}{"api_key": "temporary-fixture", "base_url": temporary.URL + "/v1"})
	if probe["code"] != float64(common.CodeSuccess) || probe["data"].(map[string]any)["verified"] != true {
		t.Fatalf("temporary probe: %v", probe)
	}
	var savedCount int
	if err := readback.QueryRow("SELECT count(*) FROM tenant_model_instance WHERE api_key IN ('fixture-key-0','fixture-key-1')").Scan(&savedCount); err != nil || savedCount != 2 {
		t.Fatalf("saved probe credentials count=%d err=%v", savedCount, err)
	}
	defaultModel, err := svc.GetChatModel(t.Context(), "owner-tenant", "")
	if err != nil || defaultModel.ModelConfig.Thinking == nil || !*defaultModel.ModelConfig.Thinking {
		t.Fatalf("default custom model %v %v", defaultModel, err)
	}
	tenantSvc := service.NewTenantService()
	if err := tenantSvc.SetTenantDefaultModels(t.Context(), "owner", "vllm", "local-1", "Qwen/custom", "chat", ""); err != nil {
		t.Fatal(err)
	}
	saved, err := tenantSvc.GetDefaultModelName(t.Context(), "owner-tenant", entity.ModelTypeChat)
	if err != nil || saved != "Qwen/custom@local-1@VLLM" {
		t.Fatalf("saved default %q %v", saved, err)
	}
	if _, _, _, enabled, err := tenantSvc.GetModelInfo(t.Context(), "owner-tenant", saved, "chat"); err != nil || !enabled {
		t.Fatalf("custom default not available: %v", err)
	}
	if code, err := svc.AddModelProvider(t.Context(), "OpenAI", "owner"); code != common.CodeSuccess || err != nil {
		t.Fatalf("add static provider: %v %v", code, err)
	}
	_, createdEmpty := request("POST", "/api/v1/providers/OpenAI/instances", "owner", map[string]interface{}{
		"instance_name": "empty", "api_key": "test-key", "base_url": fixtures[0].URL + "/v1", "model_info": []interface{}{},
	})
	if createdEmpty["code"] != float64(common.CodeSuccess) {
		t.Fatalf("create empty instance: %v", createdEmpty)
	}
	var registered int
	if err := readback.QueryRow("SELECT count(*) FROM tenant_model m JOIN tenant_model_instance i ON i.id=m.instance_id WHERE i.instance_name='empty'").Scan(&registered); err != nil || registered != 0 {
		t.Fatal("empty instance unexpectedly had catalog rows", registered, err)
	}
	const defaultPath = "/api/v1/models/default"
	var selectedID string
	if err := readback.QueryRow("SELECT tenant_llm_id FROM t_ai_tenants WHERE id='owner-tenant'").Scan(&selectedID); err != nil || !models.IsRegisteredModelID(selectedID) {
		t.Fatal("custom model default was not bound", err)
	}
	_, catalogOnly := request("PATCH", defaultPath, "owner", map[string]interface{}{
		"model_provider": "OpenAI", "model_instance": "empty", "model_name": "gpt-6.1-sol", "model_type": "chat",
	})
	if catalogOnly["code"] != float64(common.CodeDataError) {
		t.Fatalf("catalog-only model accepted as default: %v", catalogOnly)
	}
	for _, mismatch := range []struct {
		user string
		body map[string]interface{}
	}{
		{"other", map[string]interface{}{"model_id": selectedID, "model_type": "chat"}},
		{"owner", map[string]interface{}{"model_id": selectedID, "model_instance": "local-0", "model_type": "chat"}},
		{"owner", map[string]interface{}{"model_provider": "vllm", "model_instance": "local-1", "model_name": "Qwen/custom", "model_type": "rerank"}},
	} {
		_, rejected := request("PATCH", defaultPath, mismatch.user, mismatch.body)
		if rejected["code"] != float64(common.CodeDataError) {
			t.Fatalf("mismatched model accepted as default: %v", rejected)
		}
	}
	var unchanged bool
	if err := readback.QueryRow("SELECT tenant_llm_id=$1 AND llm_id=$2 FROM t_ai_tenants WHERE id='owner-tenant'", selectedID, saved).Scan(&unchanged); err != nil || !unchanged {
		t.Fatal("failed selection changed the saved default", err)
	}
	_, accepted := request("PATCH", defaultPath, "owner", map[string]interface{}{"model_id": selectedID, "model_type": "chat"})
	if accepted["code"] != float64(common.CodeSuccess) {
		t.Fatalf("registered custom model was rejected: %v", accepted)
	}
	if code, err := svc.DropProviderInstances(t.Context(), "OpenAI", "owner", []string{"empty"}); code != common.CodeSuccess || err != nil {
		t.Fatalf("remove isolated catalog fixture: %v %v", code, err)
	}
	if tts, err := tenantSvc.GetDefaultModelName(t.Context(), "owner-tenant", entity.ModelTypeTTS); err != nil || tts != "" {
		t.Fatal("nil TTS failed", err)
	}

	instances, code, err := svc.ListProviderInstances(t.Context(), "vllm", "owner")
	if code != common.CodeSuccess || err != nil || len(instances) != 2 || instances[0]["extra"] == nil || instances[0]["region"] != "private" {
		t.Fatalf("instance extras %v %v", instances, err)
	}
	status, _ := request("POST", "/api/v1/providers/vllm/instances/local-0/models", "", map[string]interface{}{"model_name": "noauth", "model_type": "chat", "max_tokens": 1})
	if status != http.StatusUnauthorized {
		t.Fatal("unauthenticated creation allowed")
	}
	if dao.GetModelProviderManager().FindProvider("vllm").URL["default"] != "" {
		t.Fatal("global provider URLs polluted")
	}
	if calls[0].Load() != 8 || calls[1].Load() != 8 {
		t.Fatalf("unexpected provider calls %d %d", calls[0].Load(), calls[1].Load())
	}
	if code, err := svc.CreateProviderInstance(t.Context(), "vllm", "default", "fixture-key-default", "owner", "", fixtures[0].URL+"/v1"); err != nil || code != common.CodeSuccess {
		t.Fatalf("default instance %v", err)
	}
	if code, err := svc.AddCustomModel(t.Context(), &service.ModelRequest{ProviderName: "vllm", InstanceName: "default", ModelName: "default-model", ModelType: "chat", MaxTokens: 1024}, "owner"); err != nil || code != common.CodeSuccess {
		t.Fatal(err)
	}
	if _, err := svc.GetChatModel(t.Context(), "owner-tenant", "default-model@vllm"); err != nil {
		t.Fatal("two part default reference failed", err)
	}
	if _, err := svc.GetChatModel(t.Context(), "owner-tenant", "default-model@default@vllm"); err != nil {
		t.Fatal(err)
	}
	var bound string
	if err := readback.QueryRow("SELECT tenant_llm_id FROM t_ai_tenants WHERE id='owner-tenant'").Scan(&bound); err != nil || !models.IsRegisteredModelID(bound) {
		t.Fatal("case-insensitive provider selection lost the registered ID", err)
	}
	if err := tenantSvc.SetTenantDefaultModels(t.Context(), "owner", "", "", "", "chat", ""); err != nil {
		t.Fatal(err)
	}
	var cleared bool
	if err := readback.QueryRow("SELECT tenant_llm_id IS NULL AND llm_id='' FROM t_ai_tenants WHERE id='owner-tenant'").Scan(&cleared); err != nil || !cleared {
		t.Fatal("default not cleared atomically", err)
	}
	if _, err := svc.GetChatModel(t.Context(), "owner-tenant", ""); err == nil || !strings.Contains(err.Error(), "no default") {
		t.Fatal("empty default not explicit", err)
	}
	if code, err := svc.AlterProviderInstance(t.Context(), "owner", "vllm", "default", "renamed", nil); err != nil || code != common.CodeSuccess {
		t.Fatal("rename failed", err)
	}
	if _, err := svc.GetChatModel(t.Context(), "owner-tenant", "default-model@renamed@vllm"); err != nil {
		t.Fatal("renamed model not found", err)
	}
	if code, err := svc.AlterProviderInstance(t.Context(), "owner", "vllm", "renamed", "default", nil); err != nil || code != common.CodeSuccess {
		t.Fatal("rename back failed", err)
	}

	if err := dao.DB.Model(&entity.TenantModel{}).Where("model_name = ?", "Qwen/custom").Update("extra", "invalid").Error; err != nil {
		t.Fatal(err)
	}
	if _, err := svc.GetChatModel(t.Context(), "owner-tenant", "Qwen/custom@local-0@vllm"); err == nil {
		t.Fatal("corrupt model extra accepted")
	}
	if err := dao.DB.Model(&entity.TenantModel{}).Where("model_name = ?", "Qwen/custom").Update("extra", `{"max_tokens":131072,"thinking":true}`).Error; err != nil {
		t.Fatal(err)
	}
	if code, err := svc.DropProviderInstances(t.Context(), "vllm", "owner", []string{"default"}); err != nil || code != common.CodeSuccess {
		t.Fatal(err)
	}
	exerciseAIMLAPIProvider(t, svc, readback, request)
	exerciseGreenPTProvider(t, svc, readback, request)
	exerciseNVIDIAProvider(t, svc, readback, request)
	exerciseProviderVerification(t, svc, readback, request)
	exerciseModelDeletion(t, svc, readback, request)
	exerciseCatalogDeletionRace(t, svc, readback)
	exerciseInstanceModelEdit(t, svc, readback, request, fixtures[0].URL+"/v1")
	exerciseProviderToolMatrix(t, svc, readback, request)
	exerciseSoMarkModels(t, readback, request)
	exerciseMistralOCR(t, svc, readback, request)
	exerciseMistralMedia(t, svc, readback, request)
	exerciseStepFunRegions(t, svc, readback, request)
	exerciseHuggingFaceProvider(t, svc, readback, request)
	if err := pool.Close(); err != nil {
		t.Fatal(err)
	}
	if _, _, err := svc.ChatToModelWithMessages(t.Context(), "vllm", "local-0", "Qwen/custom", "owner", []models.Message{{Role: "user", Content: "q"}}, &models.APIConfig{}, &models.ChatConfig{}, nil); err == nil {
		t.Fatal("database failure became success")
	}
}

// A shared catalog name must never replace the settings owned by an instance.
func exerciseInstanceModelEdit(t *testing.T, svc *service.ModelProviderService, db *sql.DB, request func(string, string, string, map[string]any) (int, map[string]any), endpoint string) {
	t.Helper()
	if code, err := svc.AddModelProvider(t.Context(), "Tongyi-Qianwen", "owner"); code != common.CodeSuccess || err != nil {
		t.Fatalf("add provider for edit: %v %v", code, err)
	}
	const prefix = "/api/v1/providers/Tongyi-Qianwen/instances"
	const model = "qwen3-vl-plus"
	list := func(path string) map[string]any {
		t.Helper()
		_, result := request("GET", path, "owner", nil)
		items, ok := result["data"].([]any)
		if !ok {
			t.Fatalf("model inventory: %v", result)
		}
		var found map[string]any
		for _, item := range items {
			row := item.(map[string]any)
			if row["name"] == model {
				if found != nil {
					t.Fatal("duplicate registration")
				}
				found = row
			}
		}
		if found == nil {
			t.Fatal("catalog model not registered")
		}
		return found
	}
	var firstID string
	for i, limit := range []int{8192, 0} {
		name := fmt.Sprintf("edit-%d", i)
		_, created := request("POST", prefix, "owner", map[string]any{"instance_name": name, "api_key": "controlled-test-key", "base_url": endpoint})
		if created["code"] != float64(0) {
			t.Fatalf("instance creation: %v", created)
		}
		path := prefix + "/" + name + "/models"
		initial := list(path)
		if initial["max_tokens"] != float64(256000) || initial["is_tools"] != true || initial["instance_name"] != name {
			t.Fatalf("catalog defaults missing: %v", initial)
		}
		id, ok := initial["model_id"].(string)
		if !ok || !models.IsRegisteredModelID(id) || id == firstID {
			t.Fatalf("invalid model identity for %s", name)
		}
		if i == 0 {
			firstID = id
		}
		payload := map[string]any{"model_id": id, "model_type": []string{"chat"}, "max_tokens": limit, "extra": map[string]bool{"is_tools": i == 1}}
		_, saved := request("PATCH", path+"/"+model, "owner", payload)
		if saved["code"] != float64(0) {
			t.Fatalf("edit: %v", saved)
		}
		for _, row := range []map[string]any{saved["data"].(map[string]any), list(path)} {
			if row["model_id"] != id || row["max_tokens"] != float64(limit) || row["is_tools"] != (i == 1) || !reflect.DeepEqual(row["model_types"], []any{"chat"}) {
				t.Fatalf("edit lost during readback: %v", row)
			}
		}
		payload["max_tokens"] = 12345
		if _, foreign := request("PATCH", path+"/"+model, "other", payload); foreign["code"] == float64(0) {
			t.Fatal("foreign edit allowed")
		}
		if i == 1 {
			payload["model_id"] = firstID
			if _, other := request("PATCH", path+"/"+model, "owner", payload); other["code"] == float64(0) {
				t.Fatal("wrong instance accepted")
			}
		}
	}
	for i, limit := range []int{8192, 0} {
		name := fmt.Sprintf("edit-%d", i)
		row := list(prefix + "/" + name + "/models")
		var raw string
		if err := db.QueryRow("SELECT extra FROM tenant_model WHERE id=$1 AND model_name=$2", row["model_id"], model).Scan(&raw); err != nil {
			t.Fatal(err)
		}
		var extra map[string]any
		if json.Unmarshal([]byte(raw), &extra) != nil || extra["max_tokens"] != float64(limit) || extra["is_tools"] != (i == 1) || row["max_tokens"] != extra["max_tokens"] || row["is_tools"] != extra["is_tools"] {
			t.Fatal("edit or denial affected instance metadata")
		}
	}
}

func exerciseProviderVerification(t *testing.T, svc *service.ModelProviderService, db *sql.DB, request func(string, string, string, map[string]any) (int, map[string]any)) {
	t.Helper()
	var calls atomic.Int32
	var rotate atomic.Bool
	var instance string
	vendor := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.Header.Get("Authorization") != "Bearer candidate-key" || r.Method != "POST" || r.URL.Path != "/v1/chat/completions" {
			t.Error("model escaped its credential or endpoint")
			return
		}
		var body struct{ Model string }
		if json.NewDecoder(r.Body).Decode(&body) != nil {
			t.Error("invalid request")
			return
		}
		if rotate.Load() {
			if _, err := db.Exec("UPDATE tenant_model_instance SET api_key='new-key' WHERE id=$1", instance); err != nil {
				t.Error(err)
			}
		}
		switch body.Model {
		case "offline":
			http.Error(w, "private supplier body with candidate-key", 401)
		case "online":
			fmt.Fprint(w, `{"choices":[{"message":{"content":"OK"}}]}`)
		default:
			t.Error("unknown request")
		}
	}))
	const base = "/api/v1/providers/vllm"
	custom := func(name string) map[string]any {
		return map[string]any{"model_name": name, "model_types": []string{"chat"}, "max_tokens": 2048}
	}
	candidate := map[string]any{"api_key": "candidate-key", "base_url": vendor.URL + "/v1", "model_ids": []string{}, "custom_models": []any{custom("offline"), custom("online")}}
	check := func(method, path, user string, body map[string]any, success bool) map[string]any {
		t.Helper()
		_, got := request(method, base+path, user, body)
		if (got["code"] == float64(common.CodeSuccess)) != success || strings.Contains(fmt.Sprint(got), "candidate-key") || strings.Contains(fmt.Sprint(got), "private supplier body") {
			t.Fatalf("%s %s: unsafe response or bad code %v", method, path, got["code"])
		}
		return got
	}
	result := check("POST", "/connection", "owner", candidate, true)
	report := result["data"].(map[string]any)
	rows := report["results"].([]any)
	if report["model_name"] != "online" || len(rows) != 2 || rows[0].(map[string]any)["verified"] != false || rows[1].(map[string]any)["verified"] != true || calls.Load() != 2 {
		t.Fatal("lost per-model results")
	}
	var count int
	if err := db.QueryRow("SELECT count(*) FROM tenant_model WHERE model_name IN ('offline','online')").Scan(&count); err != nil || count != 0 {
		t.Fatal("draft wrote models", err)
	}
	check("POST", "/connection?connection_only=true", "owner", candidate, false)
	check("POST", "/connection", "owner", map[string]any{"api_key": "candidate-key", "base_url": vendor.URL + "/v1", "model_info": []any{}}, false)
	check("POST", "/connection", "owner", map[string]any{"api_key": "candidate-key", "base_url": vendor.URL + "/v1", "model_ids": []string{}}, false)
	if calls.Load() != 2 {
		t.Fatal("invalid selection made a provider call")
	}
	candidate["instance_name"] = "probe"
	check("POST", "/instances", "owner", candidate, true)
	var good, bad string
	if err := db.QueryRow("SELECT instance_id,id FROM tenant_model WHERE model_name='online'").Scan(&instance, &good); err != nil {
		t.Fatal(err)
	}
	if err := db.QueryRow("SELECT id FROM tenant_model WHERE model_name='offline'").Scan(&bad); err != nil {
		t.Fatal(err)
	}
	assertStatus := func(id, status string) {
		t.Helper()
		var got string
		if err := db.QueryRow("SELECT extra::jsonb->>'verify' FROM tenant_model WHERE id=$1", id).Scan(&got); err != nil || got != status {
			t.Fatal("wrong per-model receipt", err, got)
		}
	}
	assertStatus(good, "success")
	assertStatus(bad, "fail")
	if _, err := db.Exec(`UPDATE tenant_model SET extra = (extra::jsonb || '{"verify":"unknown","opaque":"preserve"}'::jsonb)::text WHERE instance_id=$1`, instance); err != nil {
		t.Fatal(err)
	}
	path := "/instances/" + instance + "/connection?model_id="
	before := calls.Load()
	check("GET", path+bad, "other", nil, false)
	check("GET", "/instances/local-0/connection?model_id="+good, "owner", nil, false)
	check("GET", path+bad+"&connection_only=true", "owner", nil, false)
	check("GET", path+good+"&model_id="+bad, "owner", nil, false)
	check("POST", "/connection", "owner", map[string]any{"instance_id": instance, "api_key": "changed"}, false)
	check("POST", "/connection", "owner", map[string]any{"instance_id": instance, "base_url": vendor.URL + "/other"}, false)
	if calls.Load() != before {
		t.Fatal("invalid selector leaked a provider call")
	}
	check("GET", path+bad, "owner", nil, false)
	assertStatus(good, "unknown")
	assertStatus(bad, "fail")
	check("POST", "/connection", "owner", map[string]any{"instance_id": instance, "model_info": []any{map[string]any{"model_name": "online"}}}, true)
	assertStatus(good, "success")
	assertStatus(bad, "fail")
	if err := db.QueryRow("SELECT count(*) FROM tenant_model WHERE instance_id=$1 AND extra::jsonb->>'opaque'='preserve'", instance).Scan(&count); err != nil || count != 2 {
		t.Fatal("opaque instance metadata changed", err)
	}
	if _, err := db.Exec(`UPDATE tenant_model SET extra = (extra::jsonb || '{"verify":"unknown"}'::jsonb)::text WHERE id=$1`, good); err != nil {
		t.Fatal(err)
	}
	rotate.Store(true)
	response := check("GET", path+good, "owner", nil, false)
	if response["code"] != float64(common.CodeConflict) || calls.Load() != before+3 {
		t.Fatal("credential rotation missed", response["code"])
	}
	assertStatus(good, "unknown")
	assertStatus(bad, "fail")
	if code, err := svc.DropProviderInstances(t.Context(), "vllm", "owner", []string{"probe"}); err != nil || code != common.CodeSuccess {
		t.Fatal(err)
	}
}

func exerciseStepFunRegions(t *testing.T, svc *service.ModelProviderService, db *sql.DB, request func(string, string, string, map[string]any) (int, map[string]any)) {
	t.Helper()
	if code, err := svc.AddModelProvider(t.Context(), "StepFun", "owner"); code != common.CodeSuccess || err != nil {
		t.Fatal(code, err)
	}
	defer func() {
		if code, err := svc.DeleteModelProvider(t.Context(), "owner", "StepFun"); code != common.CodeSuccess || err != nil {
			t.Error("StepFun cleanup failed", code, err)
		}
	}()
	var calls atomic.Int32
	server := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := calls.Add(1)
		token, path := "local-cn", "/custom/v1/chat/completions"
		switch {
		case n > 3:
			token, path = "local-plan", "/step_plan/v1/chat/completions"
		case n > 2:
			token = "local-global"
		}
		if r.URL.Path != path || r.Header.Get("Authorization") != "Bearer "+token {
			t.Error("StepFun endpoint or credential mismatch")
		}
		fmt.Fprint(w, `{"choices":[{"message":{"content":"ok"}}]}`)
	}))
	const prefix = "/api/v1/providers/StepFun"
	check := func(verb, path, user string, data map[string]any, ok bool) {
		t.Helper()
		_, response := request(verb, prefix+path, user, data)
		if (response["code"] == float64(common.CodeSuccess)) != ok || strings.Contains(fmt.Sprint(response), "local-") {
			t.Fatalf("%s %s %s: %v", user, verb, path, response["code"])
		}
	}
	base := server.URL + "/custom/v1"
	body := map[string]any{"api_key": "local-cn", "region": "invalid", "base_url": base, "model_ids": []string{"step-3.5-flash"}}
	check("POST", "/connection", "owner", body, false)
	body["region"] = "china"
	check("POST", "/connection", "owner", body, true)
	body["instance_name"] = "lab"
	check("POST", "/instances", "other", body, false)
	check("POST", "/instances", "owner", body, true)
	read := func(region string) {
		t.Helper()
		var found, endpoint string
		err := db.QueryRow(`SELECT i.extra::jsonb->>'region', i.extra::jsonb->>'base_url' FROM tenant_model_instance i JOIN tenant_model_provider p ON p.id=i.provider_id WHERE p.tenant_id='owner-tenant' AND p.provider_name='StepFun' AND i.instance_name='lab'`).Scan(&found, &endpoint)
		if err != nil || found != region || endpoint != base {
			t.Fatal("incorrect region or private endpoint", err)
		}
	}
	check("PUT", "/instances/lab", "owner", map[string]any{"region": "default"}, false)
	check("PUT", "/instances/lab", "owner", map[string]any{"region": "bad", "api_key": "local-global"}, false)
	check("PUT", "/instances/lab", "owner", map[string]any{"base_url": server.URL + "/other/v1"}, false)
	read("china")
	if calls.Load() != 2 {
		t.Fatal("invalid edits contacted provider")
	}
	check("PUT", "/instances/lab", "owner", map[string]any{"region": "default", "api_key": "local-global"}, true)
	read("default")
	model, err := svc.GetChatModel(t.Context(), "owner-tenant", "step-3.5-flash@lab@StepFun")
	if err != nil {
		t.Fatal("load StepFun", err)
	}
	result, err := model.ChatWithMessages(t.Context(), []models.Message{{Role: "user", Content: "hi"}}, nil, nil)
	if err != nil || result == nil || result.Answer == nil || *result.Answer != "ok" || calls.Load() != 3 {
		t.Fatal("reloaded StepFun binding", err)
	}

	for _, change := range []map[string]any{
		{"region": "plan"},
		{"region": "plan", "api_key": "local-plan", "base_url": "https://api.stepfun.com/v1"},
		{"region": "china", "api_key": "local-cn", "base_url": "https://api.stepfun.com/step_plan/v1"},
	} {
		check("PUT", "/instances/lab", "owner", change, false)
		read("default")
	}
	if calls.Load() != 3 {
		t.Fatal("invalid subscription edits contacted provider")
	}
	base = server.URL + "/step_plan/v1"
	plan := map[string]any{"region": "plan", "api_key": "local-plan", "base_url": base, "model_ids": []string{"step-3.5-flash"}}
	check("POST", "/connection", "owner", plan, true)
	delete(plan, "model_ids")
	check("PUT", "/instances/lab", "owner", plan, true)
	read("plan")
	model, err = svc.GetChatModel(t.Context(), "owner-tenant", "step-3.5-flash@lab@StepFun")
	if err != nil {
		t.Fatal("load Step Plan", err)
	}
	result, err = model.ChatWithMessages(t.Context(), []models.Message{{Role: "user", Content: "hello"}}, nil, nil)
	if err != nil || result == nil || result.Answer == nil || *result.Answer != "ok" || calls.Load() != 5 {
		t.Fatal("reloaded Step Plan binding", err)
	}
}

// SoMark is an ingestion parser. Use a tenant registration, without pretending
// it has a chat driver or probing the external cloud service.
func exerciseSoMarkModels(t *testing.T, db *sql.DB, request func(string, string, string, map[string]any) (int, map[string]any)) {
	t.Helper()
	if err := dao.DB.Create(&entity.TenantModelProvider{ID: "parser-somark", ProviderName: "SoMark", TenantID: "owner-tenant"}).Error; err != nil {
		t.Fatal(err)
	}
	endpoint, err := service.EncodeProviderInstanceExtra("default", "https://parser.invalid")
	if err != nil {
		t.Fatal(err)
	}
	legacy := `{"somark_api_key":"private-token","somark_image_format":"url","somark_enable_image_understanding":true,"SOMARK_ENABLE_TABLE_IMAGE":"0","hidden":"private-value"}`
	if err := dao.DB.Create(&entity.TenantModelInstance{ID: "parser-office", ProviderID: "parser-somark", InstanceName: "office", Status: "active", Extra: endpoint, APIKey: legacy}).Error; err != nil {
		t.Fatal(err)
	}
	const prefix = "/api/v1/providers/SoMark/instances/office"
	const path = prefix + "/models"
	send := func(method, path string, payload map[string]any) any {
		t.Helper()
		status, response := request(method, path, "owner", payload)
		if status != 200 || response["code"] != float64(0) || strings.Contains(fmt.Sprint(response), "private-") {
			t.Fatalf("SoMark %s failed or leaked a secret: %d %v", method, status, response["code"])
		}
		return response["data"]
	}
	model := func(name string, enabled bool) map[string]any {
		return map[string]any{"model_name": name, "model_type": []string{"ocr"}, "max_tokens": 0, "extra": map[string]any{"is_tools": false, "somark_enable_image_understanding": enabled, "somark_formula_format": "mathml"}}
	}
	created := send("POST", path, map[string]any{"models": []any{model("reports", false), model("figures", true)}}).([]any)
	if len(created) != 2 {
		t.Fatal("missing parser models")
	}
	id := created[0].(map[string]any)["id"].(string)
	update := map[string]any{"model_id": id, "extra": map[string]any{"somark_image_format": "base64", "somark_enable_text_cross_page": true}}
	row := send("PATCH", path+"/reports", update).(map[string]any)
	if row["extra"].(map[string]any)["somark_image_format"] != "base64" {
		t.Fatal("missing patch response")
	}
	for _, user := range []string{"other", "owner"} {
		bad := map[string]any{"somark_enable_image_understanding": "false"}
		if user == "other" {
			bad = map[string]any{"somark_image_format": "none"}
		}
		if _, response := request("PATCH", path+"/reports", user, map[string]any{"extra": bad}); response["code"] == float64(0) {
			t.Fatal("accepted invalid update")
		}
	}
	for _, rotate := range []bool{false, true} {
		if rotate {
			send("PUT", prefix, map[string]any{"api_key": "private-rotated"})
		}
		rows := send("GET", path, nil).([]any)
		if len(rows) != 2 {
			t.Fatal("inventory changed size")
		}
		for _, value := range rows {
			row := value.(map[string]any)
			extra := row["extra"].(map[string]any)
			changed := row["name"] == "reports"
			if extra["is_tools"] != false || extra["somark_enable_table_image"] != false || extra["somark_enable_image_understanding"] != !changed || extra["somark_formula_format"] != "mathml" || extra["somark_image_format"] != map[bool]string{true: "base64", false: "url"}[changed] {
				t.Fatal("cross-model options or missing explicit false")
			}
			var stored, credential string
			if err := db.QueryRow("SELECT m.extra, i.api_key FROM tenant_model m JOIN tenant_model_instance i ON m.instance_id=i.id WHERE m.id=$1", row["id"]).Scan(&stored, &credential); err != nil {
				t.Fatal(err)
			}
			var attrs map[string]any
			if json.Unmarshal([]byte(stored), &attrs) != nil || attrs["somark_enable_image_understanding"] != !changed || (attrs["somark_enable_text_cross_page"] == true) != changed || credential != map[bool]string{true: "private-rotated", false: legacy}[rotate] {
				t.Fatal("SQL readback mismatch")
			}
		}
	}
}
