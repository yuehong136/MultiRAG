package router

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/handler"
)

func TestEnterpriseCallbackRegistration(t *testing.T) {
	r := &Router{authHandler: handler.NewAuthHandler()}
	app := gin.New()
	r.Setup(app)
	group := gin.New()
	RegisterEENoAuthRouter(group.Group("/api/v1"), r)
	actual := map[string]string{}
	for _, route := range app.Routes() {
		actual[route.Method+" "+route.Path] = route.Handler
	}
	for _, route := range group.Routes() {
		key := route.Method + " " + route.Path
		if actual[key] != route.Handler {
			t.Error("missing or misrouted", key)
		}
	}
	for _, channel := range []string{"github", "lark", "configured"} {
		w := httptest.NewRecorder()
		app.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/api/v1/auth/oauth/"+channel+"/callback?code=private", nil))
		cookies := w.Result().Cookies()
		if w.Code != http.StatusFound || w.Header().Get("Location") != "/?error=invalid_state" || len(cookies) != 1 || cookies[0].MaxAge >= 0 || !cookies[0].HttpOnly || !cookies[0].Secure {
			t.Fatalf("%s callback failed to clear state on invalid request: %d", channel, w.Code)
		}
	}
}
