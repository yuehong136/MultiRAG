package handler

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"path/filepath"
	"reflect"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/cli"
	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/service"
)

func TestRegisteredModelDimensionsAndDefaultsHTTPAndSQL(t *testing.T) {
	db, read, journal := modelIDScratchDB(t)
	if err := common.InitLogger("error", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	if err := db.AutoMigrate(&entity.Tenant{}, &entity.UserTenant{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatal(err)
	}
	active := "1"
	for _, tenant := range []string{"m-owner", "m-foreign", "m-disabled"} {
		status := active
		if tenant == "m-disabled" {
			status = "0"
		}
		for _, row := range []any{
			&entity.Tenant{ID: tenant, Status: &status},
			&entity.UserTenant{ID: tenant, UserID: tenant, TenantID: tenant, Role: "owner", Status: &active},
			&entity.TenantModelProvider{ID: tenant, TenantID: tenant, ProviderName: "vllm"},
		} {
			if err := db.Create(row).Error; err != nil {
				t.Fatal(err)
			}
		}
	}

	var embeddingCalls, rerankCalls atomic.Int32
	provider := modelIDHTTPServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/rerank" {
			var body struct {
				Model     string
				Query     string
				Documents []string
			}
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body.Model != "m-rerank" || body.Query != "q" || !reflect.DeepEqual(body.Documents, []string{"one"}) || r.Header.Get("Authorization") != "Bearer m-owned-key" {
				t.Error("registered rerank sent wrong model, payload or credentials")
				http.Error(w, "invalid request", 400)
				return
			}
			rerankCalls.Add(1)
			fmt.Fprint(w, `{"results":[{"index":0,"relevance_score":0.75}]}`)
			return
		}
		embeddingCalls.Add(1)
		var payload struct {
			Model      string   `json:"model"`
			Input      []string `json:"input"`
			Dimensions int      `json:"dimensions"`
		}
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil || r.URL.Path != "/v1/embeddings" ||
			r.Header.Get("Authorization") != "Bearer m-owned-key" || payload.Model != "m-embed" ||
			!reflect.DeepEqual(payload.Input, []string{"one"}) || payload.Dimensions != 2 {
			t.Errorf("unexpected provider request %s %#v %v", r.URL.Path, payload, err)
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		fmt.Fprint(w, `{"data":[{"index":0,"embedding":[0.2,0.8]}]}`)
	}), 0)
	for _, tenant := range []string{"m-owner", "m-foreign", "m-disabled"} {
		if err := db.Create(&entity.TenantModelInstance{
			ID: tenant, InstanceName: "primary", ProviderID: tenant, APIKey: "m-owned-key",
			Extra: fmt.Sprintf(`{"base_url":%q,"region":"default"}`, provider.URL+"/v1"),
		}).Error; err != nil {
			t.Fatal(err)
		}
	}
	pm, err := models.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	svc := service.NewModelProviderServiceWithCatalog(pm, nil)
	modelHandler := NewProviderHandler(nil, svc)
	tenantHandler := NewTenantHandler(service.NewTenantServiceWithModels(svc), nil)
	app := gin.New()
	app.Use(func(c *gin.Context) {
		user := c.GetHeader("X-Fixture-User")
		if user == "" && c.GetHeader("Authorization") == "Bearer m-owned-cli" {
			user = "m-owner"
		}
		if user != "" {
			c.Set("user", &entity.User{ID: user})
			c.Set("user_id", user)
		}
	})
	app.POST("/api/v1/providers/:provider_name/instances/:instance_name/models", modelHandler.AddModel)
	app.GET("/api/v1/providers/:provider_name/instances/:instance_name/models", modelHandler.ListInstanceModels)
	app.PATCH("/api/v1/providers/:provider_name/instances/:instance_name/models/*model_name", modelHandler.AlterModel)
	app.DELETE("/api/v1/providers/:provider_name/instances/:instance_name/models", modelHandler.DropInstanceModels)
	app.POST("/api/v1/rerank", modelHandler.RerankDocument)
	app.POST("/api/v1/embedding", modelHandler.EmbedText)
	app.PATCH("/api/v1/models/default", tenantHandler.SetModels)
	app.GET("/api/v1/models/default", tenantHandler.GetModels)
	api := modelIDHTTPServer(t, app, 0)
	addr, err := url.Parse(api.URL)
	if err != nil {
		t.Fatal(err)
	}
	client := cli.NewMultiRAGClient("user")
	client.HTTPClient.Host = addr.Hostname()
	client.HTTPClient.Port, err = strconv.Atoi(addr.Port())
	if err != nil {
		t.Fatal(err)
	}
	client.HTTPClient.APIKey = "m-owned-cli"
	cmd, err := cli.NewParser(`ADD MODEL 'm-embed m-limit m-chat' TO PROVIDER 'vllm' INSTANCE 'primary' EMBEDDING 4 2 4, EMBEDDING 3, CHAT TOKENS 15;`).Parse(false)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = client.ExecuteUserCommand(cmd); err != nil {
		t.Fatal(err)
	}
	ids := make(map[string]string)
	for _, item := range []struct{ name, dimensions string }{{"m-embed", "[2,4]"}, {"m-limit", "[]"}, {"m-chat", "null"}} {
		var id, dimensions string
		if err := read.QueryRow("SELECT id, extra::json -> 'dimensions' FROM tenant_model WHERE model_name=$1", item.name).Scan(&id, &dimensions); err != nil || !models.IsRegisteredModelID(id) || strings.ReplaceAll(dimensions, " ", "") != item.dimensions {
			t.Fatalf("invalid registered model %s: %s %s %v", item.name, id, dimensions, err)
		}
		ids[item.name] = id
	}
	request := func(method, path, user, body string, success bool) string {
		t.Helper()
		req, err := http.NewRequestWithContext(t.Context(), method, api.URL+path, strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("X-Fixture-User", user)
		resp, err := api.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		var payload struct {
			Code    *int
			Message string
			Data    json.RawMessage
		}
		if err := json.NewDecoder(resp.Body).Decode(&payload); err != nil || payload.Code == nil || (*payload.Code == 0) != success {
			t.Fatalf("%s %s %s: status=%d message=%s data=%s error=%v", method, path, body, resp.StatusCode, payload.Message, payload.Data, err)
		}
		return string(payload.Data)
	}
	instancePath := "/api/v1/providers/vllm/instances/primary/models"
	request(http.MethodPost, instancePath, "m-owner", `{"model_name":"m-rerank","model_type":"rerank","max_tokens":12}`, true)
	var rerankID string
	if err := read.QueryRow("SELECT id FROM tenant_model WHERE model_name='m-rerank'").Scan(&rerankID); err != nil || !models.IsRegisteredModelID(rerankID) {
		t.Fatal("rerank model ID missing", err)
	}
	request(http.MethodPost, "/api/v1/rerank", "m-owner", fmt.Sprintf(`{"model_id":%q,"query":"q","documents":["one"]}`, rerankID), true)
	if rerankCalls.Load() != 1 {
		t.Fatal("rerank did not reach the registered instance")
	}
	request(http.MethodPost, instancePath, "m-owner", `{"models":[{"model_name":"m-valid","model_type":"embedding","max_tokens":0,"max_dimension":4},{"model_name":"m-invalid","model_type":"embedding","max_tokens":0,"max_dimension":3,"dimensions":[4]}]}`, false)
	var modelType, selectorType string
	if err := read.QueryRow("SELECT pg_typeof(m.model_type)::text, pg_typeof(t.tenant_embd_id)::text FROM tenant_model m CROSS JOIN t_ai_tenants t WHERE m.id=$1 AND t.id='m-owner'", ids["m-embed"]).Scan(&modelType, &selectorType); err != nil || modelType != "integer" || selectorType != "character varying" {
		t.Fatalf("unexpected Go model schema: %q %q %v", modelType, selectorType, err)
	}
	var added int
	if err := read.QueryRow("SELECT count(*) FROM tenant_model WHERE model_name IN ('m-valid','m-invalid')").Scan(&added); err != nil || added != 0 {
		t.Fatalf("failed registration wrote %d rows, %v", added, err)
	}
	byName := `"model_name":"m-embed","provider_name":"vllm","instance_name":"primary"`
	byID := fmt.Sprintf(`"model_id":%q`, ids["m-embed"])
	for _, selector := range []string{byName, byID} {
		request(http.MethodPost, "/api/v1/embedding", "m-owner", `{`+selector+`,"texts":["one"],"dimension":2}`, true)
		for _, dimension := range []int{3, 6} {
			request(http.MethodPost, "/api/v1/embedding", "m-owner", fmt.Sprintf(`{%s,"texts":["one"],"dimension":%d}`, selector, dimension), false)
		}
	}
	request(http.MethodPost, "/api/v1/embedding", "m-foreign", `{`+byID+`,"texts":["one"],"dimension":2}`, false)
	if embeddingCalls.Load() != 2 {
		t.Fatalf("sent %d model requests, want 2", embeddingCalls.Load())
	}

	defaultPath := "/api/v1/models/default"
	assertDefault := func(want string) {
		t.Helper()
		var name string
		var registered *string
		if err := read.QueryRow("SELECT embd_id,tenant_embd_id FROM t_ai_tenants WHERE id='m-owner'").Scan(&name, &registered); err != nil || name != want {
			t.Fatalf("default readback = %q, %v", name, err)
		}
		if want == "" && registered != nil || want != "" && (registered == nil || *registered != ids["m-embed"]) {
			t.Fatal("registered default ID differs from selected row")
		}
	}
	// Single registrations may be unclassified until edited.
	{
		var pendingID string
		for _, payload := range []string{
			`{"model_name":"unclassified","max_tokens":0}`,
			`{"model_name":"unclassified-empty","model_type":[],"max_tokens":1024}`,
			`{"model_name":"unclassified-future","model_type":["future"," "],"max_tokens":0}`,
		} {
			data := request(http.MethodPost, instancePath, "m-owner", payload, true)
			var row struct {
				ID         string
				ModelTypes []string `json:"model_types"`
				Effective  string   `json:"effective_status"`
			}
			if json.Unmarshal([]byte(data), &row) != nil || !models.IsRegisteredModelID(row.ID) || row.ModelTypes == nil || len(row.ModelTypes) != 0 || row.Effective != "inactive" {
				t.Fatal("unclassified model was exposed", data)
			}
			if pendingID == "" {
				pendingID = row.ID
			}
			var count int
			if err := read.QueryRow("SELECT COUNT(*) FROM tenant_model WHERE id=$1 AND model_type=0 AND status='active'", row.ID).Scan(&count); err != nil || count != 1 {
				t.Fatal("model not persisted", err)
			}
		}
		list := request(http.MethodGet, instancePath, "m-owner", "", true)
		if !strings.Contains(list, pendingID) || !strings.Contains(list, ids["m-embed"]) {
			t.Fatal("missing management row", list)
		}
		request(http.MethodPatch, defaultPath, "m-owner", fmt.Sprintf(`{"model_id":%q,"model_type":"embedding"}`, pendingID), false)
		request(http.MethodPost, "/api/v1/embedding", "m-owner", fmt.Sprintf(`{"model_id":%q,"texts":["one"],"dimension":2}`, pendingID), false)
		if embeddingCalls.Load() != 2 {
			t.Fatal("unclassified registration reached provider")
		}
		corrected := fmt.Sprintf(`{"model_id":%q,"model_type":["chat"],"max_tokens":128}`, pendingID)
		request(http.MethodPatch, instancePath+"/unclassified", "m-foreign", corrected, false)
		request(http.MethodPatch, instancePath+"/unclassified", "m-owner", `{"model_type":["unknown"]}`, false)
		data := request(http.MethodPatch, instancePath+"/unclassified", "m-owner", corrected, true)
		if !strings.Contains(data, pendingID) || !strings.Contains(data, `"effective_status":"active"`) {
			t.Fatal("type correction did not reactivate the row", data)
		}
		mixed := request(http.MethodPost, instancePath, "m-owner", `{"model_name":"mixed","model_type":["chat","","future","embedding"],"max_tokens":1}`, true)
		if !strings.Contains(mixed, `"model_types":["chat","embedding"]`) {
			t.Fatal("partial types lost", mixed)
		}
		for _, payload := range []string{
			`{"model_name":"bad","model_type":["chat",null],"max_tokens":0}`,
			`{"model_name":"bad","model_type":["chat","chat"],"max_tokens":0}`,
			`{"model_name":"bad","model_type":[42],"max_tokens":0}`,
			`{"model_name":"bad","model_type":null,"max_tokens":0}`,
			`{"model_name":"bad","model_type":["future"],"thinking":true,"max_tokens":0}`,
			`{"model_name":"bad","model_type":[],"max_tokens":-1}`,
			`{"models":[{"model_name":"would-write","model_type":"chat","max_tokens":3},{"model_name":"bad","model_type":["future"],"max_tokens":0}]}`,
			`{"models":[{"model_name":"bad","model_type":[],"max_tokens":0}]}`,
		} {
			request(http.MethodPost, instancePath, "m-owner", payload, false)
		}
		var count int
		if err := read.QueryRow("SELECT COUNT(*) FROM tenant_model WHERE model_name IN ('bad','would-write')").Scan(&count); err != nil || count != 0 {
			t.Fatal("invalid write committed", err)
		}
		for _, typ := range []string{"chat", "ocr"} {
			id := pendingID
			if typ == "ocr" {
				request(http.MethodPost, instancePath, "m-owner", `{"model_name":"m-ocr","model_type":["ocr"],"max_tokens":0}`, true)
				if err := read.QueryRow("SELECT id FROM tenant_model WHERE model_name='m-ocr'").Scan(&id); err != nil {
					t.Fatal(err)
				}
			}
			request(http.MethodPatch, defaultPath, "m-owner", fmt.Sprintf(`{"model_id":%q,"model_type":%q}`, id, typ), true)
			if !strings.Contains(request(http.MethodGet, defaultPath, "m-owner", "", true), id) {
				t.Fatal("missing default", typ)
			}
			request(http.MethodPatch, defaultPath, "m-owner", fmt.Sprintf(`{"model_id":"","model_type":%q}`, typ), true)
			if strings.Contains(request(http.MethodGet, defaultPath, "m-owner", "", true), id) {
				t.Fatal("default still visible", typ)
			}
			if err := read.QueryRow("SELECT COUNT(*) FROM tenant_model WHERE id=$1 AND model_type>0 AND status='active'", id).Scan(&count); err != nil || count != 1 {
				t.Fatal("clearing removed registration", err)
			}
			assertDefault("")
		}
	}
	request(http.MethodPatch, defaultPath, "m-owner", `{`+byID+`,"model_type":"embedding"}`, true)
	if !strings.Contains(request(http.MethodGet, defaultPath, "m-owner", "", true), `"model_name":"m-embed"`) {
		t.Fatal("default model missing from GET")
	}
	const expectedDefault = "m-embed@primary@vllm"
	assertDefault(expectedDefault)
	for _, test := range []struct{ user, body string }{
		{"m-owner", `{"model_id":"00000000000000000000000000000000","model_type":"embedding"}`},
		{"m-foreign", `{` + byID + `,"model_type":"embedding"}`},
		{"m-disabled", `{` + byID + `,"model_type":"embedding"}`},
		{"m-owner", `{` + byID + `,"model_name":"m-limit","model_type":"embedding"}`},
		{"m-owner", fmt.Sprintf(`{"model_id":%q,"model_type":"embedding"}`, ids["m-chat"])},
	} {
		request(http.MethodPatch, defaultPath, test.user, test.body, false)
		assertDefault(expectedDefault)
	}
	// The default consumer and status endpoint must agree on the very same registered ID.
	request(http.MethodPatch, instancePath+"/", "m-owner", `{`+byID+`,"status":"inactive"}`, true)
	request(http.MethodPatch, defaultPath, "m-owner", `{`+byID+`,"model_type":"embedding"}`, false)
	request(http.MethodPost, "/api/v1/embedding", "m-owner", `{`+byID+`,"texts":["one"],"dimension":2}`, false)
	assertDefault(expectedDefault)
	if embeddingCalls.Load() != 2 {
		t.Fatal("disabled model ID reached provider")
	}
	for _, action := range []string{"ENABLE", "DISABLE", "ENABLE"} {
		cmd, err := cli.NewParser(action + " MODEL 'm-embed' FROM 'vllm' 'primary';").Parse(false)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := client.ExecuteUserCommand(cmd); err != nil {
			t.Fatal(err)
		}
		want := "active"
		if action == "DISABLE" {
			want = "inactive"
		}
		var status string
		if err := read.QueryRow("SELECT status FROM tenant_model WHERE id=$1", ids["m-embed"]).Scan(&status); err != nil || status != want {
			t.Fatalf("%s readback %q: %v", action, status, err)
		}
	}
	request(http.MethodPatch, defaultPath, "m-owner", `{`+byID+`,"model_type":"embedding"}`, true)
	request(http.MethodPost, "/api/v1/embedding", "m-owner", `{`+byID+`,"texts":["one"],"dimension":2}`, true)
	assertDefault(expectedDefault)
	request(http.MethodDelete, instancePath, "m-owner", fmt.Sprintf(`{"model_ids":[%q],"models":["missing"]}`, ids["m-chat"]), false)
	request(http.MethodDelete, instancePath, "m-foreign", fmt.Sprintf(`{"model_ids":[%q]}`, ids["m-chat"]), false)
	request(http.MethodDelete, instancePath, "m-owner", fmt.Sprintf(`{"model_ids":[%q]}`, ids["m-chat"]), true)
	var remaining int
	if err := read.QueryRow("SELECT count(*) FROM tenant_model WHERE id=$1", ids["m-chat"]).Scan(&remaining); err != nil || remaining != 0 {
		t.Fatalf("deleted ID count %d: %v", remaining, err)
	}
	if err := db.Model(&entity.TenantModelInstance{}).Where("id = ?", "m-owner").Update("status", "inactive").Error; err != nil {
		t.Fatal(err)
	}
	request(http.MethodPatch, defaultPath, "m-owner", `{`+byID+`,"model_type":"embedding"}`, false)
	assertDefault(expectedDefault)
	var foreignDefault, disabledDefault string
	if err := read.QueryRow("SELECT f.embd_id, d.embd_id FROM t_ai_tenants f CROSS JOIN t_ai_tenants d WHERE f.id='m-foreign' AND d.id='m-disabled'").Scan(&foreignDefault, &disabledDefault); err != nil || foreignDefault != "" || disabledDefault != "" {
		t.Fatalf("unauthorized defaults changed: %q %q %v", foreignDefault, disabledDefault, err)
	}
	request(http.MethodPatch, defaultPath, "m-owner", `{"model_id":"","model_type":"embedding"}`, true)
	assertDefault("")
	journal.Event("registered-model-readback", map[string]any{"embedding_calls": embeddingCalls.Load(), "failed_writes": added, "tenant_defaults_cleared": true})
}
