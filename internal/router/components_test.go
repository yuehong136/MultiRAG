package router

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"

	"multirag/internal/handler"
	_ "multirag/internal/ingestion/wire" // Load the same component registry as the server.
	"multirag/internal/service"
)

func TestComponentsRouteRequiresAuthentication(t *testing.T) {
	app := gin.New()
	r := &Router{authHandler: handler.NewAuthHandler()}
	r.Setup(app)
	for _, url := range []string{"/api/v1/components", "/api/v1/components?category=ingestion"} {
		w := httptest.NewRecorder()
		app.ServeHTTP(w, httptest.NewRequest("GET", url, nil))
		if w.Code != http.StatusUnauthorized {
			t.Fatalf("%s: %d", url, w.Code)
		}
	}
}

func TestComponentsCatalogScope(t *testing.T) {
	f := newChatRESTFixture(t)
	app := gin.New()
	f.router.Setup(app)
	query := func(token, category string, want int) []service.ComponentDescriptor {
		t.Helper()
		req := httptest.NewRequest(http.MethodGet, "/api/v1/components?category="+category, nil)
		req.Header.Set("Authorization", "Bearer "+token)
		rec := httptest.NewRecorder()
		app.ServeHTTP(rec, req)
		var body struct {
			Code *int
			Data []service.ComponentDescriptor
		}
		if rec.Code != want || json.Unmarshal(rec.Body.Bytes(), &body) != nil || body.Code == nil || (*body.Code == 0) != (want == http.StatusOK) {
			t.Fatalf("category %s: HTTP %d, want %d", category, rec.Code, want)
		}
		return body.Data
	}
	query(f.beta, "agent", http.StatusUnauthorized)
	query(f.jwt, "agent,unknown", http.StatusBadRequest)
	for category, required := range map[string]string{"ingestion": "parser", "agent": "llm"} {
		rows := query(f.key, category+"&category="+category, http.StatusOK)
		found := false
		for i, row := range rows {
			if row.Category != category || row.Name == "" || row.Inputs == nil || row.Outputs == nil || i > 0 && row.Name <= rows[i-1].Name {
				t.Fatalf("invalid %s descriptor %q", category, row.Name)
			}
			found = found || strings.EqualFold(row.Name, required)
		}
		if !found {
			t.Errorf("%s missing from %s", required, category)
		}
	}
}
