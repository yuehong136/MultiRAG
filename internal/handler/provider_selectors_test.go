package handler

import (
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/service"
)

// Use the same ID-based instance selectors and escaped model name as the Web
// editor. A second SQL connection sees only committed lifecycle changes.
func TestProviderSelectorLifecycle(t *testing.T) {
	db, read, _ := modelIDScratchDB(t)
	if err := common.Init("error", common.FileOutput{}); err != nil {
		t.Fatal(err)
	}
	if err := db.AutoMigrate(&entity.Tenant{}, &entity.UserTenant{}, &entity.TenantLLM{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatal(err)
	}
	active := "1"
	for _, user := range []string{"owner", "other"} {
		for _, row := range []any{
			&entity.Tenant{ID: user, Status: &active},
			&entity.UserTenant{ID: user, TenantID: user, UserID: user, Role: "owner", Status: &active},
			&entity.TenantModelProvider{ID: "p-" + user, TenantID: user, ProviderName: "OpenAI"},
		} {
			if err := db.Create(row).Error; err != nil {
				t.Fatal(err)
			}
		}
	}
	low, high := 0, 900
	catalog := &models.ProviderManager{Providers: []models.Provider{{Name: "OpenAI", Rank: 5, Models: []*models.Model{
		{Name: "catalog-only", ModelTypes: []string{"chat"}},
		{Name: "A", ModelTypes: []string{"chat"}, Rank: &low},
		{Name: "Z", ModelTypes: []string{"chat"}, Rank: &high, Tools: &models.ModelTools{Support: true}},
	}}, {Name: "Zulu", Rank: 10}}}
	h := NewProviderHandler(nil, service.NewModelProviderServiceWithCatalog(catalog, nil))
	app := gin.New()
	app.Use(func(c *gin.Context) {
		actor := c.GetHeader("Actor")
		c.Set("user", &entity.User{ID: actor})
		c.Set("user_id", actor)
		c.Next()
	})
	const base = "/providers/:provider_name/instances"
	app.POST(base, h.CreateProviderInstance)
	app.GET(base, h.ListProviderInstances)
	app.DELETE(base, h.DropProviderInstance)
	app.GET(base+"/:instance_name", h.ShowProviderInstance)
	app.PUT(base+"/:instance_name", h.AlterProviderInstance)
	app.POST(base+"/:instance_name/models", h.AddModel)
	app.GET(base+"/:instance_name/models", h.ListInstanceModels)
	app.PATCH(base+"/:instance_name/models/*model_name", h.AlterModel)
	app.DELETE(base+"/:instance_name/models", h.DropInstanceModels)
	app.GET("/models", h.ListTenantModels)
	request := func(actor, method, path, body string, ok bool) any {
		t.Helper()
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		req.Header.Set("Actor", actor)
		w := httptest.NewRecorder()
		app.ServeHTTP(w, req)
		var result struct {
			Code *common.ErrorCode
			Data any
		}
		if strings.Contains(w.Body.String(), "fixture-key") || strings.Contains(w.Body.String(), "private-field") {
			t.Fatalf("%s %s leaked private metadata", method, path)
		}
		if err := json.Unmarshal(w.Body.Bytes(), &result); err != nil || result.Code == nil || (*result.Code == common.CodeSuccess) != ok {
			t.Fatalf("%s %s: %d %s", method, path, w.Code, w.Body)
		}
		return result.Data
	}
	const path = "/providers/p-owner/instances"
	request("other", "POST", path, `{"instance_name":"origin"}`, false)
	defaults := request("owner", "POST", path, `{"instance_name":"all","api_key":"fixture-key"}`, true).(map[string]any)
	registered := request("owner", "GET", path+"/"+defaults["id"].(string)+"/models", "", true).([]any)
	if len(registered) != 3 {
		t.Fatal(registered)
	}
	first := registered[0].(map[string]any)
	if first["name"] != "Z" || first["max_tokens"] != float64(0) || first["verify"] != "unknown" || first["is_tools"] != true || !models.IsRegisteredModelID(first["id"].(string)) {
		t.Fatal(first)
	}
	request("owner", "DELETE", path, `{"instances":["all"]}`, true)
	instance := request("owner", "POST", path, `{"instance_name":"origin","api_key":"fixture-key","model_info":[]}`, true).(map[string]any)
	id := instance["id"].(string)
	if instance["provider_name"] != "OpenAI" || instance["has_api_key"] != true || id == "" {
		t.Fatal(instance)
	}
	// An instance whose name equals another instance's ID must never win that ID lookup.
	collision := request("owner", "POST", path, fmt.Sprintf(`{"instance_name":%q}`, id), true).(map[string]any)
	request("owner", "PUT", path+"/"+id, `{"instance_name":"saved"}`, true)
	request("other", "GET", path+"/"+id, "", false)
	for _, url := range []string{path + "/" + id, "/providers/openai/instances/saved"} {
		row := request("owner", "GET", url, "", true).(map[string]any)
		if row["id"] != id || row["instance_name"] != "saved" || row["has_api_key"] != true {
			t.Fatal(row)
		}
	}
	modelsPath := path + "/" + id + "/models"
	const declaration = `{"model_name":"web/model","model_type":["chat","image2text"],"max_tokens":1024,"extra":{"is_tools":true}}`
	request("other", "POST", modelsPath, declaration, false)
	request("owner", "POST", modelsPath, `{"model_name":"bad","model_type":["chat"],"max_tokens":1,"extra":{"verify":"success"}}`, false)
	model := request("owner", "POST", modelsPath, declaration, true).(map[string]any)
	mid := model["model_id"].(string)
	if !models.IsRegisteredModelID(mid) || model["is_tools"] != true || model["instance_id"] != id || len(model["model_types"].([]any)) != 2 {
		t.Fatal(model)
	}
	// Keep server-only metadata on disk and invalidate a verification result
	// when the declared capabilities change.
	if err := db.Model(&entity.TenantModel{}).Where("id=?", mid).Update("extra", `{"max_tokens":1024,"verify":"success","is_tools":true,"opaque":"private-field"}`).Error; err != nil {
		t.Fatal(err)
	}
	patch := fmt.Sprintf(`{"model_id":%q,"model_type":["embedding"],"max_tokens":0,"extra":{"is_tools":false}}`, mid)
	encoded := modelsPath + "/web%2Fmodel"
	request("other", "PATCH", encoded, patch, false)
	request("owner", "PATCH", modelsPath+"/wrong", patch, false)
	request("owner", "PATCH", encoded, fmt.Sprintf(`{"model_id":%q}`, mid), false)
	request("owner", "PATCH", encoded, `{"extra":{"verify":"success"}}`, false)
	for _, row := range []any{
		&entity.TenantModelProvider{ID: "priority", TenantID: "owner", ProviderName: "Zulu"},
		&entity.TenantModelInstance{ID: "other-provider", ProviderID: "priority", InstanceName: "saved", Status: "active"},
		&entity.TenantModel{ID: strings.Repeat("b", 32), ProviderID: "priority", InstanceID: "other-provider", ModelName: "Q", ModelType: int(entity.ModelTypeChat), Status: "active"},
	} {
		if err := db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	for _, name := range []string{"Z", "A"} {
		request("owner", "PATCH", modelsPath+"/"+name, `{"status":"active"}`, true)
	}
	request("owner", "GET", "/models?model_type=chat&type=embedding", "", false)
	rows := request("owner", "GET", "/models?model_type=chat", "", true).([]any)
	if len(rows) != 4 {
		t.Fatalf("only registered models allowed: %v", rows)
	}
	for i, name := range []string{"Q", "Z", "web/model", "A"} {
		if row := rows[i].(map[string]any); row["name"] != name || (name == "A" && row["rank"] != float64(0)) {
			t.Fatal(rows)
		}
	}
	if err := db.Model(&entity.Tenant{}).Where("id=?", "owner").Update("tenant_llm_id", mid).Error; err != nil {
		t.Fatal(err)
	}
	request("owner", "PATCH", encoded, patch, false)
	request("owner", "DELETE", modelsPath, `{"model_name":["web/model"]}`, false)
	request("owner", "DELETE", path, `{"instances":["saved"]}`, false)
	if err := db.Model(&entity.Tenant{}).Where("id=?", "owner").Update("tenant_llm_id", nil).Error; err != nil {
		t.Fatal(err)
	}
	updated := request("owner", "PATCH", encoded, patch, true).(map[string]any)
	if updated["id"] != mid || updated["is_tools"] != false || updated["max_tokens"] != float64(0) || updated["extra"].(map[string]any)["verify"] != "unknown" {
		t.Fatal(updated)
	}
	rows = request("owner", "GET", modelsPath, "", true).([]any)
	if len(rows) != 3 {
		t.Fatal(rows)
	}
	rows = request("owner", "GET", "/models?model_type=embedding", "", true).([]any)
	if len(rows) != 1 || rows[0].(map[string]any)["id"] != mid {
		t.Fatal(rows)
	}
	var count int
	if err := read.QueryRow(`SELECT COUNT(*) FROM tenant_model WHERE id=$1 AND model_type=$2 AND extra::json->>'opaque'='private-field' AND extra::json->>'verify'='unknown' AND extra::json->>'max_tokens'='0'`, mid, int(entity.ModelTypeEmbedding)).Scan(&count); err != nil || count != 1 {
		t.Fatal(count, err)
	}
	request("owner", "DELETE", modelsPath, `{"model_name":["web/model"],"models":["A"]}`, false)
	request("owner", "DELETE", modelsPath, `{"model_name":["web/model"]}`, true)
	request("owner", "DELETE", path, `{"instances":["saved","missing"]}`, false)
	request("owner", "DELETE", path, fmt.Sprintf(`{"instances":[%q,"saved"]}`, id), true)
	if err := read.QueryRow(`SELECT count(*) FROM tenant_model_instance WHERE provider_id='p-owner' AND id=$1 AND instance_name=$2`, collision["id"], id).Scan(&count); err != nil || count != 1 {
		t.Fatal(count, err)
	}
	if err := read.QueryRow(`SELECT count(*) FROM tenant_model WHERE provider_id='p-owner'`).Scan(&count); err != nil || count != 0 {
		t.Fatal(count, err)
	}
}
