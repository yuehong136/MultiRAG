//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package handler

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/gin-gonic/gin"

	"gorm.io/gorm"
	"multirag/internal/agent/canvas"
	"multirag/internal/common"
	rediscli "multirag/internal/engine/redis"
	"multirag/internal/entity"
	serverconfig "multirag/internal/server/config"
)

func webhookRedis(t *testing.T) *miniredis.Miniredis {
	t.Helper()
	if rediscli.Get() != nil {
		t.Fatal("webhook test requires its own Redis")
	}
	r := miniredis.RunT(t)
	port, err := strconv.Atoi(r.Port())
	if err != nil {
		t.Fatal(err)
	}
	if err := rediscli.InitWithConfig(t.Context(), serverconfig.RedisConfig{Host: r.Host(), Port: port}); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := rediscli.Close(); err != nil {
			t.Error(err)
		}
	})
	return r
}

// fakeCanvasLoader is a stand-in canvasLoader for webhook tests. It
// returns the canned canvas/run events configured at construction time
// without touching the database. Mirrors the pattern used by
// waitFakeAgentService at internal/handler/agent_wait_for_user_test.go.
type fakeCanvasLoader struct {
	canvas *entity.UserCanvas
	err    error
	events []canvas.RunEvent
}

func (f *fakeCanvasLoader) LoadCanvasByID(_ context.Context, _, _ string) (*entity.UserCanvas, error) {
	if f.err != nil {
		return nil, f.err
	}
	return f.canvas, nil
}

func (f *fakeCanvasLoader) RunAgentWithWebhook(_ context.Context, _ string, _ *entity.UserCanvas, _ map[string]any) (<-chan canvas.RunEvent, error) {
	out := make(chan canvas.RunEvent, len(f.events))
	for _, e := range f.events {
		out <- e
	}
	close(out)
	return out, nil
}

// makeWebhookCanvas builds a minimal canvas with a Begin component
// whose params.mode == "Webhook" and the supplied params map. The
// `params` argument becomes webhook_cfg inside the handler.
func makeWebhookCanvas(id, userID, mode string, params map[string]any) *entity.UserCanvas {
	dsl := map[string]any{
		"components": map[string]any{
			"begin": map[string]any{
				"obj": map[string]any{
					"component_name": "Begin",
					"params": map[string]any{
						"mode":     mode,
						"security": map[string]any{"auth_type": "none", "allow_anonymous": true},
					},
				},
			},
		},
	}
	for k, v := range params {
		dsl["components"].(map[string]any)["begin"].(map[string]any)["obj"].(map[string]any)["params"].(map[string]any)[k] = v
	}
	return &entity.UserCanvas{
		ID:             id,
		UserID:         userID,
		CanvasCategory: "agent_canvas",
		DSL:            entity.JSONMap(dsl),
	}
}

// webhookCtx builds a gin test context with the supplied method/path/body
// and a pre-set "user" so GetUser() returns success.
func webhookCtx(method, path, body, contentType string) (*gin.Context, *httptest.ResponseRecorder) {
	gin.SetMode(gin.TestMode)
	w := httptest.NewRecorder()
	c, _ := gin.CreateTestContext(w)
	var reader *strings.Reader
	if body == "" {
		reader = strings.NewReader("")
	} else {
		reader = strings.NewReader(body)
	}
	c.Request = httptest.NewRequest(method, path, reader)
	if contentType != "" {
		c.Request.Header.Set("Content-Type", contentType)
	}
	c.Set("user", &entity.User{ID: "u-1"})
	return c, w
}

// errBody extracts {code, message} from a 102 envelope response.
func errBody(t *testing.T, body []byte) (int, string) {
	t.Helper()
	var env struct {
		Code    int    `json:"code"`
		Message string `json:"message"`
	}
	if err := json.Unmarshal(body, &env); err != nil {
		t.Fatalf("decode response: %v (body=%s)", err, body)
	}
	return env.Code, env.Message
}

