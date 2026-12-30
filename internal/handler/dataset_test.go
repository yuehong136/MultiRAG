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
	if err := common.InitLogger("error", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	if err := db.AutoMigrate(&entity.Tenant{}, &entity.UserTenant{}, &entity.Knowledgebase{}, &entity.Connector{}, &entity.Connector2Kb{}, &entity.SyncLogs{}); err != nil {
		t.Fatal(err)
	}
	active := "1"
	if err := db.Create(&entity.Tenant{ID: "tenant", Status: &active}).Error; err != nil {
		t.Fatal(err)
	}
	if err := db.Create(&entity.UserTenant{ID: "member", TenantID: "tenant", UserID: "tenant", Role: "owner", Status: &active}).Error; err != nil {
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
		{`{"parse_type":1}`, false},
		{`{"ext":{}}`, false}, {`{"parser_config":{"ext":{"delimiter":"abc"}}}`, false},
		{`{"parser_config":{"raptor":{"ext":{"tree_builder":"psi"}}}}`, false},
		{`{"name":"foo","name":"other"}`, false}, {`{"unknown":"field"}`, false},
		{`{"parse_type":0,"parser_id":"naive"}`, false},
		{`{"parse_type":2,"pipeline_id":" "}`, false},
		{`{"parse_type":2,"pipeline_id":null}`, false},
		{`{"parse_type":null}`, false},
		{`{"parser_id":null}`, false},
		{`{"parser_id":"qa"}`, false},
		{`{"parser_id":"qa","Parse_Type":1}`, false},
		{`{"pipeline_id":""}`, false},
		{`{"parse_type":"1","parser_id":"qa"}`, false},
		{`{"ext":{"parser_id":"qa"}}`, false},
		{`{"ext":{"pipeline_id":null}}`, false},
		{`{"parse_type":1,"parser_id":"tag"}`, false},
		{`{}`, false},
		{`{"parser_config":null}`, true},
		{`{"parser_config":{}}`, true},
		{`{"ext":{"parser_config":{}}}`, false},
		{`{"ext":{"parser_config":null}}`, false},
		{`{"parser_config":[]}`, false},
		{`{"embedding_model":" "}`, false},
		{`{"parser_config":{},"ext":{"parser_config":{"chunk_token_num":777}}}`, false},
	} {
		rec := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodPut, "/datasets/"+id, strings.NewReader(tc.body))
		req.Header.Set("Content-Type", "application/json")
		app.ServeHTTP(rec, req)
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
