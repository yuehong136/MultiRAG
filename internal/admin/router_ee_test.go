package admin

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
)

// Every route from the enterprise registration must run the real admin
// middleware. Exercise verbs as well as static and parameterized paths.
func TestEnterpriseRouterRegistration(t *testing.T) {
	r := NewRouter(&Handler{})
	app := gin.New()
	r.Setup(app)
	group := gin.New()
	RegisterEERouter(group.Group("/api/v1/admin"), r)
	actual := make(map[string]string)
	for _, route := range app.Routes() {
		actual[route.Method+" "+route.Path] = route.Handler
	}
	for _, route := range group.Routes() {
		key := route.Method + " " + route.Path
		if actual[key] != route.Handler {
			t.Errorf("missing or misrouted %s", key)
		}
		path := strings.Split(route.Path, "/")
		for i, segment := range path {
			if strings.HasPrefix(segment, ":") || strings.HasPrefix(segment, "*") {
				path[i] = "fixture"
			}
		}
		w := httptest.NewRecorder()
		app.ServeHTTP(w, httptest.NewRequest(route.Method, strings.Join(path, "/"), nil))
		if w.Code != http.StatusUnauthorized {
			t.Errorf("anonymous %s: %d", key, w.Code)
		}
	}
	for path, handler := range map[string]string{
		"GET /roles": "ListRoles", "GET /users/plan/summary": "ShowUsersPlanSummary",
		"GET /providers/:provider_name/instances": "ListModelInstances",
		"GET /ingestion/tasks/summary":            "ShowIngestionTasksSummary",
		"POST /users/:username/keys":              "GenerateUserAPIKey",
		"POST /users/:username/tokens":            "GenerateUserAPIToken",
		"GET /logs":                               "ListLogs",
		"GET /stats/token":                        "GetTokenStats", "GET /stats/token/users": "GetTokenUsersStats", "GET /stats/token/summary": "GetTokenStatsSummary",
	} {
		verb, suffix, _ := strings.Cut(path, " ")
		got := actual[verb+" /api/v1/admin"+suffix]
		if !strings.HasSuffix(got, "."+handler+"-fm") {
			t.Errorf("handler for %s: %q", path, got)
		}
	}
}

func TestCommunityLicenseHandlersReportUnsupported(t *testing.T) {
	router := gin.New()
	RegisterEERouter(router.Group("/api/v1/admin"), NewRouter(&Handler{}))
	for _, endpoint := range []string{"GET /fingerprint", "GET /license", "POST /license", "POST /license/config"} {
		method, path, _ := strings.Cut(endpoint, " ")
		recorder := httptest.NewRecorder()
		router.ServeHTTP(recorder, httptest.NewRequest(method, "/api/v1/admin"+path, nil))
		if recorder.Code != http.StatusNotImplemented || !strings.Contains(recorder.Body.String(), "method not implemented") {
			t.Errorf("%s returned %d %s", endpoint, recorder.Code, recorder.Body)
		}
	}
}