// TestWebhook_RejectsUnknownCanvas pins the 102 "Canvas not found."
// envelope when LoadCanvasByID returns ErrUserCanvasNotFound. This is
// the deliberate divergence from mapAgentError (which would surface 103).
func TestWebhook_RejectsUnknownCanvas(t *testing.T) {
	h := &AgentHandler{loader: &fakeCanvasLoader{err: gorm.ErrRecordNotFound}}
	c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook", `{}`, "application/json")

	h.Webhook(c)

	code, msg := errBody(t, w.Body.Bytes())
	if code != int(common.CodeDataError) {
		t.Errorf("code = %d, want %d (DataError)", code, common.CodeDataError)
	}
	if msg != "Canvas not found." {
		t.Errorf("message = %q, want %q", msg, "Canvas not found.")
	}
}

func TestWebhookRejectsAgentWithIngestionGraph(t *testing.T) {
	cv := makeWebhookCanvas("c1", "u-1", "Webhook", nil)
	cv.CanvasCategory = "agent_canvas"
	cv.DSL["components"].(map[string]any)["file"] = map[string]any{"name": "File"}
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
	c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook", `{}`, "application/json")
	h.Webhook(c)
	if code, msg := errBody(t, w.Body.Bytes()); code != int(common.CodeDataError) || msg != "Dataflow can not be triggered by webhook." {
		t.Fatal(code, msg)
	}
}

func TestWebhook_RejectsDataFlowCanvas(t *testing.T) {
	cv := makeWebhookCanvas("c1", "u-1", "Webhook", nil)
	cv.CanvasCategory = "DataFlow"
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
	c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook", `{}`, "application/json")

	h.Webhook(c)

	code, msg := errBody(t, w.Body.Bytes())
	if code != int(common.CodeDataError) {
		t.Errorf("code = %d, want %d", code, common.CodeDataError)
	}
	if msg != "Dataflow can not be triggered by webhook." {
		t.Errorf("message = %q, want %q", msg, "Dataflow can not be triggered by webhook.")
	}
}

// TestWebhook_RejectsMissingWebhookConfig: DSL has no Begin with
// mode="Webhook".
func TestWebhook_RejectsMissingWebhookConfig(t *testing.T) {
	cv := makeWebhookCanvas("c1", "u-1", "Manual", nil) // wrong mode
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
	c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook", `{}`, "application/json")

	h.Webhook(c)

	code, msg := errBody(t, w.Body.Bytes())
	if code != int(common.CodeDataError) {
		t.Errorf("code = %d, want %d", code, common.CodeDataError)
	}
	if msg != "Webhook not configured for this agent." {
		t.Errorf("message = %q", msg)
	}
}

// TestWebhook_RejectsDisallowedMethod covers the methods list gate.
// methods:["POST"] + a GET request → 102.
func TestWebhook_RejectsDisallowedMethod(t *testing.T) {
	cv := makeWebhookCanvas("c1", "u-1", "Webhook", map[string]any{
		"methods": []any{"POST"},
	})
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
	c, w := webhookCtx("GET", "/api/v1/agents/c1/webhook", ``, "")

	h.Webhook(c)

	code, msg := errBody(t, w.Body.Bytes())
	if code != int(common.CodeDataError) {
		t.Errorf("code = %d, want %d", code, common.CodeDataError)
	}
	want := "HTTP method 'GET' not allowed for this webhook."
	if msg != want {
		t.Errorf("message = %q, want %q", msg, want)
	}
}

