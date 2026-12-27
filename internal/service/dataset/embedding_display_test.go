package dataset_test

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/service/dataset"
	"multirag/internal/testsupport/scratch"
)

func TestDatasetEmbeddingDisplayHTTP(t *testing.T) {
	s := scratch.New(t)
	prev := dao.DB
	dao.DB = s.DB
	t.Cleanup(func() { dao.DB = prev })
	if err := s.DB.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.Knowledgebase{}, &entity.TenantModelProvider{}, &entity.TenantModelInstance{}, &entity.TenantModel{}); err != nil {
		t.Fatal(err)
	}
	save := func(x any) {
		t.Helper()
		if err := s.DB.Create(x).Error; err != nil {
			t.Fatal(err)
		}
	}
	active := "1"
	for _, owner := range []string{"self", "team"} {
		save(&entity.Tenant{ID: owner, Status: &active})
		save(&entity.User{ID: owner, Nickname: owner, Email: owner + "@example.invalid", Status: &active})
		save(&entity.UserTenant{ID: owner, UserID: "self", TenantID: owner, Role: "normal", Status: &active})
		save(&entity.TenantModelProvider{ID: owner, TenantID: owner, ProviderName: "local"})
	}
	a, b, foreign, wrong, inactive := strings.Repeat("a", 32), strings.Repeat("b", 32), strings.Repeat("c", 32), strings.Repeat("d", 32), strings.Repeat("e", 32)
	for _, m := range []struct {
		id, provider, instance, status string
		kind                           entity.ModelType
	}{
		{a, "self", "first", "active", entity.ModelTypeEmbedding},
		{b, "self", "second", "active", entity.ModelTypeEmbedding},
		{foreign, "team", "foreign", "active", entity.ModelTypeEmbedding},
		{wrong, "self", "chat", "active", entity.ModelTypeChat},
		{inactive, "self", "inactive", "inactive", entity.ModelTypeEmbedding},
	} {
		save(&entity.TenantModelInstance{ID: m.instance, ProviderID: m.provider, InstanceName: m.instance, Status: m.status, APIKey: "private-key"})
		save(&entity.TenantModel{ID: m.id, ProviderID: m.provider, InstanceID: m.instance, ModelName: "same", ModelType: int(m.kind), Status: "active"})
	}
	rows := []struct {
		id, owner, raw string
		binding        *string
		want           string
	}{
		{"explicit", "self", a, &b, "same@second@local"},
		{"old", "self", a, nil, "same@first@local"},
		{"foreign", "self", a, &foreign, a},
		{"wrong", "self", a, &wrong, a},
		{"inactive", "self", a, &inactive, a},
		{"shared", "team", "original", &b, "original"},
		{"name", "self", "model@Builtin", nil, "model@Builtin"},
	}
	for _, row := range rows {
		save(&entity.Knowledgebase{ID: row.id, TenantID: row.owner, CreatedBy: row.owner, Name: row.id, EmbdID: row.raw, TenantEmbdID: row.binding, Permission: "team", Status: &active})
	}
	w := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(w)
	c.Request = httptest.NewRequestWithContext(t.Context(), http.MethodGet, "/api/v1/datasets?page_size=20", nil)
	c.Set("user", &entity.User{ID: "self"})
	handler.NewDatasetsHandler(dataset.NewDatasetService()).ListDatasets(c)
	var out struct {
		Code common.ErrorCode
		Data []struct {
			ID      string `json:"id"`
			Label   string `json:"embedding_model"`
			Binding string `json:"tenant_embd_id"`
		}
	}
	if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil || w.Code != 200 || out.Code != common.CodeSuccess || len(out.Data) != len(rows) || strings.Contains(w.Body.String(), "private-key") {
		t.Fatalf("invalid list %s: %v", w.Body.String(), err)
	}
	got := map[string]string{}
	for _, item := range out.Data {
		got[item.ID] = item.Label
		if (item.ID == "explicit" && item.Binding != b) || (item.ID == "old" && item.Binding != a) || (item.ID == "shared" && item.Binding != "") {
			t.Fatalf("invalid edit binding: %+v", item)
		}
	}
	for _, row := range rows {
		if got[row.id] != row.want {
			t.Fatalf("dataset %s label %q, want %q", row.id, got[row.id], row.want)
		}
		var raw string
		var binding *string
		err := s.Read.QueryRowContext(t.Context(), "SELECT embd_id, tenant_embd_id FROM t_ai_knowledgebases WHERE id=$1", row.id).Scan(&raw, &binding)
		if err != nil || raw != row.raw || (binding == nil) != (row.binding == nil) || (binding != nil && *binding != *row.binding) {
			t.Fatalf("stored model changed on %s: %v", row.id, err)
		}
	}
}
