package handler

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"
)

func TestBindAgentRunRequest(t *testing.T) {
	for _, tc := range []struct {
		name, query, body, wantText, wantVersion, wantRun string
		invalid                                           bool
	}{
		{name: "native body", body: `{"query":"hello","version_id":"revision"}`, wantText: "hello", wantVersion: "revision"},
		{name: "query aliases", query: "?user_input=from+query&version=revision", wantText: "from query", wantVersion: "revision"},
		{name: "nonoverlapping query and body aliases", query: "?version=revision", body: `{"user_input":"text"}`, wantText: "text", wantVersion: "revision"},
		{name: "message", body: `{"message":"text"}`, wantText: "text"},
		{name: "no body", query: "?user_input=hello", wantText: "hello"},
		{name: "existing native resume", body: `{"run_id":"run","interrupt_id":"target","resume":"answer"}`, wantRun: "run"},
		{name: "session query", query: "?session_id=external", body: `{}`, invalid: true},
		{name: "session body", body: `{"session_id":"external"}`, invalid: true},
		{name: "unknown query", query: "?version=one&typo=two", body: `{}`, invalid: true},
		{name: "duplicate arguments", query: "?version=one&version=two", body: `{}`, invalid: true},
		{name: "conflicting revisions", query: "?version=two", body: `{"version_id":"one"}`, invalid: true},
		{name: "duplicate revisions across channels", query: "?version=one", body: `{"version_id":"one"}`, invalid: true},
		{name: "empty revision query", query: "?version=", body: `{}`, invalid: true},
		{name: "multiple body text fields", body: `{"user_input":"","query":"second","message":"third"}`, invalid: true},
		{name: "multiple text fields across channels", query: "?user_input=hello", body: `{"query":"hello"}`, invalid: true},
		{name: "malformed body with query", query: "?user_input=hello", body: `{"message":3}`, invalid: true},
		{name: "resume query override", query: "?user_input=unsafe", body: `{"run_id":"run","interrupt_id":"target","resume":"answer"}`, invalid: true},
		{name: "resume body alias", body: `{"run_id":"run","interrupt_id":"target","resume":"answer","message":"unsafe"}`, invalid: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx, _ := gin.CreateTestContext(httptest.NewRecorder())
			ctx.Request = httptest.NewRequest(http.MethodPost, "/api/v1/agents/id/run"+tc.query, strings.NewReader(tc.body))
			ctx.Request.Header.Set("Content-Type", "application/json")
			req, err := bindAgentRunRequest(ctx)
			if tc.invalid {
				if err == nil {
					t.Fatalf("accepted %+v", req)
				}
				return
			}
			if err != nil || req.Query != tc.wantText || req.VersionID != tc.wantVersion || req.RunID != tc.wantRun {
				t.Fatalf("request=%+v error=%v", req, err)
			}
			if tc.wantRun != "" && (req.InterruptID != "target" || req.Resume != "answer") {
				t.Fatalf("resume binding changed: %+v", req)
			}
		})
	}
}
