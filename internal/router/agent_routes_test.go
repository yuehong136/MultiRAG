package router

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/handler"
	"multirag/internal/service"
)

func TestAgentExecutionRoutesRequireIdentity(t *testing.T) {
	gin.SetMode(gin.TestMode)
	e := gin.New()
	h := handler.NewAgentHandler(service.NewAgentService())
	RegisterAgentExecutionRoutes(e.Group("/api/v1"), h)
	for _, tc := range []struct{ method, path string }{{"POST", "/agents"}, {"GET", "/agents/id"}, {"PUT", "/agents/id"}, {"DELETE", "/agents/id"}, {"POST", "/agents/id/publish"}, {"DELETE", "/agents/id/versions/v"}, {"POST", "/agents/id/run"},
		{"GET", "/agents/attachments/id/download"}, {"GET", "/agents/attachments/id/preview"}, {"GET", "/agents/id/components/id/input-form"}, {"POST", "/agents/id/components/id/debug"},
		{"GET", "/agents/id/webhook"}, {"POST", "/agents/id/webhook"}, {"PUT", "/agents/id/webhook"}, {"PATCH", "/agents/id/webhook"}, {"DELETE", "/agents/id/webhook"},
		{"GET", "/agents/id/webhook/test"}, {"POST", "/agents/id/webhook/test"}, {"PUT", "/agents/id/webhook/test"}, {"PATCH", "/agents/id/webhook/test"}, {"DELETE", "/agents/id/webhook/test"},
	} {
		w := httptest.NewRecorder()
		e.ServeHTTP(w, httptest.NewRequest(tc.method, "/api/v1"+tc.path, bytes.NewBufferString(`{}`)))
		var body struct {
			Code common.ErrorCode `json:"code"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil || body.Code != common.CodeUnauthorized {
			t.Fatalf("%s %s: %d %s (%v)", tc.method, tc.path, w.Code, w.Body.String(), err)
		}
	}
}

func TestAgentExecutionRejectsAmbiguousBodiesBeforeIO(t *testing.T) {
	gin.SetMode(gin.TestMode)
	e := gin.New()
	e.Use(func(c *gin.Context) { c.Set("user", &entity.User{ID: "owner"}); c.Next() })
	RegisterAgentExecutionRoutes(e.Group("/api/v1"), handler.NewAgentHandler(service.NewAgentService()))
	for _, tc := range []struct{ method, path, body string }{
		{"POST", "/agents", "null"},
		{"PUT", "/agents/id", "null"},
		{"POST", "/agents/id/run", `{"session_id":"python-session"}`},
		{"POST", "/agents/id/run", `{} {}`},
		{"POST", "/agents/id/run", `{"query":"a","query":"b"}`},
		{"POST", "/agents/id/run", `{"Query":"a"}`},
		{"POST", "/agents/id/run?session_id=python-session", `{}`},
		{"POST", "/agents/id/run?unknown=wrong", `{}`},
		{"POST", "/agents/id/run?version=one&version=two", `{}`},
		{"POST", "/agents/id/run?version=one", `{"version_id":"one"}`},
		{"POST", "/agents/id/run?user_input=one", `{"query":"one"}`},
		{"POST", "/agents/id/publish", `{"dsl":{}}`},
		{"POST", "/agents", `{"title":"x","dsl":{},"user_id":"other"}`},
	} {
		w := httptest.NewRecorder()
		req := httptest.NewRequest(tc.method, "/api/v1"+tc.path, bytes.NewBufferString(tc.body))
		req.Header.Set("Content-Type", "application/json")
		e.ServeHTTP(w, req)
		var body struct {
			Code common.ErrorCode `json:"code"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil || body.Code != common.CodeArgumentError || w.Code != http.StatusOK {
			t.Fatalf("%s %s %s: %d %s (%v)", tc.method, tc.path, tc.body, w.Code, w.Body.String(), err)
		}
	}
}

func TestAgentExecutionRetiredRunDelete(t *testing.T) {
	engine := gin.New()
	RegisterAgentExecutionRoutes(engine.Group("/api/v1"), handler.NewAgentHandler(service.NewAgentService()))
	for _, body := range []string{`{"run_id":"x","agent_id":"other"}`, `{"run_id":"12345678901234567890123456789012"}`} {
		w := httptest.NewRecorder()
		engine.ServeHTTP(w, httptest.NewRequest(http.MethodDelete, "/api/v1/agents/id/run", bytes.NewBufferString(body)))
		if w.Code != http.StatusNotFound {
			t.Fatalf("retired cancel endpoint returned %d", w.Code)
		}
	}
}
