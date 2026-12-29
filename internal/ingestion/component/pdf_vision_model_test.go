//go:build cgo && pdf_native

package component

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync/atomic"
	"testing"

	"gorm.io/gorm"

	"multirag/internal/entity"
	"multirag/internal/ingestion/component/schema"
	"multirag/internal/parser/testpdf"
	"multirag/internal/service"
)

func TestDispatch_PDFVisionRegisteredBinding(t *testing.T) {
	db := documentComponentDB(t, os.Getenv("MULTIRAG_GO_PDF_DSN"))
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
	if err := st.Put(t.Context(), "kb", location, testpdf.Build("Authorized page")); err != nil {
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
	ctx = WithPDFOCRModelResolver(ctx, service.ResolveIngestionPDFOCR)
	ctx = WithMistralOCRResolver(ctx, service.ResolveIngestionMistralOCR)
	c := &ParserComponent{Param: schema.ParserParam{}.Defaults(), Setups: defaultSetups()}
	invoke := func(id string) (map[string]any, error) {
		c.Setups["pdf"]["parse_method"] = "model:" + id
		return c.Invoke(ctx, db, map[string]any{"doc_id": "doc", "name": "input.pdf", "tenant_id": "other", "file_type": "pdf"})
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
	checkRegisteredOCR(t, db, ctx)
	// Set every guard independently. A text value in the integer model_type
	// column fails before authorization on PostgreSQL and can hide a broken
	// ownership or membership check behind a scan error on SQLite.
	id := fmt.Sprintf("%032x", 1)
	for _, tc := range []struct {
		name                               string
		capability                         entity.ModelType
		status, providerTenant, membership string
	}{
		{"wrong capability", entity.ModelTypeChat, "active", "tenant", "1"},
		{"inactive model", entity.ModelTypeImage2Text, "inactive", "tenant", "1"},
		{"foreign provider", entity.ModelTypeImage2Text, "active", "other", "1"},
		{"revoked membership", entity.ModelTypeImage2Text, "active", "tenant", "0"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			extra := `{"max_tokens":100,"model_types":["image2text"]}`
			if tc.capability == entity.ModelTypeChat {
				extra = `{"max_tokens":100,"model_types":["chat"]}`
			}
			for _, update := range []*gorm.DB{
				db.Exec("UPDATE tenant_model SET model_type=?, extra=?, status=? WHERE id=?", int(tc.capability), extra, tc.status, id),
				db.Exec("UPDATE tenant_model_provider SET tenant_id=? WHERE id=?", tc.providerTenant, "provider"),
				db.Exec("UPDATE t_ai_user_tenants SET status=? WHERE user_id=?", tc.membership, "reader"),
			} {
				if update.Error != nil || update.RowsAffected != 1 {
					t.Fatalf("updating binding fixture affected %d rows: %v", update.RowsAffected, update.Error)
				}
			}
			if out, err := invoke(id); err == nil || out != nil || int(calls.Load()) != len(names) {
				t.Fatal("unauthorized document or model accepted")
			}
		})
	}
}

func checkRegisteredOCR(t *testing.T, db *gorm.DB, ctx context.Context) {
	t.Helper()
	for i, provider := range []string{"PaddleOCR", "OpenDataLoader", "MinerU", "SoMark", "Mistral OCR"} {
		t.Run(provider, func(t *testing.T) {
			var calls, other atomic.Int32
			var fail atomic.Bool
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				if fail.Load() {
					http.Error(w, "private provider diagnostic", http.StatusServiceUnavailable)
					return
				}
				if provider != "SoMark" && r.Header.Get("Authorization") != "Bearer selected" {
					t.Error("wrong instance token")
					return
				}
				w.Header().Set("Content-Type", "application/json")
				switch r.URL.Path {
				case "/ocr":
					fmt.Fprint(w, `{"pages":[{"index":0,"markdown":"Selected"}]}`)
				case "/layout-parsing":
					fmt.Fprint(w, `{"errorCode":0,"result":{"layoutParsingResults":[{"markdown":{"text":"Selected"}}]}}`)
				case "/v1/convert/file":
					fmt.Fprint(w, `{"json_doc":null,"md_text":"Selected"}`)
				case "/file_parse":
					fmt.Fprint(w, `{"data":{"task_id":"task-3"}}`)
				case "/tasks/task-3/result":
					fmt.Fprint(w, `{"results":{"doc":{"md_content":"Selected"}}}`)
				case "/parse/async":
					var flags map[string]bool
					var formats map[string]string
					if json.Unmarshal([]byte(r.FormValue("feature_config")), &flags) != nil || flags["enable_table_image"] || flags["enable_image_understanding"] || !flags["keep_header_footer"] || len(flags) != 7 {
						t.Error("registered model feature switches not applied")
					}
					if json.Unmarshal([]byte(r.FormValue("element_formats")), &formats) != nil || formats["image"] != "base64" || formats["table"] != "markdown" || formats["formula"] != "ascii" || formats["cs"] != "image" {
						t.Error("registered model element formats not applied")
					}
					if r.FormValue("api_key") != "selected" {
						t.Error("wrong form credential")
					}
					fmt.Fprint(w, `{"code":0,"data":{"task_id":"task-4"}}`)
				case "/parse/async_check":
					fmt.Fprint(w, `{"code":0,"data":{"status":"SUCCESS","result":{"outputs":{"json":{"pages":[{"blocks":[{"type":"text","content":"Selected"}]}]}}}}}`)
				default:
					t.Error("unexpected parser route")
					http.NotFound(w, r)
				}
			}))
			defer server.Close()
			fallback := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { other.Add(1); http.Error(w, "unexpected", 500) }))
			defer fallback.Close()
			pid := "provider-" + provider
			if err := db.Create(&entity.TenantModelProvider{ID: pid, TenantID: "tenant", ProviderName: provider}).Error; err != nil {
				t.Fatal(err)
			}
			var id, instance string
			for n, serverURL := range []string{fallback.URL, server.URL} {
				id = fmt.Sprintf("%032x", 100+i*2+n)
				instance = fmt.Sprintf("instance-%d-%d", i, n)
				key := []string{"first", "selected"}[n]
				modelOptions := `{"max_tokens":8192,"model_types":["ocr"]}`
				instanceName := key
				if provider == "SoMark" && n == 1 {
					t.Setenv("SOMARK_ENABLE_TABLE_IMAGE", "true")
					key = `{"api_key":{"somark_api_key":"selected","SOMARK_ENABLE_TABLE_IMAGE":"1","somark_formula_format":"ascii","somark_image_format":"url"}}`
					modelOptions = `{"max_tokens":8192,"model_types":["ocr"],"somark_enable_table_image":false,"somark_enable_image_understanding":false,"somark_keep_header_footer":true,"somark_image_format":"base64","somark_table_format":"markdown"}`
				}
				extra, err := service.EncodeProviderInstanceExtra("default", serverURL)
				if err != nil {
					t.Fatal(err)
				}
				for _, row := range []any{
					&entity.TenantModelInstance{ID: instance, ProviderID: pid, InstanceName: instanceName, APIKey: key, Status: "active", Extra: extra},
					&entity.TenantModel{ID: id, ProviderID: pid, InstanceID: instance, ModelName: map[bool]string{true: "mistral-ocr-latest", false: "same-name"}[provider == "Mistral OCR"], Status: "active", ModelType: int(entity.ModelTypeOCR), Extra: modelOptions},
				} {
					if err := db.Create(row).Error; err != nil {
						t.Fatal(err)
					}
				}
			}
			c := &ParserComponent{Param: schema.ParserParam{}.Defaults(), Setups: defaultSetups()}
			setup := c.Setups["pdf"]
			setup["parse_method"] = id
			setup["layout_recognizer"] = "previous@MinerU"
			setup["output_format"] = "markdown"
			invoke := func(ctx context.Context) (map[string]any, error) {
				return c.Invoke(ctx, db, map[string]any{"doc_id": "doc", "name": "input.pdf", "tenant_id": "other", "file_type": "pdf"})
			}
			out, err := invoke(ctx)
			expected := int32(1)
			if provider == "MinerU" || provider == "SoMark" {
				expected = 2
			}
			if err != nil || out == nil || !strings.Contains(fmt.Sprint(out["markdown"]), "Selected") || calls.Load() != expected || other.Load() != 0 {
				t.Fatalf("binding failed: %v requests %d/%d", err, calls.Load(), other.Load())
			}
			data, err := json.Marshal([]any{out, setup})
			if err != nil || strings.Contains(string(data), "selected") || strings.Contains(string(data), server.URL) || setup["parse_method"] != id || setup["somark_image_format"] != nil {
				t.Fatal("binding leaked or mutated parser settings")
			}
			deny := func(ctx context.Context) {
				t.Helper()
				count := calls.Load()
				if out, err := invoke(ctx); err == nil || out != nil || calls.Load() != count || other.Load() != 0 {
					t.Errorf("rejected parser reached an endpoint or returned data")
				}
			}
			setup["mineru_apiserver"] = fallback.URL
			deny(ctx)
			delete(setup, "mineru_apiserver")
			setup["pages"] = []any{[]any{2, 2}}
			deny(ctx)
			delete(setup, "pages")
			cancelCtx, cancel := context.WithCancel(ctx)
			cancel()
			deny(cancelCtx)
			setup["parse_method"] = strings.Repeat("f", 32)
			deny(ctx)
			setup["parse_method"] = "model:" + id
			fail.Store(true)
			if out, err = invoke(ctx); err == nil || calls.Load() != expected+1 || other.Load() != 0 || out != nil || strings.Contains(err.Error(), "private provider diagnostic") || strings.Contains(err.Error(), server.URL) {
				t.Errorf("provider error leaked or succeeded")
			}
			update := func(sql string, args ...any) {
				t.Helper()
				if q := db.Exec(sql, args...); q.Error != nil || q.RowsAffected != 1 {
					t.Fatalf("fixture update: %v, %d", q.Error, q.RowsAffected)
				}
			}
			update("UPDATE tenant_model SET status='inactive' WHERE id=?", id)
			deny(ctx)
			update("UPDATE tenant_model SET status='active',model_type=? WHERE id=?", int(entity.ModelTypeChat), id)
			deny(ctx)
			update("UPDATE tenant_model SET model_type=? WHERE id=?", int(entity.ModelTypeOCR), id)
			update("UPDATE tenant_model_instance SET status='inactive' WHERE id=?", instance)
			deny(ctx)
			update("UPDATE tenant_model_instance SET status='active' WHERE id=?", instance)
			update("UPDATE tenant_model_provider SET tenant_id='other' WHERE id=?", pid)
			deny(ctx)
			update("UPDATE tenant_model_provider SET tenant_id='tenant',provider_name=? WHERE id=?", "unknown-"+provider, pid)
			deny(ctx)
		})
	}
}
