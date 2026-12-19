package router

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/gin-gonic/gin"

	"multirag/internal/handler"
)

func TestRouterSetupRegistersSearchDatasetRoute(t *testing.T) {
	gin.SetMode(gin.TestMode)

	engine := gin.New()
	r := &Router{
		authHandler:     handler.NewAuthHandler(),
		datasetsHandler: handler.NewDatasetsHandler(nil, nil),
	}
	r.Setup(engine)

	for _, path := range []string{
		"/api/v1/datasets/search",
		"/api/v1/datasets/dataset-1/search",
		"/api/v1/datasets/dataset-1/documents",
		"/api/v1/datasets/dataset-1/documents/document-1/chunks",
	} {
		t.Run(path, func(t *testing.T) {
			resp := httptest.NewRecorder()
			req := httptest.NewRequest(http.MethodPost, path, nil)
			engine.ServeHTTP(resp, req)
			if resp.Code != http.StatusUnauthorized {
				t.Fatalf("POST %s returned %d (%s), want auth middleware rejection before payload validation", path, resp.Code, resp.Body.String())
			}
		})
	}
}
