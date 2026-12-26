package router

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/gin-gonic/gin"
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
			Data []pipeline.BuiltinPipeline
		}
		if err := json.Unmarshal(rec.Body.Bytes(), &result); err != nil {
			t.Fatal(err)
		}
		if suffix == "?type=user" {
			if rec.Code != 400 || result.Code != 400 || len(result.Data) != 0 {
				t.Fatal("unsupported catalog type accepted")
			}
			continue
		}
		if rec.Code != 200 || result.Code != 0 || len(result.Data) != 14 {
			t.Fatalf("status=%d code=%d count=%d", rec.Code, result.Code, len(result.Data))
		}
		for _, row := range result.Data {
			if row.ParserID == "naive" || row.Title == "" || !json.Valid(row.DSL) || (!row.Enabled && row.ParserID != "tag") {
				t.Errorf("invalid pipeline %q", row.ParserID)
			}
		}
	}
}