// TestWebhook_TokenAuthPasses pins the happy path for token auth.
func TestWebhook_TokenAuthPasses(t *testing.T) {
	webhookRedis(t)
	cv := makeWebhookCanvas("c1", "u-1", "Webhook", map[string]any{
		"security": map[string]any{
			"auth_type": "token",
			"token": map[string]any{
				"token_header": "X-Webhook-Token",
				"token_value":  "s3cret",
			},
		},
		"execution_mode": "Immediately",
		"response": map[string]any{
			"status": 200,
		},
	})
	loader := &fakeCanvasLoader{canvas: cv}
	h := &AgentHandler{loader: loader}
	c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook", `{}`, "application/json")
	c.Request.Header.Set("X-Webhook-Token", "s3cret")

	h.Webhook(c)

	if w.Code != http.StatusOK {
		t.Errorf("status = %d, want 200; body=%s", w.Code, w.Body.String())
	}
}

// TestWebhook_TokenAuthFails: header value mismatch → 102.
func TestWebhook_TokenAuthFails(t *testing.T) {
	webhookRedis(t)
	cv := makeWebhookCanvas("c1", "u-1", "Webhook", map[string]any{
		"security": map[string]any{
			"auth_type": "token",
			"token": map[string]any{
				"token_header": "X-Webhook-Token",
				"token_value":  "s3cret",
			},
		},
	})
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
	c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook", `{}`, "application/json")
	c.Request.Header.Set("X-Webhook-Token", "wrong")

	h.Webhook(c)

	code, msg := errBody(t, w.Body.Bytes())
	if code != int(common.CodeDataError) {
		t.Errorf("code = %d, want %d", code, common.CodeDataError)
	}
	if msg != "Invalid token authentication" {
		t.Errorf("message = %q, want %q", msg, "Invalid token authentication")
	}
}

// TestWebhook_BodySizeLimit: 1kb ceiling + ~2kb Content-Length → 102.
func TestWebhook_BodySizeLimit(t *testing.T) {
	cv := makeWebhookCanvas("c1", "u-1", "Webhook", map[string]any{
		"security": map[string]any{
			"max_body_size": "1kb", "auth_type": "none", "allow_anonymous": true,
		},
	})
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
	c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook",
		strings.Repeat("a", 2048), "text/plain")

	h.Webhook(c)

	code, _ := errBody(t, w.Body.Bytes())
	if code != int(common.CodeDataError) {
		t.Errorf("code = %d, want %d", code, common.CodeDataError)
	}
}

// TestWebhook_BodySizeLimitTooLarge rejects config bugs >10MB.
func TestWebhook_BodySizeLimitTooLarge(t *testing.T) {
	cv := makeWebhookCanvas("c1", "u-1", "Webhook", map[string]any{
		"security": map[string]any{
			"max_body_size": "11mb",
		},
	})
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
	c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook", `{}`, "application/json")

	h.Webhook(c)

	code, msg := errBody(t, w.Body.Bytes())
	if code != int(common.CodeDataError) {
		t.Errorf("code = %d, want %d", code, common.CodeDataError)
	}
	if !strings.Contains(msg, "exceeds maximum") {
		t.Errorf("message = %q, want contains 'exceeds maximum'", msg)
	}
}

// TestWebhook_BasicAuthPasses / TestWebhook_BasicAuthFails exercise the
// HTTP Basic branch.
func TestWebhook_BasicAuthPasses(t *testing.T) {
	webhookRedis(t)
	cv := makeWebhookCanvas("c1", "u-1", "Webhook", map[string]any{
		"security": map[string]any{
			"auth_type": "basic",
			"basic_auth": map[string]any{
				"username": "alice",
				"password": "wonderland",
			},
		},
		"execution_mode": "Immediately",
		"response":       map[string]any{"status": 200},
	})
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
	c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook", `{}`, "application/json")
	c.Request.SetBasicAuth("alice", "wonderland")

	h.Webhook(c)

	if w.Code != http.StatusOK {
		t.Errorf("status = %d, want 200; body=%s", w.Code, w.Body.String())
	}
}

