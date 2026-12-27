package admin

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/gin-gonic/gin"
)

func TestEnterpriseKeysAreProtected(t *testing.T) {
	app := gin.New()
	NewRouter(&Handler{}).Setup(app)
	for _, url := range []string{"/api/v1/admin/users/alice/keys", "/api/v1/admin/users/alice/tokens"} {
		r := httptest.NewRecorder()
		app.ServeHTTP(r, httptest.NewRequest(http.MethodGet, url, nil))
		if r.Code != http.StatusUnauthorized {
			t.Errorf("GET %s: %d", url, r.Code)
		}
	}
}
