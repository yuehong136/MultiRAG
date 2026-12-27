package router

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/handler"
	"multirag/internal/ingestion/pipeline"
)

func TestPublicBuiltinPipelines(t *testing.T) {
	engine := gin.New()
	r := &Router{authHandler: handler.NewAuthHandler()}
	r.Setup(engine)
	for _, suffix := range []string{"", "?type=builtin", "?type=user"} {
		rec := httptest.NewRecorder()
		engine.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/api/v1/pipelines"+suffix, nil))
		var result struct {
			Code int
			Data struct {
				Canvas []map[string]any
				Total  int
			}
		}
		if err := json.Unmarshal(rec.Body.Bytes(), &result); err != nil {
			t.Fatal(err)
		}
		if suffix == "?type=user" {
			if rec.Code != 400 || result.Code != 400 || len(result.Data.Canvas) != 0 {
				t.Fatal("unsupported catalog type accepted")
			}
			continue
		}
		if rec.Code != 200 || result.Code != 0 || result.Data.Total != 13 || len(result.Data.Canvas) != result.Data.Total {
			t.Fatalf("status=%d code=%d count=%d", rec.Code, result.Code, len(result.Data.Canvas))
		}
		for _, row := range result.Data.Canvas {
			id, ok := row["id"].(string)
			if !ok || id == "" || id == "naive" || row["title"] == "" || row["enabled"] == nil || row["enabled"] != true || id == "tag" {
				t.Fatalf("invalid catalog entry: %+v", row)
			}
			for _, name := range []string{"parser_id", "dsl"} {
				if _, leaked := row[name]; leaked {
					t.Errorf("unexpected list field %s", name)
				}
			}
			checkBuiltinGraph(t, engine, id)
		}
	}
	checkBuiltinGraph(t, engine, "naive")
	for _, id := range []string{"unknown", "12345678901234567890123456789012", "knowledge_graph", "tag"} {
		rr := httptest.NewRecorder()
		engine.ServeHTTP(rr, httptest.NewRequest(http.MethodGet, "/api/v1/pipelines/"+id, nil))
		var body struct {
			Code common.ErrorCode
			Data any
		}
		if err := json.Unmarshal(rr.Body.Bytes(), &body); err != nil || rr.Code != http.StatusOK || body.Code != common.CodeDataError || body.Data != nil {
			t.Errorf("expected a data error for %s, got %d %s", id, rr.Code, rr.Body.String())
		}
	}
}

func checkBuiltinGraph(t *testing.T, engine http.Handler, id string) {
	t.Helper()
	rec := httptest.NewRecorder()
	engine.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/api/v1/pipelines/"+id, nil))
	var body struct {
		Code int
		Data map[string]any
	}
	want, err := pipeline.LoadBuiltinDSL(id)
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil || rec.Code != http.StatusOK || body.Code != 0 || len(body.Data) != 1 || !reflect.DeepEqual(body.Data["dsl"], want) {
		t.Errorf("invalid builtin definition for %s: status=%d code=%d err=%v", id, rec.Code, body.Code, err)
	}
}