func TestWebhook_BasicAuthFails(t *testing.T) {
	webhookRedis(t)
	cv := makeWebhookCanvas("c1", "u-1", "Webhook", map[string]any{
		"security": map[string]any{
			"auth_type": "basic",
			"basic_auth": map[string]any{
				"username": "alice",
				"password": "wonderland",
			},
		},
	})
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
	c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook", `{}`, "application/json")
	c.Request.SetBasicAuth("alice", "wrong")

	h.Webhook(c)

	code, _ := errBody(t, w.Body.Bytes())
	if code != int(common.CodeDataError) {
		t.Errorf("code = %d, want %d", code, common.CodeDataError)
	}
}

// TestWebhook_SchemaExtractionRequired: missing required field → 102.
func TestWebhook_SchemaExtractionRequired(t *testing.T) {
	webhookRedis(t)
	cv := makeWebhookCanvas("c1", "u-1", "Webhook", map[string]any{
		"schema": map[string]any{
			"query": map[string]any{
				"properties": map[string]any{
					"q": map[string]any{"type": "string"},
				},
				"required": []any{"q"},
			},
		},
		"execution_mode": "Immediately",
		"response":       map[string]any{"status": 200},
	})
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
	c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook?other=v", ``, "")

	h.Webhook(c)

	code, msg := errBody(t, w.Body.Bytes())
	if code != int(common.CodeDataError) {
		t.Errorf("code = %d, want %d", code, common.CodeDataError)
	}
	if !strings.Contains(msg, "missing required field") {
		t.Errorf("message = %q, want contains 'missing required field'", msg)
	}
}

// TestWebhook_SchemaExtractionTypeMismatch: non-numeric in number field.
func TestWebhook_SchemaExtractionTypeMismatch(t *testing.T) {
	webhookRedis(t)
	cv := makeWebhookCanvas("c1", "u-1", "Webhook", map[string]any{
		"schema": map[string]any{
			"body": map[string]any{
				"properties": map[string]any{
					"n": map[string]any{"type": "number"},
				},
				"required": []any{"n"},
			},
		},
		"execution_mode": "Immediately",
		"response":       map[string]any{"status": 200},
	})
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
	c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook", `{"n":"abc"}`, "application/json")

	h.Webhook(c)

	code, msg := errBody(t, w.Body.Bytes())
	if code != int(common.CodeDataError) {
		t.Errorf("code = %d, want %d", code, common.CodeDataError)
	}
	if !strings.Contains(msg, "type mismatch") && !strings.Contains(msg, "auto-cast") {
		t.Errorf("message = %q, want contains 'type mismatch' or 'auto-cast'", msg)
	}
}

// TestWebhook_ImmediatelyReturnsConfiguredStatus confirms the
// Immediately mode returns the configured status code and runs the
// canvas detached.
func TestWebhook_ImmediatelyReturnsConfiguredStatus(t *testing.T) {
	webhookRedis(t)
	cv := makeWebhookCanvas("c1", "u-1", "Webhook", map[string]any{
		"execution_mode": "Immediately",
		"response": map[string]any{
			"status":        201,
			"body_template": `{"ok":true}`,
		},
	})
	loader := &fakeCanvasLoader{
		canvas: cv,
		events: []canvas.RunEvent{
			{Type: "message", Data: `{"content":"hi"}`},
			{Type: "done", Data: ""},
		},
	}
	h := &AgentHandler{loader: loader}
	c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook", `{}`, "application/json")

	h.Webhook(c)

	if w.Code != http.StatusCreated {
		t.Errorf("status = %d, want 201; body=%s", w.Code, w.Body.String())
	}
	if !strings.Contains(w.Body.String(), `"ok":true`) {
		t.Errorf("body = %q, want contains '\"ok\":true'", w.Body.String())
	}
}

