package dataset_test

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"testing"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/service/dataset"
	"multirag/internal/testsupport/scratch"
)

func TestDatasetOwnerFilterHTTP(t *testing.T) {
	s := scratch.New(t)
	prev := dao.DB
	dao.DB = s.DB
	t.Cleanup(func() { dao.DB = prev })
	if err := s.DB.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.Knowledgebase{}); err != nil {
		t.Fatal(err)
	}
	save := func(x any) {
		t.Helper()
		if err := s.DB.Create(x).Error; err != nil {
			t.Fatal(err)
		}
	}
	active, inactive := "1", "0"
	for _, owner := range []string{"self", "team", "left", "closed", "stranger", "missing"} {
		status := &active
		if owner == "closed" {
			status = &inactive
		}
		save(&entity.Tenant{ID: owner, Status: status})
		if owner != "missing" {
			save(&entity.User{ID: owner, Nickname: "Owner " + owner, Email: owner + "@example.invalid", Status: &active})
		}
		if owner != "stranger" {
			role := "normal"
			if owner == "self" {
				role = "owner"
			}
			membership := &active
			if owner == "left" {
				membership = &inactive
			}
			save(&entity.UserTenant{ID: owner, TenantID: owner, UserID: "self", Role: role, Status: membership})
		}
	}
	for _, row := range []struct{ id, owner, permission string }{
		{"mine", "self", "me"}, {"shared-1", "team", "team"}, {"shared-2", "team", "team"},
		{"private", "team", "me"}, {"removed", "team", "team"}, {"left", "left", "team"},
		{"closed", "closed", "team"}, {"outside", "stranger", "team"}, {"unnamed", "missing", "team"},
	} {
		status := &active
		if row.id == "removed" {
			status = &inactive
		}
		save(&entity.Knowledgebase{ID: row.id, Name: row.id, TenantID: row.owner, CreatedBy: row.owner, Permission: row.permission, Status: status})
	}
	h := handler.NewDatasetsHandler(dataset.NewDatasetService())
	call := func(user, query string) []byte {
		t.Helper()
		w := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(w)
		c.Request = httptest.NewRequestWithContext(t.Context(), http.MethodGet, "/api/v1/datasets?"+query, nil)
		if user != "" {
			c.Set("user", &entity.User{ID: user})
		}
		h.ListDatasets(c)
		var out struct{ Code common.ErrorCode }
		if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil || (out.Code == common.CodeSuccess) != (user != "") {
			t.Fatalf("unexpected response for %q: %s %v", query, w.Body.String(), err)
		}
		return w.Body.Bytes()
	}
	call("", "type=filter")
	check := func(user string, total int64, want []entity.DatasetOwnerFilter) {
		t.Helper()
		var out struct {
			Data struct {
				Filter struct{ Owner []entity.DatasetOwnerFilter }
				Total  int64
			}
		}
		raw := call(user, "type=filter&keywords=absent&page=20&owner_ids=stranger")
		if err := json.Unmarshal(raw, &out); err != nil || out.Data.Total != total || !reflect.DeepEqual(out.Data.Filter.Owner, want) {
			t.Fatalf("owner filter %s: %s %v", user, raw, err)
		}
	}
	check("self", 4, []entity.DatasetOwnerFilter{{ID: "team", Label: "Owner team", Count: 2}, {ID: "missing", Count: 1}, {ID: "self", Label: "Owner self", Count: 1}})
	check("stranger", 0, []entity.DatasetOwnerFilter{})
	for _, query := range []string{"owner_ids=team&owner_ids=stranger&page_size=1&page=2", "ext=%7B%22owner_ids%22%3A%5B%22team%22%5D%7D&page_size=1"} {
		var page struct {
			Data  []map[string]any
			Total int64 `json:"total_datasets"`
		}
		raw := call("self", query)
		if err := json.Unmarshal(raw, &page); err != nil || page.Total != 2 || len(page.Data) != 1 || page.Data[0]["tenant_id"] != "team" {
			t.Fatalf("owner pagination: %s %v", raw, err)
		}
	}
	for query, want := range map[string]int{
		"owner_ids=%20&owner_ids=":                               4,
		"owner_ids=%20stranger%20&owner_ids=":                    0,
		"owner_ids=%20self%20":                                   1,
		"owner_ids=team&owner_ids=%20team%20&owner_ids=stranger": 2,
	} {
		var rows struct {
			Data  []map[string]any
			Total int `json:"total_datasets"`
		}
		raw := call("self", query)
		if err := json.Unmarshal(raw, &rows); err != nil || len(rows.Data) != want || rows.Total != want {
			t.Fatalf("filtered owner count for %s: %s %v", query, raw, err)
		}
	}
	var count int64
	if err := s.Read.QueryRowContext(t.Context(), "SELECT count(*) FROM t_ai_knowledgebases").Scan(&count); err != nil || count != 9 {
		t.Fatalf("read changed rows: %d %v", count, err)
	}
}
