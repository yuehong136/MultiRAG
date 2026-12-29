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

func TestDatasetContractWrites(t *testing.T) {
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
	app := gin.New()
	h := NewDatasetsHandler(datasetsvc.NewDatasetService(), nil)
	app.Use(func(c *gin.Context) { c.Set("user", &entity.User{ID: "tenant"}) })
	app.POST("/datasets", h.CreateDataset)
	app.PUT("/datasets/:dataset_id", h.UpdateDataset)
	app.DELETE("/datasets", h.DeleteDatasets)
	call := func(method, path, body, mime string, success bool) string {
		t.Helper()
		r := httptest.NewRequest(method, path, strings.NewReader(body))
		if mime != "" {
			r.Header.Set("Content-Type", mime)
		}
		w := httptest.NewRecorder()
		app.ServeHTTP(w, r)
		var reply struct {
			Code *common.ErrorCode
			Data *struct{ ID string }
		}
		if err := json.Unmarshal(w.Body.Bytes(), &reply); err != nil || w.Code != http.StatusOK || reply.Code == nil || (*reply.Code == common.CodeSuccess) != success {
			t.Fatalf("%s %s body %s: %s %v", method, path, body, w.Body.String(), err)
		}
		if !success && *reply.Code != common.CodeArgumentError && *reply.Code != common.CodeDataError {
			t.Fatalf("unexpected rejection: %s", w.Body.String())
		}
		if reply.Data != nil {
			return reply.Data.ID
		}
		return ""
	}
	const content = "application/json"
	for _, body := range []string{`{}`, `{"name":null}`, `{"name":"a","name":"b"}`, `{"name":"a"} {}`, `{"name":"a","ext":{"language":"Dutch"}}`, `{"name":"a","parser_config":{"raptor":{"ext":{"tree_builder":"psi"}}}}`, `{"name":"a","language":"Dutch","Language":"German"}`, `{"name":"a","avatar":""}`, `{"name":"a","description":"ignored"}`, `{"name":"a","auto_metadata_config":{}}`, `{"name":"a","embd_id":"legacy"}`, `{"name":"a","chunk_method":"naive"}`, `{"name":"a","parser_id":"naive"}`} {
		call(http.MethodPost, "/datasets", body, content, false)
	}
	call(http.MethodPost, "/datasets", `{"name":"a"}`, "", false)
	body := `{"name":"First","language":"Dutch","parse_type":1,"parser_id":"naive","parser_config":{"raptor":{"clustering_threshold":0,"clustering_ratio":1,"max_token":512}}}`
	id := call(http.MethodPost, "/datasets", body, content+"; charset=utf-8", true)
	second := call(http.MethodPost, "/datasets", body, content, true)
	if id == second || id == "" || second == "" {
		t.Fatal("expected distinct IDs")
	}
	for _, cfg := range []string{`{"threshold":0.1}`, `{"tree_builder":"raptor"}`, `{"clustering_method":"gmm"}`,
		`{"clustering_threshold":null}`, `{"clustering_threshold":1.1}`, `{"clustering_ratio":-0.1}`, `{"clustering_ratio":false}`,
		`{"max_token":511}`, `{"max_token":2049}`, `{"max_token":"512"}`, `{"max_cluster":32}`, `{"random_seed":42}`, `{"psi_bucket_size":4}`, `null`} {
		call(http.MethodPost, "/datasets", `{"name":"Bad","parser_config":{"raptor":`+cfg+`}}`, content, false)
		call(http.MethodPut, "/datasets/"+id, `{"description":"rejected","parser_config":{"raptor":`+cfg+`}}`, content, false)
	}
	for _, invalid := range []string{`{"ids":["` + id + `"],"delete_all":true}`, `{"ids":["` + id + `"],"ext":{}}`, `{"delete_all":false,"DELETE_ALL":true}`, `{"delete_all":true}{}`, `{"delete_all":true,"unknown":true}`, `{"ids":null}`, `{"ids":["` + id + `","` + id + `"]}`} {
		call(http.MethodDelete, "/datasets", invalid, content, false)
	}
	call(http.MethodDelete, "/datasets", `{"delete_all":true}`, "text/plain", false)
	call(http.MethodPut, "/datasets/"+id, `{"description":"should not change"}`, "", false)
	call(http.MethodPut, "/datasets/"+id, `{"description":"rejected","ext":{"language":"German"}}`, content, false)
	call(http.MethodPut, "/datasets/"+id, `{"embd_id":"legacy"}`, content, false)
	var count int
	if err := reader.QueryRow("SELECT count(*) FROM t_ai_knowledgebases").Scan(&count); err != nil || count != 2 {
		t.Fatal(count, err)
	}
	for key, name := range map[string]string{id: "First", second: "First(1)"} {
		var got, language, description, tree, method string
		if err := reader.QueryRow("SELECT name,language,COALESCE(description,''),parser_config::jsonb #>> '{raptor,clustering_threshold}',parser_config::jsonb #>> '{raptor,clustering_ratio}' FROM t_ai_knowledgebases WHERE id=$1 AND status='1'", key).Scan(&got, &language, &description, &tree, &method); err != nil || got != name || language != "Dutch" || description != "" || tree != "0" || method != "1" {
			t.Fatal(err, got, language, description, tree, method)
		}
	}
	call(http.MethodPut, "/datasets/"+id, `{"language":"English","description":"saved","similarity_threshold":0,"vector_similarity_weight":1}`, content, true)
	var language, description string
	var threshold, weight float64
	if err := reader.QueryRow("SELECT language,description,similarity_threshold,vector_similarity_weight FROM t_ai_knowledgebases WHERE id=$1", id).Scan(&language, &description, &threshold, &weight); err != nil || language != "English" || description != "saved" || threshold != 0 || weight != 1 {
		t.Fatal(err, language, description, threshold, weight)
	}
}
