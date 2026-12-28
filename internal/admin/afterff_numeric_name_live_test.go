package admin

import (
	"strconv"
	"testing"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

func afterFFCheckNumericModelNames(t *testing.T, tenantID string, embedID, asrID int64) {
	t.Helper()
	tx := dao.DB.WithContext(t.Context()).Begin()
	if tx.Error != nil {
		t.Fatal(tx.Error)
	}
	defer func() {
		if err := tx.Rollback().Error; err != nil {
			t.Error("restore numeric model fixture", err)
		}
	}()
	run := func(query string, args ...any) {
		t.Helper()
		if err := tx.Exec(query, args...).Error; err != nil {
			t.Fatal(err)
		}
	}
	check := func(catalog *models.ProviderManager, id int64, want string) {
		t.Helper()
		var row entity.TenantLLM
		if err := tx.Where("tenant_id = ? AND id = ?", tenantID, id).Take(&row).Error; err != nil {
			t.Fatal(err)
		}
		if got, err := dao.NumericModelName(t.Context(), tx, catalog, &row); err != nil || got != want {
			t.Fatalf("numeric model %d: got %q, want %q: %v", id, got, want, err)
		}
	}
	catalog := dao.GetModelProviderManager()
	check(catalog, asrID, "whisper-large-v3") // Zero-token ASR has no tenant_model row.
	const model = "text-embedding-3-small"
	const qualified = model + "@default-embedding"
	check(&models.ProviderManager{Providers: []models.Provider{{Name: "OpenAI", Models: []*models.Model{{Name: qualified}, {Name: model}}}}}, embedID, qualified)

	// An old numeric reference remains usable after a default is replaced.
	run("UPDATE t_ai_tenants SET embd_id='',tenant_embd_id=NULL WHERE id=?", tenantID)
	check(catalog, embedID, model)
	check(&models.ProviderManager{}, embedID, model) // The current catalog can retire the original model.
	for _, literal := range []string{"custom@revision", "custom@default-embedding", model + "@default-chat", model + "@rev@default-embedding"} {
		run("UPDATE t_ai_tenant_llms SET llm_name=? WHERE id=?", literal, embedID)
		check(catalog, embedID, literal)
	}
	run("UPDATE t_ai_tenant_llms SET llm_name=? WHERE id=?", qualified, embedID)
	// A catalog prefix by itself cannot identify a literal provider model.
	run(`DELETE FROM tenant_model WHERE model_name=? AND provider_id IN
		(SELECT id FROM tenant_model_provider WHERE tenant_id=?)`, model, tenantID)
	check(catalog, embedID, qualified)
	run("UPDATE t_ai_tenants SET embd_id=?,tenant_embd_id=? WHERE id=?", qualified+"@OpenAI", strconv.FormatInt(embedID, 10), tenantID)
	check(catalog, embedID, model)
}
