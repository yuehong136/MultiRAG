package handler

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/entity"
	datasetsvc "multirag/internal/service/dataset"
)

func TestDatasetUpdateExplicitParserConfig(t *testing.T) {
	db, reader, _ := modelIDScratchDB(t)
	if err := common.Init("error", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	if err := db.AutoMigrate(&entity.Tenant{}, &entity.Knowledgebase{}, &entity.Connector{}, &entity.Connector2Kb{}, &entity.SyncLogs{}); err != nil {
		t.Fatal(err)
	}
	active := "1"
	if err := db.Create(&entity.Tenant{ID: "tenant", Status: &active}).Error; err != nil {
		t.Fatal(err)
	}
	const id = "117aacd4a45e487e9e7158c420cf2a54"
	if err := db.Create(&entity.Knowledgebase{ID: id, TenantID: "tenant", CreatedBy: "tenant", Name: "Sample", ParserID: "naive", ParserConfig: entity.JSONMap{"chunk_token_num": 222}, Status: &active}).Error; err != nil {
		t.Fatal(err)
	}
	app := gin.New()
	h := NewDatasetsHandler(datasetsvc.NewDatasetService(), nil)
	app.PUT("/datasets/:dataset_id", func(c *gin.Context) { c.Set("user", &entity.User{ID: "tenant"}) }, h.UpdateDataset)
	read := func() string {
		t.Helper()
		var stored string
		if err := reader.QueryRow("SELECT row_to_json(k)::text FROM t_ai_knowledgebases k WHERE id=$1", id).Scan(&stored); err != nil {
			t.Fatal(err)
		}
		return stored
	}
	before := read()
	for _, tc := range []struct {
		body    string
		success bool
	}{
		{`{}`, false},
		{`{"parser_config":null}`, true},
		{`{"parser_config":{}}`, true},
		{`{"ext":{"parser_config":{}}}`, true},
		{`{"ext":{"parser_config":null}}`, true},
		{`{"parser_config":[]}`, false},
		{`{"embedding_model":" "}`, false},
		{`{"parser_config":{},"ext":{"parser_config":{"chunk_token_num":777}}}`, true},
	} {
		rec := httptest.NewRecorder()
		app.ServeHTTP(rec, httptest.NewRequest(http.MethodPut, "/datasets/"+id, strings.NewReader(tc.body)))
		var got struct {
			Code common.ErrorCode `json:"code"`
			Data map[string]any   `json:"data"`
		}
		if err := json.Unmarshal(rec.Body.Bytes(), &got); err != nil || rec.Code != 200 || (got.Code == common.CodeSuccess) != tc.success || tc.success && got.Data["id"] != id {
			t.Errorf("%s: %s, %v", tc.body, rec.Body, err)
		}
		if after := read(); after != before {
			t.Fatalf("%s changed persisted dataset: %s", tc.body, after)
		}
	}
}
