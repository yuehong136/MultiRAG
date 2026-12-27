package handler

import (
	"encoding/json"
	"errors"
	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/service"
	"multirag/internal/testsupport/scratch"
	"net/http/httptest"
	"strings"
	"testing"
)

type inventoryProbe struct {
	models.ModelDriver
	calls int
}

func (p *inventoryProbe) CreateModelDriver(string, map[string]string, models.URLSuffix) (models.ModelDriver, error) {
	return p, nil
}
func (p *inventoryProbe) CheckConnection(api *models.APIConfig) error {
	p.calls++
	if *api.APIKey != "private-key" {
		return errors.New("unexpected key")
	}
	return nil
}

func TestInstanceInventoryScratch(t *testing.T) {
	f := scratch.New(t)
	old := dao.DB
	dao.DB = f.DB
	t.Cleanup(func() { dao.DB = old })
	if err := common.Init("error", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	if err := f.DB.AutoMigrate(&entity.Tenant{}, &entity.UserTenant{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatal(err)
	}
	active := "1"
	for _, row := range []any{&entity.Tenant{ID: "owner", Status: &active}, &entity.UserTenant{ID: "owner", TenantID: "owner", UserID: "owner", Role: "owner", Status: &active}, &entity.TenantModelProvider{ID: "provider", TenantID: "owner", ProviderName: "OpenAI"}} {
		if err := f.DB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	probe := &inventoryProbe{}
	svc := service.NewModelProviderServiceWithCatalog(&models.ProviderManager{Providers: []models.Provider{{Name: "OpenAI", URL: map[string]string{"default": "https://example.invalid"}}}}, probe)
	h := NewProviderHandler(nil, svc)
	app := gin.New()
	app.Use(func(c *gin.Context) { c.Set("user", &entity.User{ID: c.GetHeader("Actor")}); c.Next() })
	const base = "/providers/:provider_name/instances"
	app.POST(base, h.CreateProviderInstance)
	app.PUT(base+"/:instance_name", h.AlterProviderInstance)
	call := func(actor, selector, body string, ok bool) {
		t.Helper()
		method := "POST"
		if selector != "" {
			method = "PUT"
		}
		req := httptest.NewRequest(method, "/providers/OpenAI/instances"+selector, strings.NewReader(body))
		req.Header.Set("Actor", actor)
		w := httptest.NewRecorder()
		app.ServeHTTP(w, req)
		var response struct {
			Code common.ErrorCode `json:"code"`
		}
		if json.Unmarshal(w.Body.Bytes(), &response) != nil || (response.Code == common.CodeSuccess) != ok || strings.Contains(w.Body.String(), "private-key") {
			t.Fatalf("unexpected result %d %s", w.Code, w.Body)
		}
	}
	call("owner", "", `{"instance_name":"draft"}`, true)
	var instance entity.TenantModelInstance
	if err := f.DB.Take(&instance).Error; err != nil || instance.Status != "inactive" {
		t.Fatal("draft was active or missing", err)
	}
	rows, _, err := svc.ListProvidersOfTenant("owner")
	if err != nil || len(rows) != 1 || rows[0]["has_instance"] != true {
		t.Fatal("draft presence", err)
	}
	const inventory = `"model_info":[{"model_name":"dual","model_type":["vision","asr"],"max_tokens":20,"extra":{"thinking":true}},{"model_name":"retire","model_type":["tts"],"max_tokens":0}]`
	call("foreign", "/"+instance.ID, `{"api_key":"private-key",`+inventory+"}", false)
	call("owner", "/"+instance.ID, `{"api_key":"private-key",`+inventory+"}", true)
	if probe.calls != 1 {
		t.Fatal("verification was not owner scoped")
	}
	var id string
	if err := f.Read.QueryRow("SELECT id FROM tenant_model WHERE model_name='dual' AND model_type=12").Scan(&id); err != nil {
		t.Fatal(err)
	}
	call("owner", "/draft", `{"api_key":"","instance_name":"saved","verify":false,"model_info":[{"model_name":"dual","model_type":["speech2text","image2text"],"max_tokens":30}]}`, true)
	call("owner", "/saved", `{"api_key":"reject",`+inventory+"}", false)
	call("owner", "/saved", `{"model_info":[{"model_name":"duplicate","model_type":["image2text","vision"],"max_tokens":1}]}`, false)
	if err := f.DB.Model(&entity.Tenant{}).Where("id=?", "owner").Update("tenant_asr_id", id).Error; err != nil {
		t.Fatal(err)
	}
	call("owner", "/saved", `{"instance_name":"danger","model_info":[]}`, false)
	if _, err := svc.DeleteModelProvider("owner", "OpenAI"); err == nil {
		t.Fatal("deleted a default model")
	}
	var count int
	if err := f.Read.QueryRow("SELECT COUNT(*) FROM tenant_model").Scan(&count); err != nil || count != 1 {
		t.Fatal("replacement inventory", err)
	}
	if err := f.Read.QueryRow("SELECT COUNT(*) FROM tenant_model m JOIN tenant_model_instance i ON m.instance_id=i.id WHERE m.id=$1 AND i.api_key=$2 AND i.instance_name='saved' AND (m.extra::json->>'max_tokens')='30'", id, "private-key").Scan(&count); err != nil || count != 1 {
		t.Fatal("identity or credential lost", err)
	}
	if err := f.DB.Model(&entity.Tenant{}).Where("id=?", "owner").Update("tenant_asr_id", nil).Error; err != nil {
		t.Fatal(err)
	}
	if _, err := svc.DeleteModelProvider("owner", "OpenAI"); err != nil {
		t.Fatal(err)
	}
	if err := f.Read.QueryRow("SELECT (SELECT COUNT(*) FROM tenant_model) + (SELECT COUNT(*) FROM tenant_model_instance) + (SELECT COUNT(*) FROM tenant_model_provider)").Scan(&count); err != nil || count != 0 {
		t.Fatal("provider cascade", err)
	}
}
