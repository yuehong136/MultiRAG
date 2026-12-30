package handler

import (
	"context"
	"encoding/json"
	"strings"
	"sync"
	"testing"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/service"
)

func TestModelInventoryFromEnvironment(t *testing.T) {
	db, read, _ := modelIDScratchDB(t)
	if err := common.InitLogger("error", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	if err := db.AutoMigrate(&entity.Tenant{}, &entity.UserTenant{}, &entity.TenantLLM{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatal(err)
	}
	enabled := "1"
	for _, row := range []any{
		&entity.Tenant{ID: "tenant", Status: &enabled}, &entity.Tenant{ID: "other", Status: &enabled},
		&entity.UserTenant{ID: "owner", TenantID: "tenant", UserID: "owner", Status: &enabled, Role: "owner", InvitedBy: "owner"},
		&entity.UserTenant{ID: "other", TenantID: "other", UserID: "other", Status: &enabled, Role: "owner", InvitedBy: "other"},
		&entity.UserTenant{ID: "shared", TenantID: "other", UserID: "owner", Status: &enabled, Role: "normal", InvitedBy: "other"},
		&entity.TenantModelProvider{ID: "mp", TenantID: "tenant", ProviderName: "MinerU"},
		&entity.TenantModelInstance{ID: "manual", ProviderID: "mp", InstanceName: "mineru-from-env", APIKey: "manual", Status: "active"},
	} {
		if err := db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	for _, k := range []string{common.EnvMineruAPIServer, common.EnvMineruBackend, "MINERU_SERVER_URL", "MINERU_OUTPUT_DIR", "MINERU_DELETE_OUTPUT", common.EnvPaddleOCRBaseURL, common.EnvPaddleOCRAPIURL, common.EnvPaddleOCRAccessToken, common.EnvPaddleOCRAlgorithm, common.EnvOpenDataLoaderAPIServer} {
		t.Setenv(k, "")
	}
	svc := service.NewModelProviderServiceWithCatalog(&models.ProviderManager{Providers: []models.Provider{{Name: "PaddleOCR"}, {Name: "MinerU"}}}, nil)
	ctx := context.Background()
	if rows, err := svc.ListRegisteredModels(ctx, "owner", "", "", false); err != nil || len(rows) != 0 {
		t.Fatal(rows, err)
	}
	t.Setenv(common.EnvMineruAPIServer, "http://127.0.0.1:18080")
	t.Setenv(common.EnvPaddleOCRAccessToken, "private-parser-fixture")
	t.Setenv(common.EnvOpenDataLoaderAPIServer, "http://127.0.0.1:18082")
	if rows, err := svc.ListRegisteredModels(ctx, "owner", "", "other", false); err != nil || len(rows) != 0 {
		t.Fatal(rows, err)
	}
	var wg sync.WaitGroup
	for range 4 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			rows, err := svc.ListRegisteredModels(ctx, "owner", "ocr", "", false)
			if err != nil || len(rows) != 3 {
				t.Errorf("concurrent registration: %d, %v", len(rows), err)
				return
			}
			raw, err := json.Marshal(rows)
			if err != nil || strings.Contains(string(raw), "private-parser-fixture") || strings.Contains(string(raw), "127.0.0.1") {
				t.Error("unexpected inventory metadata")
			}
			for _, row := range rows {
				if !models.IsRegisteredModelID(row["id"].(string)) || row["effective_status"] != "active" || row["max_tokens"] != 0 {
					t.Error("invalid parser projection")
				}
			}
		}()
	}
	wg.Wait()
	if t.Failed() {
		return
	}
	count := func(query string, want int) {
		t.Helper()
		var n int
		if err := read.QueryRow(query).Scan(&n); err != nil || n != want {
			t.Fatalf("%s = %d, want %d, err=%v", query, n, want, err)
		}
	}
	count("SELECT COUNT(*) FROM tenant_model_provider WHERE tenant_id='other'", 0)
	count("SELECT COUNT(*) FROM tenant_model_provider WHERE tenant_id='tenant'", 3)
	count("SELECT COUNT(*) FROM tenant_model_instance", 4)
	count("SELECT COUNT(*) FROM tenant_model", 3)
	count("SELECT COUNT(*) FROM tenant_model_instance WHERE id='manual' AND api_key='manual'", 1)
	count("SELECT COUNT(*) FROM tenant_model_instance WHERE instance_name='mineru-from-env-1' AND api_key::json->>'MINERU_BACKEND'='pipeline' AND api_key::json->>'MINERU_DELETE_OUTPUT'='1'", 1)
	count("SELECT COUNT(*) FROM tenant_model_instance WHERE instance_name='paddleocr-from-env' AND api_key::json->>'PADDLEOCR_ALGORITHM'='PaddleOCR-VL'", 1)
	if err := db.Exec("UPDATE tenant_model_instance SET status='inactive', api_key=(api_key::jsonb)::text WHERE instance_name='paddleocr-from-env'").Error; err != nil {
		t.Fatal(err)
	}
	if err := db.Exec("UPDATE tenant_model SET status='inactive' WHERE model_name='mineru-from-env-1'").Error; err != nil {
		t.Fatal(err)
	}
	if rows, err := svc.ListTenantModels(ctx, "owner", "ocr", ""); err != nil || len(rows) != 1 || rows[0]["provider_name"] != "OpenDataLoader" {
		t.Fatal(rows, err)
	}
	if rows, err := svc.ListRegisteredModels(ctx, "owner", "", "", false); err != nil || len(rows) != 3 {
		t.Fatal(rows, err)
	}
	count("SELECT COUNT(*) FROM tenant_model_instance", 4)
	count("SELECT COUNT(*) FROM tenant_model", 3)
	// A later invalid credential must roll back the first provider, too.
	t.Setenv(common.EnvPaddleOCRAccessToken, strings.Repeat("s", 513))
	if _, err := svc.ListRegisteredModels(ctx, "other", "", "", false); err == nil || strings.Contains(err.Error(), "ssss") {
		t.Fatal("invalid environment accepted or disclosed")
	}
	count("SELECT COUNT(*) FROM tenant_model_provider WHERE tenant_id='other'", 0)
	count("SELECT COUNT(*) FROM tenant_model", 3)
	t.Setenv(common.EnvPaddleOCRAccessToken, "replacement")
	if rows, err := svc.ListRegisteredModels(ctx, "other", "", "", true); err != nil || len(rows) != 3 {
		t.Fatal(rows, err)
	}
	count("SELECT COUNT(*) FROM tenant_model_provider WHERE tenant_id='other'", 3)
	count("SELECT COUNT(*) FROM tenant_model", 6)
}
