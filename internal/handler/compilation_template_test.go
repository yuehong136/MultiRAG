package handler

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/testsupport/scratch"
)

const templateModelID = "0123456789abcdef0123456789abcdef"

func templateScratch(t *testing.T) (*scratch.Services, *gin.Engine) {
	t.Helper()
	f := scratch.New(t)
	previous := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = previous })
	if err := f.DB.AutoMigrate(&entity.Tenant{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}, &entity.CompilationTemplateGroup{}); err != nil {
		t.Fatal(err)
	}
	model := templateModelID
	for _, row := range []any{
		&entity.Tenant{ID: "tenant", TenantLLMID: &model}, &entity.Tenant{ID: "other"},
		&entity.TenantModelProvider{ID: "p", TenantID: "tenant", ProviderName: "OpenAI"},
		&entity.TenantModelInstance{ID: "i", ProviderID: "p", InstanceName: "local", APIKey: "must-remain-private", Status: "active"},
		&entity.TenantModel{ID: model, ProviderID: "p", InstanceID: "i", ModelName: "controlled", ModelType: int(entity.ModelTypeChat), Status: "active"},
	} {
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	for _, query := range []string{
		"CREATE TABLE t_ai_knowledgebases(id text primary key,tenant_id text,status text,parser_config jsonb)",
		"CREATE TABLE t_ai_documents(id text primary key,kb_id text,status text,parser_config jsonb)",
	} {
		if err := f.DB.Exec(query).Error; err != nil {
			t.Fatal(err)
		}
	}
	r := gin.New()
	api := r.Group("/api/v1", func(c *gin.Context) {
		if user := c.GetHeader("Test-Principal"); user != "" {
			c.Set("user", &entity.User{ID: user})
		}
	})
	RegisterCompilationTemplateRoutes(api)
	return f, r
}

func compilationRequest(r http.Handler, user, method, path, body string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(method, "/api/v1"+path, strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Test-Principal", user)
	w := httptest.NewRecorder()
	r.ServeHTTP(w, req)
	return w
}

func compilationResult(t *testing.T, r http.Handler, user, method, path, body string, status int) any {
	t.Helper()
	out := compilationRequest(r, user, method, path, body)
	if out.Code != status || out.Header().Get("Cache-Control") != "private, no-store" || strings.Contains(out.Body.String(), "must-remain-private") {
		t.Fatalf("%s %s status %d wanted %d", method, path, out.Code, status)
	}
	if method == "HEAD" {
		if out.Body.Len() != 0 {
			t.Fatal("HEAD body")
		}
		return nil
	}
	var result struct {
		Code int `json:"code"`
		Data any `json:"data"`
	}
	if err := json.Unmarshal(out.Body.Bytes(), &result); err != nil || (result.Code == 0) != (status == 200) {
		t.Fatal("unexpected response", out.Code, err)
	}
	return result.Data
}

func TestCompilationCatalogScratch(t *testing.T) {
	f, r := templateScratch(t)
	const base = "/compilation-templates/"
	for _, name := range []string{"builtins", "wiki-presets"} {
		compilationResult(t, r, "", "GET", base+name, "", 401)
	}
	for _, who := range []string{"tenant", "other"} {
		data := compilationResult(t, r, who, "GET", base+"builtins", "", 200).([]any)
		var names []string
		for _, item := range data {
			tpl := item.(map[string]any)
			names = append(names, tpl["display_name"].(string))
			cfg := tpl["config"].(map[string]any)
			expected := templateModelID
			if who == "other" {
				expected = ""
			}
			if cfg["llm_id"] != expected || tpl["kind"] != tpl["id"] {
				t.Fatal("catalog scope or identity", tpl["id"])
			}
		}
		if len(data) != 8 || !slices.IsSorted(names) {
			t.Fatal("catalog order", names)
		}
	}
	presets := compilationResult(t, r, "tenant", "GET", base+"wiki-presets", "", 200).([]any)
	if len(presets) != 6 {
		t.Fatal("missing writing guides")
	}
	for _, raw := range presets {
		p := raw.(map[string]any)
		if len(p) != 4 || p["topic"] == "" || p["instruction"] == "" || p["example"] == "" {
			t.Fatal("unexpected preset fields", p["id"])
		}
	}
	var count int
	if err := f.Read.QueryRow("SELECT COUNT(*) FROM t_ai_compilation_template_groups").Scan(&count); err != nil || count != 0 {
		t.Fatal("catalog mutated groups")
	}
}