// TestWebhook_DefaultModeAggregatesContent covers the non-Immediately
// path: streaming message + message_end events get concatenated.
func TestWebhook_DefaultModeAggregatesContent(t *testing.T) {
	webhookRedis(t)
	cv := makeWebhookCanvas("c1", "u-1", "Webhook", map[string]any{
		"execution_mode": "Streaming",
	})
	loader := &fakeCanvasLoader{
		canvas: cv,
		events: []canvas.RunEvent{
			{Type: "message", Data: `{"content":"hello "}`},
			{Type: "message", Data: `{"content":"world"}`},
			{Type: "message_end", Data: `{"status":200}`},
			{Type: "done", Data: ""},
		},
	}
	h := &AgentHandler{loader: loader}
	c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook", `{}`, "application/json")

	h.Webhook(c)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200; body=%s", w.Code, w.Body.String())
	}
	var body struct {
		Message string `json:"message"`
		Code    int    `json:"code"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
		t.Fatalf("decode: %v", err)
	}
	if body.Message != "hello world" {
		t.Errorf("aggregated message = %q, want %q", body.Message, "hello world")
	}
	if body.Code != 200 {
		t.Errorf("code = %d, want 200", body.Code)
	}
}

// TestWebhook_InvalidResponseStatusRange rejects bad config (status 500).
func TestWebhook_InvalidResponseStatusRange(t *testing.T) {
	webhookRedis(t)
	cv := makeWebhookCanvas("c1", "u-1", "Webhook", map[string]any{
		"execution_mode": "Immediately",
		"response":       map[string]any{"status": 500},
	})
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
	c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook", `{}`, "application/json")

	h.Webhook(c)

	code, msg := errBody(t, w.Body.Bytes())
	if code != int(common.CodeDataError) {
		t.Errorf("code = %d, want %d", code, common.CodeDataError)
	}
	if !strings.Contains(msg, "must be between 200 and 399") {
		t.Errorf("message = %q, want contains 'must be between 200 and 399'", msg)
	}
}

// TestWebhook_FindWebhookBegin_NilDSL ensures the helper is defensive.
func TestWebhook_FindWebhookBegin_NilDSL(t *testing.T) {
	if got := findWebhookBegin(nil); got != nil {
		t.Errorf("findWebhookBegin(nil) = %v, want nil", got)
	}
}

// TestWebhook_FindWebhookBegin_NoComponents covers DSL with no components.
func TestWebhook_FindWebhookBegin_NoComponents(t *testing.T) {
	if got := findWebhookBegin(map[string]any{}); got != nil {
		t.Errorf("findWebhookBegin(empty) = %v, want nil", got)
	}
}

// ---------- Regression tests for issues raised in code review ----------

func TestWebhook_BodySizeStreamBounded(t *testing.T) {
	cv := makeWebhookCanvas("c1", "u-1", "Webhook", map[string]any{
		"security": map[string]any{
			"max_body_size": "1kb", "auth_type": "none", "allow_anonymous": true,
		},
	})
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
	c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook",
		strings.Repeat("a", 2048), "text/plain")

	h.Webhook(c)

	code, msg := errBody(t, w.Body.Bytes())
	if code != int(common.CodeDataError) {
		t.Errorf("envelope code = %d, want %d (CodeDataError)", code, common.CodeDataError)
	}
	// Either message is acceptable — the Content-Length pre-check
	// ("request body too large") OR the MaxBytesReader runtime check
	// ("http: request body too large").
	if !strings.Contains(msg, "body too large") {
		t.Errorf("message = %q, want contains 'body too large'", msg)
	}
}

//
// These three tests cover the behaviour the implementation summary
// claimed but did NOT actually enforce. They ensure the dispatch path
// returns the documented envelope for multipart and content-type
// mismatch cases.

// TestWebhook_MultipartReturns501 pins the contract that
// multipart/form-data uploads are refused with HTTP 501 BEFORE the
// schema-extraction phase runs. Before the fix, the handler silently
// stuffed __multipart_unsupported__ into body and continued; operators
// saw a confusing schema-validation error instead of the documented
// "not implemented" envelope.
func TestWebhook_MultipartReturns501(t *testing.T) {
	webhookRedis(t)
	cv := makeWebhookCanvas("c1", "u-1", "Webhook", map[string]any{
		"execution_mode": "Immediately",
		"response":       map[string]any{"status": 200},
	})
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
	c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook",
		"--boundary\r\nContent-Disposition: form-data; name=\"k\"\r\n\r\nv\r\n--boundary--\r\n",
		"multipart/form-data; boundary=boundary")

	h.Webhook(c)

	if w.Code != http.StatusNotImplemented {
		t.Errorf("status = %d, want 501; body=%s", w.Code, w.Body.String())
	}
	if !strings.Contains(w.Body.String(), "not supported") {
		t.Errorf("body should mention 'not supported', got %q", w.Body.String())
	}
}

func TestWebhook_ContentTypeMismatchReturns102(t *testing.T) {
	webhookRedis(t)
	cv := makeWebhookCanvas("c1", "u-1", "Webhook", map[string]any{
		"content_types":  "application/json",
		"execution_mode": "Immediately",
		"response":       map[string]any{"status": 200},
	})
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
	// text/plain where the config demands application/json.
	c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook", "raw body", "text/plain")

	h.Webhook(c)

	if w.Code != http.StatusOK {
		t.Fatalf("envelope status = %d, want 200 (the envelope itself succeeds; the code field carries 102)", w.Code)
	}
	code, msg := errBody(t, w.Body.Bytes())
	if code != int(common.CodeDataError) {
		t.Errorf("envelope code = %d, want %d (CodeDataError)", code, common.CodeDataError)
	}
	if !strings.Contains(msg, "invalid content-type") || !strings.Contains(msg, "application/json") {
		t.Errorf("message = %q, want contains 'invalid content-type' and 'application/json'", msg)
	}
}

func TestWebhook_ContentTypesEmptyAllowsAnything(t *testing.T) {
	webhookRedis(t)
	cv := makeWebhookCanvas("c1", "u-1", "Webhook", map[string]any{
		// content_types deliberately omitted
		"execution_mode": "Immediately",
		"response":       map[string]any{"status": 200},
	})
	loader := &fakeCanvasLoader{canvas: cv}
	h := &AgentHandler{loader: loader}
	c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook", `{"k":"v"}`, "text/plain")

	h.Webhook(c)

	if w.Code != http.StatusOK {
		t.Errorf("status = %d, want 200; body=%s", w.Code, w.Body.String())
	}
}

func TestWebhook_ContentTypeMissingHeaderRejected(t *testing.T) {
	webhookRedis(t)
	cv := makeWebhookCanvas("c1", "u-1", "Webhook", map[string]any{
		"content_types":  "application/json",
		"execution_mode": "Immediately",
		"response":       map[string]any{"status": 200},
	})
	h := &AgentHandler{loader: &fakeCanvasLoader{canvas: cv}}
	c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook", `{"k":"v"}`, "")
	// ↑ "" content-type means the header is absent. gin will not
	// produce a default Content-Type on a POST so this is a clean
	// "no header" test case.

	h.Webhook(c)

	if w.Code != http.StatusOK {
		t.Fatalf("envelope status = %d, want 200 (the envelope itself succeeds; the code field carries 102)", w.Code)
	}
	code, msg := errBody(t, w.Body.Bytes())
	if code != int(common.CodeDataError) {
		t.Errorf("envelope code = %d, want %d (CodeDataError)", code, common.CodeDataError)
	}
	if !strings.Contains(msg, "invalid content-type") {
		t.Errorf("message = %q, want contains 'invalid content-type'", msg)
	}
	if !strings.Contains(msg, "application/json") {
		t.Errorf("message = %q, want contains 'application/json'", msg)
	}
}

type recordingWebhookLoader struct {
	*fakeCanvasLoader
	payload map[string]any
}

func (f *recordingWebhookLoader) RunAgentWithWebhook(ctx context.Context, userID string, cv *entity.UserCanvas, payload map[string]any) (<-chan canvas.RunEvent, error) {
	f.payload = payload
	return f.fakeCanvasLoader.RunAgentWithWebhook(ctx, userID, cv, payload)
}

func TestWebhookRejectsTruncatedOrInvalidBody(t *testing.T) {
	webhookRedis(t)
	for _, tc := range []struct{ contentType, body string }{
		{"application/json", strings.Repeat(" ", 1001) + "{}"},
		{"application/json", "{"},
		{"application/x-www-form-urlencoded", "field=%ZZ"},
		{"application/x-www-form-urlencoded", "field=" + strings.Repeat("a", 1000)},
	} {
		cv := makeWebhookCanvas("c1", "u-1", "Webhook", map[string]any{"security": map[string]any{"max_body_size": "1kb", "auth_type": "none", "allow_anonymous": true}, "execution_mode": "Streaming"})
		loader := &recordingWebhookLoader{fakeCanvasLoader: &fakeCanvasLoader{canvas: cv}}
		c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook", tc.body, tc.contentType)
		c.Request.ContentLength = -1
		(&AgentHandler{loader: loader}).Webhook(c)
		code, _ := errBody(t, w.Body.Bytes())
		if code != int(common.CodeDataError) || loader.payload != nil {
			t.Fatalf("invalid %s body reached workflow: %s", tc.contentType, w.Body)
		}
	}
}

func TestWebhookSeparatesHeadersAndRequiresCompletion(t *testing.T) {
	webhookRedis(t)
	for _, event := range []string{"workflow_finished", "error", "waiting_for_user", "cancelled", "message"} {
		cv := makeWebhookCanvas("c1", "u-1", "Webhook", map[string]any{"security": map[string]any{"auth_type": "token", "token": map[string]any{"token_header": "X-Hook", "token_value": "secret"}}, "execution_mode": "Streaming"})
		loader := &recordingWebhookLoader{fakeCanvasLoader: &fakeCanvasLoader{canvas: cv, events: []canvas.RunEvent{{Type: event}}}}
		c, w := webhookCtx("POST", "/api/v1/agents/c1/webhook", "{}", "application/json")
		for _, key := range []string{"Authorization", "Cookie", "X-Webhook-Authorization", "X-Hook"} {
			c.Request.Header.Set(key, "secret")
		}
		c.Request.Header.Set("X-Public", "public")
		(&AgentHandler{loader: loader}).Webhook(c)
		data, err := json.Marshal(loader.payload)
		if err != nil || strings.Contains(string(data), "secret") || !strings.Contains(string(data), "public") {
			t.Fatal("webhook leaked or dropped headers")
		}
		var body struct{ Success bool }
		if json.Unmarshal(w.Body.Bytes(), &body) != nil || body.Success != (event == "workflow_finished") {
			t.Fatalf("event %s: %s", event, w.Body)
		}
	}
}

func TestWebhookPlatformAuthAndIPWhitelist(t *testing.T) {
	c := securityCtx(t, "192.0.2.25:443", map[string]string{"X-Forwarded-For": "192.0.2.26", "Authorization": "Bearer platform", "X-Webhook-Authorization": "Basic dTpw"})
	if validateIPWhitelist(c, map[string]any{"ip_whitelist": []any{"192.0.2.26"}}) == nil {
		t.Fatal("untrusted forwarded header allowed")
	}
	if err := validateBasicAuth(c, map[string]any{"basic_auth": map[string]any{"username": "u", "password": "p"}}); err != nil {
		t.Fatal(err)
	}
}

func TestWebhookPersistedDSLNumbers(t *testing.T) {
	status, _, _, err := renderImmediatelyResponse(map[string]any{"status": json.Number("202")})
	if err != nil || status != 202 {
		t.Fatal(status, err)
	}
	if err = validateRateLimit("test", map[string]any{"rate_limit": map[string]any{"limit": json.Number("3"), "per": "invalid"}}); err == nil || !strings.Contains(err.Error(), "rate_limit.per") {
		t.Fatal(err)
	}
}

func TestWebhookExplicitAccessAndTestOwner(t *testing.T) {
	webhookRedis(t)
	for _, test := range []struct {
		path     string
		security any
		message  string
	}{
		{"/webhook", nil, "security is required"},
		{"/webhook", map[string]any{"auth_type": "none"}, "allow_anonymous"},
		{"/webhook/test", map[string]any{"auth_type": "none", "allow_anonymous": true}, "Only the owner"},
	} {
		cv := makeWebhookCanvas("c1", "other", "Webhook", map[string]any{"security": test.security, "execution_mode": "Streaming"})
		loader := &recordingWebhookLoader{fakeCanvasLoader: &fakeCanvasLoader{canvas: cv}}
		c, w := webhookCtx("POST", "/api/v1/agents/c1"+test.path, "{}", "application/json")
		(&AgentHandler{loader: loader}).Webhook(c)
		code, msg := errBody(t, w.Body.Bytes())
		if code != int(common.CodeDataError) || !strings.Contains(msg, test.message) || loader.payload != nil {
			t.Errorf("unexpected webhook outcome %s", w.Body)
		}
	}
}

type webhookContextProbe struct {
	*fakeCanvasLoader
	observed func(context.Context)
}

func (p *webhookContextProbe) RunAgentWithWebhook(ctx context.Context, userID string, cv *entity.UserCanvas, payload map[string]any) (<-chan canvas.RunEvent, error) {
	p.observed(ctx)
	return p.fakeCanvasLoader.RunAgentWithWebhook(ctx, userID, cv, payload)
}

func TestWebhookDetachedKeepsCorrelationAndBoundsLifetime(t *testing.T) {
	type traceKey struct{}
	parent, cancel := context.WithCancel(context.WithValue(t.Context(), traceKey{}, "trace"))
	cancel()
	var seen context.Context
	probe := &webhookContextProbe{fakeCanvasLoader: &fakeCanvasLoader{}, observed: func(ctx context.Context) {
		seen = ctx
		deadline, ok := ctx.Deadline()
		if !ok || time.Until(deadline) > 5*time.Minute || ctx.Err() != nil || ctx.Value(traceKey{}) != "trace" {
			t.Fatal("detached run lost correlation or inherited request cancellation")
		}
	}}
	h := &AgentHandler{loader: probe}
	h.runWebhookDetached(parent, "owner", &entity.UserCanvas{ID: "record"}, nil, false, time.Now())
	if seen == nil || seen.Err() != context.Canceled {
		t.Fatal("detached context not released")
	}
}

func TestWebhookTraceRetainsEventsUntilCancellation(t *testing.T) {
	instance := webhookRedis(t)
	ctx := t.Context()
	start := time.Unix(100, 0)
	key := "webhook-trace-owned-logs"
	stopped, cancel := context.WithCancel(ctx)
	cancel()
	appendWebhookTrace(stopped, "owned", start, canvas.RunEvent{Type: "cancelled"})
	if instance.Exists(key) {
		t.Fatal("cancelled call created a trace")
	}
	appendWebhookTrace(ctx, "owned", start, canvas.RunEvent{Type: "start", MessageID: "first"})
	appendWebhookTrace(ctx, "owned", start, canvas.RunEvent{Type: "end", SessionID: "s"})
	appendWebhookTrace(stopped, "owned", start, canvas.RunEvent{Type: "cancelled"})
	data, err := instance.Get(key)
	if err != nil || instance.TTL(key) != 10*time.Minute {
		t.Fatal("trace missing or ttl changed", err)
	}
	var trace struct {
		Webhooks map[string]struct{ Events []map[string]any }
	}
	if err := json.Unmarshal([]byte(data), &trace); err != nil {
		t.Fatal("expected object, not a quoted JSON string", err)
	}
	events := trace.Webhooks["100"].Events
	if len(events) != 2 || events[0]["message_id"] != "first" || events[1]["session_id"] != "s" || events[1]["event"] != "end" {
		t.Fatal(events)
	}
}
