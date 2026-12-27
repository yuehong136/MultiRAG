//go:build cgo && pdf_native

package component

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"strings"
	"sync/atomic"
	"testing"

	"gorm.io/driver/postgres"
	"gorm.io/gorm"
	"gorm.io/gorm/logger"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/ingestion/component/schema"
	"multirag/internal/parser/testpdf"
	"multirag/internal/service"
)

func pdfBindingDB(t *testing.T) *gorm.DB {
	t.Helper()
	dsn := os.Getenv("MULTIRAG_GO_PDF_DSN")
	if dsn == "" {
		return withFileComponentTestDB(t)
	}
	u, err := url.Parse(dsn)
	if err != nil || !strings.HasPrefix(u.Path, "/multirag_test_") || u.Hostname() != "127.0.0.1" {
		t.Fatal("requires owned scratch PDF database")
	}
	db, err := gorm.Open(postgres.Open(dsn), &gorm.Config{Logger: logger.Default.LogMode(logger.Silent)})
	if err != nil {
		t.Fatal("connect PDF database")
	}
	pool, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	old := dao.DB
	dao.DB = db
	t.Cleanup(func() {
		dao.DB = old
		if err := pool.Close(); err != nil {
			t.Error(err)
		}
	})
	if err := db.AutoMigrate(&entity.Document{}, &entity.File{}, &entity.File2Document{}); err != nil {
		t.Fatal(err)
	}
	return db
}

func TestDispatch_PDFVisionRegisteredBinding(t *testing.T) {
	db := pdfBindingDB(t)
	st := withMemoryStorage(t)
	if err := db.AutoMigrate(&entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatal(err)
	}
	for _, sql := range []string{
		"CREATE TABLE t_ai_knowledgebases(id text, tenant_id text, permission text, created_by text, status text)",
		"INSERT INTO t_ai_knowledgebases VALUES('kb','tenant','team','owner','1')",
		"CREATE TABLE t_ai_tenants(id text,status text)",
		"INSERT INTO t_ai_tenants VALUES('tenant','1'),('other','1')",
		"CREATE TABLE t_ai_user_tenants(tenant_id text,user_id text,status text,role text)",
		"INSERT INTO t_ai_user_tenants VALUES('tenant','reader','1','normal')",
	} {
		if e := db.Exec(sql).Error; e != nil {
			t.Fatal(e)
		}
	}
	var calls atomic.Int32
	names := []string{"vision@q8_0", "vision@a@b"}
	fixture := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := int(calls.Add(1)) - 1
		var request struct {
			Model    string
			Messages json.RawMessage
		}
		if err := json.NewDecoder(r.Body).Decode(&request); err != nil {
			t.Error(err)
		}
		if r.Header.Get("Authorization") != "Bearer fixture" || n >= len(names) || request.Model != names[n] || !strings.Contains(string(request.Messages), "data:image/png;base64,") {
			t.Errorf("wrong binding or page: %q", request.Model)
		}
		fmt.Fprint(w, `{"choices":[{"message":{"content":"Bound page"}}]}`)
	}))
	defer fixture.Close()
	name, location, status := "input.pdf", "saved", "1"
	doc := &entity.Document{ID: "doc", KbID: "kb", Name: &name, Location: &location, Status: &status, ParserConfig: entity.JSONMap{}}
	if err := st.Put("kb", location, testpdf.Build("Authorized page")); err != nil {
		t.Fatal(err)
	}
	for _, row := range []any{
		doc,
		&entity.TenantModelProvider{ID: "provider", TenantID: "tenant", ProviderName: "Mistral"},
		&entity.TenantModelInstance{ID: "instance", ProviderID: "provider", InstanceName: "primary", APIKey: "fixture", Status: "active", Extra: fmt.Sprintf(`{"region":"default","base_url":"%s/v1/"}`, fixture.URL)},
	} {
		if err := db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	ctx := WithTaskDocument(t.Context(), "reader", "kb", "doc", nil)
	ctx = WithPDFVisionModelResolver(ctx, service.ResolveIngestionPDFModel)
	c := &ParserComponent{Param: schema.ParserParam{}.Defaults(), Setups: defaultSetups()}
	invoke := func(id string) (map[string]any, error) {
		c.Setups["pdf"]["parse_method"] = "model:" + id
		return c.Invoke(ctx, map[string]any{"doc_id": "doc", "name": "input.pdf", "tenant_id": "other", "file_type": "pdf"})
	}
	for i, name := range names {
		id := fmt.Sprintf("%032x", i+1)
		row := &entity.TenantModel{ID: id, ProviderID: "provider", InstanceID: "instance", ModelName: name, ModelType: int(entity.ModelTypeImage2Text), Status: "active", Extra: `{"max_tokens":100,"model_types":["image2text"]}`}
		if err := db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
		out, err := invoke(id)
		if err != nil {
			t.Fatal(err)
		}
		items := out["json"].([]map[string]any)
		if len(items) != 1 || items[0]["text"] != "Bound page" || items[0]["page_number"] != 1 {
			t.Fatal("missing page or coordinates")
		}
	}
	for _, sql := range []string{
		"UPDATE tenant_model SET model_type='chat',extra='{}'",
		"UPDATE tenant_model SET model_type='image2text',status='inactive'",
		"UPDATE tenant_model SET status='active'",
		"UPDATE t_ai_user_tenants SET status='0'",
	} {
		if err := db.Exec(sql).Error; err != nil {
			t.Fatal(err)
		}
		if strings.HasPrefix(sql, "UPDATE t_ai_user_tenants") {
			if err := db.Model(&entity.TenantModelProvider{}).Where("id=?", "provider").Update("tenant_id", "tenant").Error; err != nil {
				t.Fatal(err)
			}
		}
		if sql == "UPDATE tenant_model SET status='active'" {
			if err := db.Model(&entity.TenantModelProvider{}).Where("id=?", "provider").Update("tenant_id", "other").Error; err != nil {
				t.Fatal(err)
			}
		}
		if out, err := invoke(fmt.Sprintf("%032x", 1)); err == nil || out != nil || int(calls.Load()) != len(names) {
			t.Fatal("unauthorized document or model accepted", sql)
		}
	}
}
