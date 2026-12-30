package handler

import (
	datasetsvc "multirag/internal/service/dataset"

	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/entity"
)

func TestListDatasetsParsingStatus(t *testing.T) {
	db, read, j := modelIDScratchDB(t)
	if err := common.InitLogger("error", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	if err := db.AutoMigrate(&entity.User{}, &entity.Tenant{}, &entity.UserTenant{}, &entity.Knowledgebase{}, &entity.Document{}); err != nil {
		t.Fatal(err)
	}
	save := func(row any) {
		t.Helper()
		if err := db.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	active := "1"
	ids := map[string]string{}
	for _, tenant := range []string{"self", "joined", "other"} {
		save(&entity.User{ID: tenant, Email: tenant + "@fixture.invalid", Status: &active})
		save(&entity.Tenant{ID: tenant, Status: &active})
		save(&entity.UserTenant{ID: tenant, UserID: tenant, TenantID: tenant, Role: "owner", Status: &active})
	}
	save(&entity.UserTenant{ID: "member", UserID: "self", TenantID: "joined", Role: "normal", Status: &active})
	for _, spec := range []struct{ name, tenant, permission, runs string }{
		{"empty", "self", "me", ""},
		{"visible", "joined", "team", "012334"},
		{"private", "joined", "me", "4"},
		{"outside", "other", "team", "444"},
	} {
		id := strings.ReplaceAll(uuid.NewString(), "-", "")
		ids[spec.name] = id
		save(&entity.Knowledgebase{ID: id, Name: spec.name, TenantID: spec.tenant, Permission: spec.permission, CreatedBy: spec.tenant, Status: &active, DocNum: int64(len(spec.runs))})
		for _, state := range spec.runs {
			run := string(state)
			save(&entity.Document{ID: strings.ReplaceAll(uuid.NewString(), "-", ""), KbID: id, ParserID: "naive", ParserConfig: entity.JSONMap{}, CreatedBy: spec.tenant, Type: "doc", Run: &run, Status: &active})
		}
	}
	var countsSQL [][]any
	if err := db.Callback().Row().After("gorm:row").Register("test:status-query", func(tx *gorm.DB) {
		if strings.Contains(tx.Statement.SQL.String(), "COUNT(id) as cnt") {
			countsSQL = append(countsSQL, append([]any{}, tx.Statement.Vars...))
		}
	}); err != nil {
		t.Fatal(err)
	}
	svc := datasetsvc.NewDatasetService()
	app := gin.New()
	app.GET("/api/v1/datasets", func(c *gin.Context) { c.Set("user", &entity.User{ID: "self"}) }, NewDatasetsHandler(svc).ListDatasets)
	call := func(query string, code common.ErrorCode, batches int) []map[string]any {
		t.Helper()
		countsSQL = nil
		rec := httptest.NewRecorder()
		app.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/api/v1/datasets?"+query, nil))
		var envelope struct {
			Code    common.ErrorCode `json:"code"`
			Message string           `json:"message"`
			Data    []map[string]any `json:"data"`
		}
		if err := json.Unmarshal(rec.Body.Bytes(), &envelope); err != nil || envelope.Code != code || len(countsSQL) != batches {
			t.Fatalf("query %s: response=%s counts=%v err=%v", query, rec.Body.String(), countsSQL, err)
		}
		if strings.Contains(query, "&id=") && strings.Contains(query, "ids=") {
			if envelope.Message != "ids cannot be combined with id or type=filter" || len(envelope.Data) != 0 {
				t.Fatalf("conflicting selection: %s", rec.Body)
			}
		}
		if code == common.CodeDataError && strings.Contains(query, "&ids=") {
			if envelope.Message != "one or more datasets are missing or inaccessible" || len(envelope.Data) != 0 {
				t.Fatalf("denied selection must not identify the missing or hidden dataset: %s", rec.Body)
			}
		}
		for _, row := range envelope.Data {
			for _, field := range []string{"avatar", "language", "description", "parser_config", "pagerank"} {
				if _, ok := row[field]; !ok {
					t.Fatal("missing list field", field)
				}
			}
			if row["id"] != ids["visible"] && row["id"] != ids["empty"] {
				t.Fatal("outside dataset in page", row)
			}
			if _, nested := row["parsing_status"]; nested {
				t.Fatal("nested counts", row)
			}
			for key, count := range map[string]float64{"unstart_count": 1, "running_count": 1, "cancel_count": 1, "done_count": 2, "fail_count": 1} {
				if row["id"] == ids["empty"] {
					count = 0
				}
				value, exists := row[key]
				if (batches == 0 && exists) || (batches != 0 && value != count) {
					t.Fatalf("query %s: unexpected %s in %v", query, key, row)
				}
			}
		}
		return envelope.Data
	}
	for _, flag := range []string{"", "include_parsing_status=0", "include_parsing_status=False", "include_parsing_status=false"} {
		if got := call(flag, 0, 0); len(got) != 2 {
			t.Fatal(flag, got)
		}
	}
	enabled := "include_parsing_status=true"
	if got := call(enabled, 0, 1); len(got) != 2 || len(countsSQL[0]) != 2 {
		t.Fatal(got, countsSQL)
	}
	if got := call(enabled+"&page_size=1", 0, 1); len(got) != 1 || len(countsSQL[0]) != 1 || countsSQL[0][0] != got[0]["id"] {
		t.Fatal(got, countsSQL)
	}
	if got := call(enabled+"&page=3&page_size=1", 0, 0); len(got) != 0 {
		t.Fatal(got)
	}
	for _, filter := range []string{"id=" + ids["visible"], "name=visible", "keywords=visi", "keywords=visi&owner_ids=joined&orderby=update_time&desc=false"} {
		if got := call(enabled+"&"+filter, 0, 1); len(got) != 1 || got[0]["id"] != ids["visible"] || len(countsSQL[0]) != 1 || countsSQL[0][0] != ids["visible"] {
			t.Fatal(filter, got, countsSQL)
		}
	}
	for _, filter := range []string{"owner_ids=other", "parser_id=qa"} {
		if got := call(enabled+"&keywords=outside&"+filter, 0, 0); len(got) != 0 {
			t.Fatal(filter, got)
		}
	}
	call(enabled+"&id="+ids["outside"], common.CodeDataError, 0)
	call("include_parsing_status=invalid", common.CodeDataError, 0)
	for _, query := range []string{"ext=%7B%7D", "ext=" + url.QueryEscape(`{"keywords":"visi"}`), "keywords=visi&owner_ids=joined&ext=" + url.QueryEscape(`{"owner_ids":["other"],"keywords":"outside"}`), "keywords=one&keywords=two", "parser_id=naive&parser_id=qa", "page=a", "page=0", "page=1&page=2", "page_size=-1", "page_size=101", "orderby=name", "desc=invalid", "id=", "id=bad", "unknown=1"} {
		call(query, common.CodeArgumentError, 0)
	}
	if got := call("keywords=visible&owner_ids=self&owner_ids=joined&desc=YES", 0, 0); len(got) != 1 || got[0]["id"] != ids["visible"] {
		t.Fatal(got)
	}

	first, second := ids["visible"], ids["empty"]
	dashed := strings.ToUpper(uuid.MustParse(first).String())
	for _, query := range []string{"ids=" + dashed + "&ids=" + second, "ids=" + first + ",%20" + second} {
		if got := call(enabled+"&"+query, 0, 1); len(got) != 2 {
			t.Fatal("missing selection", got)
		}
		if got := call(query+"&owner_ids=joined&keywords=visi", 0, 0); len(got) != 1 || got[0]["id"] != first {
			t.Fatal("unexpected filter", got)
		}
		if got := call(query+"&page_size=1&page=2", 0, 0); len(got) != 1 {
			t.Fatal("unexpected page", got)
		}
	}
	for _, query := range []string{"ids=", "ids=,", "ids=bad", "ids=00000000000000000000000000000000", "ids=" + first + "&id=" + second, "ids=" + first + "," + dashed, "ids=" + first + "&ids=" + dashed, "ids=" + first + ",", "ids=" + first + "&type=filter"} {
		call(query, common.CodeArgumentError, 0)
	}
	for _, hidden := range []string{ids["private"], ids["outside"], strings.ReplaceAll(uuid.NewString(), "-", "")} {
		call(enabled+"&page_size=1&owner_ids=self&ids="+first+","+second+"&ids="+hidden, common.CodeDataError, 0)
	}
	summary, err := svc.GetIngestionSummary(t.Context(), ids["visible"], "self")
	if err != nil || summary["status"].(map[string]int64)["done_count"] != 2 {
		t.Fatal(summary, err)
	}
	var total int
	if err := read.QueryRow("SELECT count(*) FROM t_ai_documents").Scan(&total); err != nil || total != 10 {
		t.Fatal("document readback", total, err)
	}
	j.Event("dataset-list-status", map[string]any{"documents": total, "visible_datasets": 2})
	if err := db.Migrator().DropTable(&entity.Document{}); err != nil {
		t.Fatal(err)
	}
	call(enabled, common.CodeServerError, 1)
	if got := call("include_parsing_status=0", 0, 0); len(got) != 2 {
		t.Fatal(got)
	}
}
