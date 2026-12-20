package router

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/handler"
	"multirag/internal/service"
)

func TestComponentsRouteRequiresAuthentication(t *testing.T) {
	app := gin.New()
	r := &Router{authHandler: handler.NewAuthHandler(), componentsHandler: handler.NewComponentsHandler(service.NewComponentsService())}
	r.Setup(app)
	for _, url := range []string{"/api/v1/components", "/api/v1/components?category=ingestion"} {
		w := httptest.NewRecorder()
		app.ServeHTTP(w, httptest.NewRequest("GET", url, nil))
		if w.Code != http.StatusUnauthorized {
			t.Fatalf("%s: %d", url, w.Code)
		}
	}
}
