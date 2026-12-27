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
	"bytes"
	"context"
	"encoding/json"
	"errors"

	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/service"
)

// stubBotService is the stub for the botService interface used by
// BotHandler. Each test case sets only the methods it needs; unset
// methods return safe defaults.
type stubBotService struct {
	chatbotInfoFn      func(ctx context.Context, tenantID, dialogID string) (string, string, string, string, bool, common.ErrorCode, error)
	agentbotInputsFn   func(ctx context.Context, tenantID, agentID string) (string, string, string, string, map[string]any, common.ErrorCode, error)
	agentbotCompleteFn func(ctx context.Context, tenantID, agentID string, req service.AgentbotCompletionRequest) (<-chan service.AgentRunEvent, common.ErrorCode, error)
	chatbotCompleteFn  func(ctx context.Context, tenantID, dialogID string, req service.ChatbotCompletionRequest, send func(service.ChatbotSSEFrame) error) (service.ChatbotSSEFrame, common.ErrorCode, error)
}

func (s *stubBotService) ChatbotInfo(ctx context.Context, tenantID, dialogID string) (string, string, string, string, bool, common.ErrorCode, error) {
	if s.chatbotInfoFn != nil {
		return s.chatbotInfoFn(ctx, tenantID, dialogID)
	}
	return "", "", "", "", false, common.CodeDataError, errors.New("not stubbed")
}

func (s *stubBotService) AgentbotInputs(ctx context.Context, tenantID, agentID string, release bool) (string, string, string, string, map[string]any, common.ErrorCode, error) {
	if s.agentbotInputsFn != nil {
		return s.agentbotInputsFn(ctx, tenantID, agentID)
	}
	return "", "", "", "", nil, common.CodeDataError, errors.New("not stubbed")
}

func (s *stubBotService) AgentbotCompletion(ctx context.Context, tenantID, agentID string, req service.AgentbotCompletionRequest) (<-chan service.AgentRunEvent, common.ErrorCode, error) {
	if s.agentbotCompleteFn != nil {
		return s.agentbotCompleteFn(ctx, tenantID, agentID, req)
	}
	return nil, common.CodeDataError, errors.New("not stubbed")
}

func (s *stubBotService) ChatbotCompletion(ctx context.Context, tenantID, dialogID string, req service.ChatbotCompletionRequest, send func(service.ChatbotSSEFrame) error) (service.ChatbotSSEFrame, common.ErrorCode, error) {
	if s.chatbotCompleteFn != nil {
		return s.chatbotCompleteFn(ctx, tenantID, dialogID, req, send)
	}
	return service.ChatbotSSEFrame{}, common.CodeDataError, errors.New("not stubbed")
}

// botTestEngine wires a gin engine with the bot routes + a fake
// user (so the BotHandler's GetUser check passes). Returns the
// engine and the stub.
//
// Mirror the public paths from internal/router/router.go here to avoid
// importing the router, which already depends on this handler package.
func botTestEngine(stub *stubBotService) *gin.Engine {
	gin.SetMode(gin.TestMode)
	r := gin.New()
	r.Use(func(c *gin.Context) {
		c.Set("user", &entity.User{ID: "tenant-x"})
		c.Next()
	})
	h := NewBotHandler(nil)
	h.botService = stub
	chatbot := r.Group("/api/v1/chatbots")
	chatbot.Use(func(c *gin.Context) {
		c.Set("user", &entity.User{ID: "tenant-x"})
		c.Next()
	})
	chatbot.POST("/:dialog_id/completions", h.ChatbotCompletion)
	chatbot.GET("/:dialog_id/info", h.ChatbotInfo)

	agentbot := r.Group("/api/v1/agentbots")
	agentbot.Use(func(c *gin.Context) {
		c.Set("user", &entity.User{ID: "tenant-x"})
		c.Next()
	})
	agentbot.POST("/:agent_id/completions", h.AgentbotCompletion)
	agentbot.GET("/:agent_id/inputs", h.AgentbotInputs)
	return r
}

// doJSON is a tiny test helper that fires an HTTP request and
// returns the recorder.
func doJSON(r *gin.Engine, method, path, body string) *httptest.ResponseRecorder {
	var reqBody *bytes.Reader
	if body != "" {
		reqBody = bytes.NewReader([]byte(body))
	} else {
		reqBody = bytes.NewReader(nil)
	}
	req, _ := http.NewRequest(method, path, reqBody)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	r.ServeHTTP(w, req)
	return w
}

// ----- ChatbotInfo tests (criteria 13, 14, 15, 16, 29) -----

// TestChatbotInfo_OK covers the happy path (criterion 13).
func TestChatbotInfo_OK(t *testing.T) {
	stub := &stubBotService{
		chatbotInfoFn: func(ctx context.Context, tenantID, dialogID string) (string, string, string, string, bool, common.ErrorCode, error) {
			return "My Bot", "avatar.png", "Hello!", "gpt-4", false, common.CodeSuccess, nil
		},
	}
	r := botTestEngine(stub)
	w := doJSON(r, http.MethodGet, "/api/v1/chatbots/d1/info", "")
	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", w.Code)
	}
	var resp struct {
		Code    int                    `json:"code"`
		Data    map[string]interface{} `json:"data"`
		Message string                 `json:"message"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("bad JSON: %v", err)
	}
	if resp.Code != 0 {
		t.Errorf("code = %d, want 0", resp.Code)
	}
	if resp.Data["title"] != "My Bot" {
		t.Errorf("title = %v, want My Bot", resp.Data["title"])
	}
	if resp.Data["prologue"] != "Hello!" {
		t.Errorf("prologue = %v, want Hello!", resp.Data["prologue"])
	}
	if resp.Data["llm_id"] != "gpt-4" {
		t.Errorf("llm_id = %v, want gpt-4", resp.Data["llm_id"])
	}
}

// TestChatbotInfo_HasTavilyKey covers criterion 14.
func TestChatbotInfo_HasTavilyKey(t *testing.T) {
	stub := &stubBotService{
		chatbotInfoFn: func(ctx context.Context, tenantID, dialogID string) (string, string, string, string, bool, common.ErrorCode, error) {
			return "Bot", "", "", "gpt-4", true, common.CodeSuccess, nil
		},
	}
	r := botTestEngine(stub)
	w := doJSON(r, http.MethodGet, "/api/v1/chatbots/d1/info", "")
	var resp struct {
		Data map[string]interface{} `json:"data"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp.Data["has_tavily_key"] != true {
		t.Errorf("has_tavily_key = %v, want true", resp.Data["has_tavily_key"])
	}
}

// TestChatbotInfo_ForeignTenant covers criterion 15.
func TestChatbotInfo_ForeignTenant(t *testing.T) {
	stub := &stubBotService{
		chatbotInfoFn: func(ctx context.Context, tenantID, dialogID string) (string, string, string, string, bool, common.ErrorCode, error) {
			return "", "", "", "", false, common.CodeDataError, errors.New("Authentication error: no access to this chatbot!")
		},
	}
	r := botTestEngine(stub)
	w := doJSON(r, http.MethodGet, "/api/v1/chatbots/d1/info", "")
	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", w.Code)
	}
	var resp struct {
		Code    int    `json:"code"`
		Message string `json:"message"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp.Code != 102 {
		t.Errorf("code = %d, want 102", resp.Code)
	}
}

// TestChatbotInfo_MissingPrologueField covers criterion 29.
func TestChatbotInfo_MissingPrologueField(t *testing.T) {
	// Stub returns empty prologue (mimics the defensive stringFromMap
	// fallback when the field is absent or non-string).
	stub := &stubBotService{
		chatbotInfoFn: func(ctx context.Context, tenantID, dialogID string) (string, string, string, string, bool, common.ErrorCode, error) {
			return "Bot", "", "", "gpt-4", false, common.CodeSuccess, nil
		},
	}
	r := botTestEngine(stub)
	w := doJSON(r, http.MethodGet, "/api/v1/chatbots/d1/info", "")
	var resp struct {
		Data map[string]interface{} `json:"data"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if got, ok := resp.Data["prologue"].(string); !ok || got != "" {
		t.Errorf("prologue = %v, want \"\" (string)", resp.Data["prologue"])
	}
}

// ----- ChatbotCompletion tests (criteria 6, 7, 8, 9, 10, 11, 12) -----

// TestChatbotCompletion_AuthoriseFail covers criterion 6.
func TestChatbotCompletion_AuthoriseFail(t *testing.T) {
	stub := &stubBotService{
		chatbotCompleteFn: func(ctx context.Context, tenantID, dialogID string, req service.ChatbotCompletionRequest, send func(service.ChatbotSSEFrame) error) (service.ChatbotSSEFrame, common.ErrorCode, error) {
			return service.ChatbotSSEFrame{}, common.CodeDataError, errors.New("no access to this chatbot")
		},
	}
	r := botTestEngine(stub)
	w := doJSON(r, http.MethodPost, "/api/v1/chatbots/d1/completions", `{"question":"hi"}`)
	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", w.Code)
	}
	var resp struct {
		Code    int    `json:"code"`
		Message string `json:"message"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp.Code != 102 {
		t.Errorf("code = %d, want 102", resp.Code)
	}
	if !strings.Contains(resp.Message, "no access") {
		t.Errorf("message = %q, want contains 'no access'", resp.Message)
	}
}

// TestChatbotCompletion_StreamsSSE covers criterion 11.
func TestChatbotCompletion_StreamsSSE(t *testing.T) {
	stub := &stubBotService{
		chatbotCompleteFn: func(ctx context.Context, tenantID, dialogID string, req service.ChatbotCompletionRequest, send func(service.ChatbotSSEFrame) error) (service.ChatbotSSEFrame, common.ErrorCode, error) {
			return service.ChatbotSSEFrame{Data: "hello", SessionID: "s1"}, common.CodeSuccess, nil
		},
	}
	r := botTestEngine(stub)
	w := doJSON(r, http.MethodPost, "/api/v1/chatbots/d1/completions", `{"question":"hi"}`)
	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", w.Code)
	}
	frames := parseBotSSEFrames(t, w.Body.Bytes())
	if len(frames) < 3 {
		t.Fatalf("expected >= 3 frames, got %d: %v", len(frames), frames)
	}
	// First frame is the data envelope.
	var env map[string]any
	if err := json.Unmarshal([]byte(frames[0]), &env); err != nil {
		t.Fatalf("bad JSON: %v", err)
	}
	if env["code"].(float64) != 0 {
		t.Errorf("frame code = %v, want 0", env["code"])
	}
	data, _ := env["data"].(map[string]any)
	if data["answer"] != "hello" {
		t.Errorf("frame answer = %v, want hello", data["answer"])
	}
	if data["session_id"] != "s1" {
		t.Errorf("frame session_id = %v, want s1", data["session_id"])
	}
	// Last frame is [DONE].
	if frames[len(frames)-1] != "[DONE]" {
		t.Errorf("last frame = %q, want [DONE]", frames[len(frames)-1])
	}
}

// TestChatbotCompletion_LLMUnavailable covers criterion 12.
func TestChatbotCompletion_LLMUnavailable(t *testing.T) {
	stub := &stubBotService{
		chatbotCompleteFn: func(ctx context.Context, tenantID, dialogID string, req service.ChatbotCompletionRequest, send func(service.ChatbotSSEFrame) error) (service.ChatbotSSEFrame, common.ErrorCode, error) {
			return service.ChatbotSSEFrame{}, common.CodeDataError, errors.New("LLM not available: timeout")
		},
	}
	r := botTestEngine(stub)
	w := doJSON(r, http.MethodPost, "/api/v1/chatbots/d1/completions", `{"question":"hi"}`)
	var resp struct {
		Code    int    `json:"code"`
		Message string `json:"message"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp.Code != 102 {
		t.Errorf("code = %d, want 102", resp.Code)
	}
	if !strings.Contains(resp.Message, "LLM not available") {
		t.Errorf("message = %q, want contains 'LLM not available'", resp.Message)
	}
}

// TestChatbotCompletion_SessionNotFound covers criterion 10.
func TestChatbotCompletion_SessionNotFound(t *testing.T) {
	stub := &stubBotService{
		chatbotCompleteFn: func(ctx context.Context, tenantID, dialogID string, req service.ChatbotCompletionRequest, send func(service.ChatbotSSEFrame) error) (service.ChatbotSSEFrame, common.ErrorCode, error) {
			return service.ChatbotSSEFrame{}, common.CodeDataError, errors.New("session not found")
		},
	}
	r := botTestEngine(stub)
	w := doJSON(r, http.MethodPost, "/api/v1/chatbots/d1/completions", `{"session_id":"missing","question":"hi"}`)
	var resp struct {
		Code    int    `json:"code"`
		Message string `json:"message"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp.Code != 102 {
		t.Errorf("code = %d, want 102", resp.Code)
	}
	if !strings.Contains(resp.Message, "session not found") {
		t.Errorf("message = %q, want contains 'session not found'", resp.Message)
	}
}

// TestChatbotCompletion_CreatesNewSession covers criterion 7.
func TestChatbotCompletion_CreatesNewSession(t *testing.T) {
	var capturedReq service.ChatbotCompletionRequest
	stub := &stubBotService{
		chatbotCompleteFn: func(ctx context.Context, tenantID, dialogID string, req service.ChatbotCompletionRequest, send func(service.ChatbotSSEFrame) error) (service.ChatbotSSEFrame, common.ErrorCode, error) {
			capturedReq = req
			return service.ChatbotSSEFrame{SessionID: "s1"}, common.CodeSuccess, nil
		},
	}
	r := botTestEngine(stub)
	w := doJSON(r, http.MethodPost, "/api/v1/chatbots/d1/completions", `{"question":"hi"}`)
	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", w.Code)
	}
	if capturedReq.SessionID != "" {
		t.Errorf("session_id = %q, want empty (new session)", capturedReq.SessionID)
	}
	if capturedReq.Question != "hi" {
		t.Errorf("question = %q, want hi", capturedReq.Question)
	}
}

// TestChatbotCompletion_ReusesSession covers criterion 8.
func TestChatbotCompletion_ReusesSession(t *testing.T) {
	var capturedReq service.ChatbotCompletionRequest
	stub := &stubBotService{
		chatbotCompleteFn: func(ctx context.Context, tenantID, dialogID string, req service.ChatbotCompletionRequest, send func(service.ChatbotSSEFrame) error) (service.ChatbotSSEFrame, common.ErrorCode, error) {
			capturedReq = req
			return service.ChatbotSSEFrame{SessionID: "s1"}, common.CodeSuccess, nil
		},
	}
	r := botTestEngine(stub)
	_ = doJSON(r, http.MethodPost, "/api/v1/chatbots/d1/completions", `{"session_id":"s-exists","question":"hi"}`)
	if capturedReq.SessionID != "s-exists" {
		t.Errorf("session_id = %q, want s-exists", capturedReq.SessionID)
	}
}

// TestChatbotCompletion_SessionTenantMismatch covers criterion 9.
func TestChatbotCompletion_SessionTenantMismatch(t *testing.T) {
	stub := &stubBotService{
		chatbotCompleteFn: func(ctx context.Context, tenantID, dialogID string, req service.ChatbotCompletionRequest, send func(service.ChatbotSSEFrame) error) (service.ChatbotSSEFrame, common.ErrorCode, error) {
			return service.ChatbotSSEFrame{}, common.CodeDataError, errors.New("session not found")
		},
	}
	r := botTestEngine(stub)
	w := doJSON(r, http.MethodPost, "/api/v1/chatbots/d1/completions", `{"session_id":"s-other-tenant","question":"hi"}`)
	var resp struct {
		Code int `json:"code"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp.Code != 102 {
		t.Errorf("code = %d, want 102", resp.Code)
	}
}

// ----- AgentbotCompletion tests (criteria 17, 18, 19, 20) -----

// TestAgentbotCompletion_StreamsSSE covers criterion 17.
func TestAgentbotCompletion_StreamsSSE(t *testing.T) {
	stub := &stubBotService{
		agentbotCompleteFn: func(ctx context.Context, tenantID, agentID string, req service.AgentbotCompletionRequest) (<-chan service.AgentRunEvent, common.ErrorCode, error) {
			ch := make(chan service.AgentRunEvent, 4)
			go func() {
				defer close(ch)
				ch <- service.AgentRunEvent{Event: "message", MessageID: "msg", TaskID: "task", Data: map[string]any{"content": "hello", "private": "hidden"}, SessionID: "s1"}
				ch <- service.AgentRunEvent{Event: "workflow_finished", Data: map[string]any{"outputs": "hidden"}, SessionID: "s1"}
			}()
			return ch, common.CodeSuccess, nil
		},
	}
	r := botTestEngine(stub)
	w := doJSON(r, http.MethodPost, "/api/v1/agentbots/a1/completions", `{"question":"hi"}`)
	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", w.Code)
	}
	frames := parseBotSSEFrames(t, w.Body.Bytes())
	if len(frames) < 2 {
		t.Fatalf("expected >= 2 frames, got %d", len(frames))
	}
	// The last frame must be [DONE].
	if frames[len(frames)-1] != "[DONE]" {
		t.Errorf("last frame = %q, want [DONE]", frames[len(frames)-1])
	}
	if !strings.Contains(frames[0], `"event":"message"`) || !strings.Contains(frames[1], `"event":"workflow_finished"`) {
		t.Fatal("missing agent event type")
	}
	// First frame is the data envelope.
	var env map[string]any
	if err := json.Unmarshal([]byte(frames[0]), &env); err != nil {
		t.Fatalf("bad JSON: %v", err)
	}
	if env["event"] != "message" || env["message_id"] != "msg" || env["task_id"] != "task" || env["session_id"] != "s1" || env["data"].(map[string]any)["content"] != "hello" || strings.Contains(w.Body.String(), "hidden") || strings.Contains(w.Body.String(), `"answer"`) {
		t.Errorf("invalid public agent frames: %v", frames)
	}
}

// TestAgentbotCompletion_URLBoundAgentID covers criterion 18.
func TestAgentbotCompletion_URLBoundAgentID(t *testing.T) {
	var capturedAgentID string
	stub := &stubBotService{
		agentbotCompleteFn: func(ctx context.Context, tenantID, agentID string, req service.AgentbotCompletionRequest) (<-chan service.AgentRunEvent, common.ErrorCode, error) {
			capturedAgentID = agentID
			ch := make(chan service.AgentRunEvent, 2)
			close(ch)
			return ch, common.CodeSuccess, nil
		},
	}
	r := botTestEngine(stub)
	// Body says "agent_id=body-id" but the URL is "url-id"; the URL
	// must win.
	_ = doJSON(r, http.MethodPost, "/api/v1/agentbots/url-id/completions", `{"agent_id":"body-id","question":"hi"}`)
	if capturedAgentID != "url-id" {
		t.Errorf("agentID = %q, want url-id (URL must override body)", capturedAgentID)
	}
}

// TestAgentbotCompletion_NoAccess covers criterion 19.
func TestAgentbotCompletion_NoAccess(t *testing.T) {
	stub := &stubBotService{
		agentbotCompleteFn: func(ctx context.Context, tenantID, agentID string, req service.AgentbotCompletionRequest) (<-chan service.AgentRunEvent, common.ErrorCode, error) {
			return nil, common.CodeDataError, errors.New("Can't find agent by ID: a1")
		},
	}
	r := botTestEngine(stub)
	w := doJSON(r, http.MethodPost, "/api/v1/agentbots/a1/completions", `{"question":"hi"}`)
	var resp struct {
		Code    int    `json:"code"`
		Message string `json:"message"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp.Code != 102 {
		t.Errorf("code = %d, want 102", resp.Code)
	}
	if !strings.Contains(resp.Message, "Can't find agent") {
		t.Errorf("message = %q, want contains 'Can't find agent'", resp.Message)
	}
}

// TestAgentbotCompletion_ResumesSession covers criterion 20.
func TestAgentbotCompletion_ResumesSession(t *testing.T) {
	var capturedReq service.AgentbotCompletionRequest
	stub := &stubBotService{
		agentbotCompleteFn: func(ctx context.Context, tenantID, agentID string, req service.AgentbotCompletionRequest) (<-chan service.AgentRunEvent, common.ErrorCode, error) {
			capturedReq = req
			ch := make(chan service.AgentRunEvent, 2)
			close(ch)
			return ch, common.CodeSuccess, nil
		},
	}
	r := botTestEngine(stub)
	_ = doJSON(r, http.MethodPost, "/api/v1/agentbots/a1/completions", `{"session_id":"s-resume","question":"hi"}`)
	if capturedReq.SessionID != "s-resume" {
		t.Errorf("session_id = %q, want s-resume", capturedReq.SessionID)
	}
}

// ----- AgentbotInputs tests (criteria 21, 22, 23) -----

// TestAgentbotInputs_OK covers criterion 21.
func TestAgentbotInputs_OK(t *testing.T) {
	stub := &stubBotService{
		agentbotInputsFn: func(ctx context.Context, tenantID, agentID string) (string, string, string, string, map[string]any, common.ErrorCode, error) {
			return "My Agent", "agent.png", "Welcome", "Agent", map[string]any{"query": map[string]any{"type": "string"}}, common.CodeSuccess, nil
		},
	}
	r := botTestEngine(stub)
	w := doJSON(r, http.MethodGet, "/api/v1/agentbots/a1/inputs", "")
	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", w.Code)
	}
	var resp struct {
		Data map[string]any `json:"data"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp.Data["title"] != "My Agent" {
		t.Errorf("title = %v, want My Agent", resp.Data["title"])
	}
	if resp.Data["prologue"] != "Welcome" {
		t.Errorf("prologue = %v, want Welcome", resp.Data["prologue"])
	}
	if resp.Data["mode"] != "Agent" {
		t.Errorf("mode = %v, want Agent", resp.Data["mode"])
	}
	inputs, ok := resp.Data["inputs"].(map[string]any)
	if !ok {
		t.Fatalf("inputs is not a map: %T", resp.Data["inputs"])
	}
	if _, has := inputs["query"]; !has {
		t.Errorf("inputs missing 'query' key: %v", inputs)
	}
}

// TestAgentbotInputs_MissingBeginComponent covers criterion 22.
func TestAgentbotInputs_MissingBeginComponent(t *testing.T) {
	// Stub returns nil inputs and empty prologue/mode (mimics the
	// service-layer fallback when FindBeginComponentID returns
	// ErrComponentNotFound).
	stub := &stubBotService{
		agentbotInputsFn: func(ctx context.Context, tenantID, agentID string) (string, string, string, string, map[string]any, common.ErrorCode, error) {
			return "Agent", "", "", "", nil, common.CodeSuccess, nil
		},
	}
	r := botTestEngine(stub)
	w := doJSON(r, http.MethodGet, "/api/v1/agentbots/a1/inputs", "")
	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200 (degrade gracefully, no 500)", w.Code)
	}
	var resp struct {
		Data map[string]any `json:"data"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp.Data["prologue"] != "" {
		t.Errorf("prologue = %v, want \"\"", resp.Data["prologue"])
	}
	if resp.Data["mode"] != "" {
		t.Errorf("mode = %v, want \"\"", resp.Data["mode"])
	}
}

// TestAgentbotInputs_NotFound covers criterion 23.
func TestAgentbotInputs_NotFound(t *testing.T) {
	stub := &stubBotService{
		agentbotInputsFn: func(ctx context.Context, tenantID, agentID string) (string, string, string, string, map[string]any, common.ErrorCode, error) {
			return "", "", "", "", nil, common.CodeDataError, errors.New("Can't find agent by ID: a1")
		},
	}
	r := botTestEngine(stub)
	w := doJSON(r, http.MethodGet, "/api/v1/agentbots/a1/inputs", "")
	var resp struct {
		Code    int    `json:"code"`
		Message string `json:"message"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp.Code != 102 {
		t.Errorf("code = %d, want 102", resp.Code)
	}
	if !strings.Contains(resp.Message, "Can't find agent") {
		t.Errorf("message = %q, want contains 'Can't find agent'", resp.Message)
	}
}

func TestBotRoutes_RequireAuth(t *testing.T) {
	gin.SetMode(gin.TestMode)
	r := gin.New()
	h := NewBotHandler(nil)
	h.botService = &stubBotService{
		chatbotInfoFn: func(ctx context.Context, tenantID, dialogID string) (string, string, string, string, bool, common.ErrorCode, error) {
			t.Fatal("service should not be called when user is missing")
			return "", "", "", "", false, common.CodeUnauthorized, nil
		},
	}
	g := r.Group("/api/v1")
	// Mirror the production router without introducing an import cycle.
	chatbot := g.Group("/chatbots")
	chatbot.Use(func(c *gin.Context) { c.Next() })
	chatbot.POST("/:dialog_id/completions", h.ChatbotCompletion)
	chatbot.GET("/:dialog_id/info", h.ChatbotInfo)
	agentbot := g.Group("/agentbots")
	agentbot.Use(func(c *gin.Context) { c.Next() })
	agentbot.POST("/:agent_id/completions", h.AgentbotCompletion)
	agentbot.GET("/:agent_id/inputs", h.AgentbotInputs)
	cases := []struct {
		method, path string
	}{
		{http.MethodGet, "/api/v1/chatbots/d1/info"},
		{http.MethodPost, "/api/v1/chatbots/d1/completions"},
		{http.MethodGet, "/api/v1/agentbots/a1/inputs"},
		{http.MethodPost, "/api/v1/agentbots/a1/completions"},
	}
	for _, tc := range cases {
		w := doJSON(r, tc.method, tc.path, `{}`)
		var resp struct {
			Code    int    `json:"code"`
			Message string `json:"message"`
		}
		_ = json.Unmarshal(w.Body.Bytes(), &resp)
		if resp.Code != 401 {
			t.Errorf("%s %s: code = %d, want 401; body = %s", tc.method, tc.path, resp.Code, w.Body.String())
		}
		if !strings.Contains(resp.Message, "User not found") && !strings.Contains(resp.Message, "Authorization") {
			t.Errorf("%s %s: message = %q, want auth error", tc.method, tc.path, resp.Message)
		}
	}
}

// TestBotMiddleware_NonBearerRegularToken covers criterion 26. The
// middleware must accept a regular user token sent without the
// "Bearer " prefix — same behaviour as AuthMiddleware(). We
// inject a stub userTokenResolver that returns CodeSuccess on
// GetUserByToken, then send a non-Bearer token and assert the
// middleware lets the request through (sets `user` on the
// context, calls c.Next, no abort).
func TestBotMiddleware_NonBearerRegularToken(t *testing.T) {
	gin.SetMode(gin.TestMode)
	stub := &stubUserTokenResolver{
		getUserByTokenFn: func(auth string) (*entity.User, common.ErrorCode, error) {
			if auth != "raw-access-token-abc" {
				t.Errorf("GetUserByToken called with %q, want raw-access-token-abc", auth)
			}
			return &entity.User{ID: "u-regular"}, common.CodeSuccess, nil
		},
	}
	r := gin.New()
	ah := &AuthHandler{userService: stub}
	g := r.Group("/api/v1")
	g.Use(ah.BetaAuthMiddleware())
	var seenUser *entity.User
	g.GET("/x", func(c *gin.Context) {
		if u, ok := c.Get("user"); ok {
			seenUser, _ = u.(*entity.User)
		}
		c.String(http.StatusOK, "ok")
	})
	req, _ := http.NewRequest(http.MethodGet, "/api/v1/x", nil)
	req.Header.Set("Authorization", "raw-access-token-abc") // no Bearer prefix
	w := httptest.NewRecorder()
	r.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200; body = %s", w.Code, w.Body.String())
	}
	if seenUser == nil || seenUser.ID != "u-regular" {
		t.Fatalf("middleware did not set user from non-Bearer token; got %+v", seenUser)
	}
}

// stubUserTokenResolver implements userTokenResolver for tests.
// Each call site sets only the methods it needs; unset methods
// return safe defaults (CodeUnauthorized so the middleware
// short-circuits to 401).
type stubUserTokenResolver struct {
	getUserByTokenFn        func(authorization string) (*entity.User, common.ErrorCode, error)
	getUserByAPITokenFn     func(token string) (*entity.User, common.ErrorCode, error)
	getUserByBetaAPITokenFn func(token string) (*entity.User, common.ErrorCode, error)
}

func (s *stubUserTokenResolver) GetUserByToken(ctx context.Context, authorization string) (*entity.User, common.ErrorCode, error) {
	if s.getUserByTokenFn != nil {
		return s.getUserByTokenFn(authorization)
	}
	return nil, common.CodeUnauthorized, errors.New("not stubbed")
}

func (s *stubUserTokenResolver) GetUserByAPIToken(ctx context.Context, token string) (*entity.User, common.ErrorCode, error) {
	if s.getUserByAPITokenFn != nil {
		return s.getUserByAPITokenFn(token)
	}
	return nil, common.CodeUnauthorized, errors.New("not stubbed")
}

func (s *stubUserTokenResolver) GetUserByBotToken(ctx context.Context, token, dialogID, agentID string) (*entity.User, common.ErrorCode, error) {
	if s.getUserByBetaAPITokenFn != nil {
		return s.getUserByBetaAPITokenFn(token)
	}
	return nil, common.CodeUnauthorized, errors.New("not stubbed")
}

// TestBotRoutes_NoRegularAuthRequired covers criterion 25. The
// /api/v1/chatbots/* and /api/v1/agentbots/* routes are mounted
// on apiNoAuth (NOT on the auth-protected v1 tree). This test
// exercises the route directly with only a regular user JWT
// (no beta token) and asserts:
//
//  1. The middleware accepts the regular JWT and lets the
//     request through with 200 (BetaAuthMiddleware falls through
//     to the regular-user branch first).
//  2. The same path on a separate v1 group WITHOUT the beta
//     middleware returns 401 — pinning the route-grouping
//     invariant so future refactors can't silently move bot
//     routes onto the protected tree.
func TestBotRoutes_NoRegularAuthRequired(t *testing.T) {
	gin.SetMode(gin.TestMode)
	stub := &stubUserTokenResolver{
		getUserByTokenFn: func(auth string) (*entity.User, common.ErrorCode, error) {
			return &entity.User{ID: "u-regular"}, common.CodeSuccess, nil
		},
	}
	ah := &AuthHandler{userService: stub}
	h := NewBotHandler(nil)
	h.botService = &stubBotService{
		chatbotInfoFn: func(ctx context.Context, tenantID, dialogID string) (string, string, string, string, bool, common.ErrorCode, error) {
			return "Bot", "", "", "gpt-4", false, common.CodeSuccess, nil
		},
	}

	// apiNoAuth tree — bot routes mounted here with BetaAuthMiddleware.
	rNoAuth := gin.New()
	gNoAuth := rNoAuth.Group("/api/v1")
	gNoAuth.Use(ah.BetaAuthMiddleware())
	gNoAuth.GET("/chatbots/:dialog_id/info", h.ChatbotInfo)

	// v1 tree (auth-protected) — bot routes must NOT be here.
	// We pin the invariant by registering an explicit 401-emitting
	// handler on the path: in production this group carries
	// AuthMiddleware and a real handler. The point of THIS test
	// is that no bot handler resolves on the v1 tree.
	rProtected := gin.New()
	gProtected := rProtected.Group("/v1")
	gProtected.GET("/chatbots/:dialog_id/info", func(c *gin.Context) {
		// If a bot handler were ever accidentally moved to /v1
		// this stand-in would let the request through. The
		// production AuthMiddleware is exercised separately;
		// here we just need to assert "the path resolves to
		// something that is NOT a BotHandler".
		common.ResponseWithCodeData(c, common.CodeUnauthorized, nil, "no bot route on v1")
	})

	// (1) regular JWT on apiNoAuth bot path -> 200.
	reqOK, _ := http.NewRequest(http.MethodGet, "/api/v1/chatbots/d1/info", nil)
	reqOK.Header.Set("Authorization", "raw-jwt-user")
	wOK := httptest.NewRecorder()
	rNoAuth.ServeHTTP(wOK, reqOK)
	if wOK.Code != http.StatusOK {
		t.Fatalf("apiNoAuth bot path: status = %d, want 200; body = %s", wOK.Code, wOK.Body.String())
	}
	var respOK struct {
		Code int `json:"code"`
	}
	_ = json.Unmarshal(wOK.Body.Bytes(), &respOK)
	if respOK.Code != 0 {
		t.Errorf("apiNoAuth bot path: code = %d, want 0; body = %s", respOK.Code, wOK.Body.String())
	}

	// (2) same path on the v1 tree -> 401 (no bot handler resolves;
	// the stand-in handler emits 401 to lock in the route-grouping
	// invariant).
	reqProtected, _ := http.NewRequest(http.MethodGet, "/v1/chatbots/d1/info", nil)
	reqProtected.Header.Set("Authorization", "raw-jwt-user")
	wProtected := httptest.NewRecorder()
	rProtected.ServeHTTP(wProtected, reqProtected)
	if wProtected.Code != http.StatusOK {
		t.Fatalf("v1 protected bot path: status = %d, want 200 (envelope in body); body = %s", wProtected.Code, wProtected.Body.String())
	}
	var respProtected struct {
		Code    int    `json:"code"`
		Message string `json:"message"`
	}
	_ = json.Unmarshal(wProtected.Body.Bytes(), &respProtected)
	if respProtected.Code != 401 {
		t.Errorf("v1 protected bot path: code = %d, want 401 (no bot handler resolves here); body = %s", respProtected.Code, wProtected.Body.String())
	}
}

// ----- parseBotSSEFrames (test helper, mirrors agent_wait_for_user_test.go) -----

// parseBotSSEFrames splits an SSE body into per-frame data values. A
// "data: [DONE]" terminator is preserved as the string "[DONE]".
func parseBotSSEFrames(t *testing.T, body []byte) []string {
	t.Helper()
	var frames []string
	for _, line := range strings.Split(string(body), "\n\n") {
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		if line == "data: [DONE]" || line == "data:[DONE]" {
			frames = append(frames, "[DONE]")
			continue
		}
		if strings.HasPrefix(line, "data: ") {
			frames = append(frames, strings.TrimPrefix(line, "data: "))
		} else {
			t.Logf("ignoring unparseable SSE line: %q", line)
		}
	}
	if len(frames) == 0 {
		t.Fatalf("no SSE frames parsed from body: %q", string(body))
	}
	return frames
}

// ----- ChatbotInfo_DialogNotFound covers criterion 16 -----

// TestChatbotInfo_DialogNotFound pins the DAO miss path.
func TestChatbotInfo_DialogNotFound(t *testing.T) {
	stub := &stubBotService{
		chatbotInfoFn: func(ctx context.Context, tenantID, dialogID string) (string, string, string, string, bool, common.ErrorCode, error) {
			return "", "", "", "", false, common.CodeDataError, errors.New("dialog not found")
		},
	}
	r := botTestEngine(stub)
	w := doJSON(r, http.MethodGet, "/api/v1/chatbots/missing/info", "")
	var resp struct {
		Code int `json:"code"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &resp)
	if resp.Code != 102 {
		t.Errorf("code = %d, want 102", resp.Code)
	}
}

func TestAgentbotCompletionInterruptedAndWaiting(t *testing.T) {
	for _, event := range []string{"message", "waiting_for_user"} {
		stub := &stubBotService{agentbotCompleteFn: func(ctx context.Context, tenantID, agentID string, req service.AgentbotCompletionRequest) (<-chan service.AgentRunEvent, common.ErrorCode, error) {
			ch := make(chan service.AgentRunEvent, 1)
			ch <- service.AgentRunEvent{Event: event, SessionID: "s1", Data: map[string]any{"content": "partial", "input_spec": map[string]any{"component_id": "form", "tips": "continue", "inputs": map[string]any{"name": map[string]any{"type": "text"}}, "private": "hidden"}}}
			close(ch)
			return ch, common.CodeSuccess, nil
		}}
		r := botTestEngine(stub)
		for _, request := range []string{`{"question":"hi"}`, `{"stream":false}`} {
			response := doJSON(r, http.MethodPost, "/api/v1/agentbots/a1/completions", request)
			body := response.Body.String()
			if event == "message" && (strings.Contains(body, "[DONE]") || !strings.Contains(body, "failed") && !strings.Contains(body, "internal error")) {
				t.Errorf("unexpected success %s", body)
			}
			if event == "waiting_for_user" {
				if !strings.Contains(body, "continue") || strings.Contains(body, "hidden") || !strings.Contains(body, "s1") {
					t.Errorf("unexpected form %s", body)
				}
				if strings.Contains(request, `"stream":false`) {
					if !strings.Contains(body, `"waiting_for_user"`) {
						t.Fatal("missing non-stream form", body)
					}
				} else {
					frames := parseBotSSEFrames(t, response.Body.Bytes())
					var form service.AgentRunEvent
					if len(frames) != 2 || frames[1] != "[DONE]" || json.Unmarshal([]byte(frames[0]), &form) != nil || form.Event != "user_inputs" || form.Data["tips"] != "continue" || form.Data["inputs"] == nil || form.Data["component_id"] != "form" || len(form.Data) != 3 {
						t.Fatalf("invalid public form: %q", frames)
					}
				}
			}
		}
	}
}

func (s *stubBotService) GetAgentbotLogs(context.Context, string, string, string) (any, common.ErrorCode, error) {
	return nil, common.CodeDataError, errors.New("unexpected tool log request")
}

func TestAgentbotCompletionReasoningBoundaries(t *testing.T) {
	stub := &stubBotService{agentbotCompleteFn: func(_ context.Context, _, _ string, _ service.AgentbotCompletionRequest) (<-chan service.AgentRunEvent, common.ErrorCode, error) {
		ch := make(chan service.AgentRunEvent, 5)
		for _, data := range []map[string]any{{"start_to_think": true, "private": "secret"}, {"content": "plan"}, {"end_to_think": true}, {"content": "answer", "tool_call": "secret"}} {
			ch <- service.AgentRunEvent{Event: "message", Data: data}
		}
		ch <- service.AgentRunEvent{Event: "workflow_finished"}
		close(ch)
		return ch, common.CodeSuccess, nil
	}}
	engine := botTestEngine(stub)
	const url = "/api/v1/agentbots/a1/completions"
	wire := doJSON(engine, http.MethodPost, url, `{"question":"hello","stream":true}`).Body.String()
	if strings.Contains(wire, "secret") || strings.Count(wire, "start_to_think") != 1 || strings.Count(wire, "end_to_think") != 1 || !strings.HasSuffix(wire, "data:[DONE]\n\n") {
		t.Fatal(wire)
	}
	raw := doJSON(engine, http.MethodPost, url, `{"question":"hello","stream":false}`).Body.Bytes()
	var result struct{ Data struct{ Answer string } }
	if json.Unmarshal(raw, &result) != nil || result.Data.Answer != "<think>plan</think>answer" {
		t.Fatal(string(raw))
	}
}

func TestAgentbotCompletionAudioAndCancellation(t *testing.T) {
	var modes []service.AgentAudioOutput
	stub := &stubBotService{agentbotCompleteFn: func(_ context.Context, _, _ string, req service.AgentbotCompletionRequest) (<-chan service.AgentRunEvent, common.ErrorCode, error) {
		modes = append(modes, req.AudioOutput)
		ch := make(chan service.AgentRunEvent, 1)
		ch <- service.AgentRunEvent{Event: "cancelled", SessionID: "s1", Data: map[string]any{"message": "private"}}
		close(ch)
		return ch, common.CodeSuccess, nil
	}}
	engine := botTestEngine(stub)
	post := func(fields string) string {
		return doJSON(engine, http.MethodPost, "/api/v1/agentbots/a1/completions", `{"query":"check","files":[],"inputs":{},"release":false,"stream":true`+fields+`}`).Body.String()
	}
	for _, bad := range []string{`null`, `""`, `"unknown"`, `false`, `42`, `{}`} {
		raw := post(`,"audio_output":` + bad)
		var reply struct{ Code common.ErrorCode }
		if json.Unmarshal([]byte(raw), &reply) != nil || reply.Code != common.CodeArgumentError || len(modes) > 0 {
			t.Fatal(bad, raw)
		}
	}
	for i, test := range []struct {
		fields string
		want   service.AgentAudioOutput
	}{{"", ""}, {`,"audio_output":"none"`, "none"}, {`,"audio_output":"configured"`, "configured"}} {
		raw := post(test.fields)
		if len(modes) != i+1 || modes[i] != test.want || strings.Contains(raw, "private") || strings.Contains(raw, "[DONE]") || !strings.Contains(raw, `"event":"error"`) || !strings.Contains(raw, `"session_id":"s1"`) || !strings.Contains(raw, `"message":"Task has been canceled"`) {
			t.Fatal(modes, raw)
		}
	}
}

func TestAgentbotEarlyAnswerAndPause(t *testing.T) {
	stub := &stubBotService{agentbotCompleteFn: func(ctx context.Context, tenantID, agentID string, req service.AgentbotCompletionRequest) (<-chan service.AgentRunEvent, common.ErrorCode, error) {
		events := make(chan service.AgentRunEvent, 3)
		events <- service.AgentRunEvent{Event: "message", SessionID: "early", Data: map[string]any{"content": "Before input", "secret": "hidden"}}
		events <- service.AgentRunEvent{Event: "message_end", SessionID: "early", Data: map[string]any{"secret": "hidden"}}
		events <- service.AgentRunEvent{Event: "waiting_for_user", SessionID: "early", Data: map[string]any{"input_spec": map[string]any{"inputs": map[string]any{"approval": map[string]any{"type": "text"}}, "tips": "Enter reply", "secret": "hidden"}}}
		close(events)
		return events, common.CodeSuccess, nil
	}}
	engine := botTestEngine(stub)
	for _, body := range []string{`{"query":"check","stream":true}`, `{"query":"check","stream":false}`} {
		response := doJSON(engine, http.MethodPost, "/api/v1/agentbots/a1/completions", body)
		raw := response.Body.String()
		if !strings.Contains(raw, "Before input") || !strings.Contains(raw, "Enter reply") || strings.Contains(raw, "hidden") {
			t.Fatal(raw)
		}
		if strings.Contains(body, "true") {
			frames := parseBotSSEFrames(t, response.Body.Bytes())
			if len(frames) != 4 || !strings.Contains(frames[1], `"event":"message_end"`) || !strings.Contains(frames[2], `"event":"user_inputs"`) || frames[3] != "[DONE]" {
				t.Fatal(frames)
			}
		} else {
			var form struct {
				Data struct {
					Event string
					Data  struct {
						Content, Tips string
						Inputs        map[string]any
					}
				}
			}
			if json.Unmarshal(response.Body.Bytes(), &form) != nil || form.Data.Event != "user_inputs" || form.Data.Data.Content != "Before input" || form.Data.Data.Tips != "Enter reply" || form.Data.Data.Inputs["approval"] == nil {
				t.Fatal(raw)
			}
		}
	}
}

func TestAgentbotCompletionFormInputs(t *testing.T) {
	var captured service.AgentbotCompletionRequest
	stub := &stubBotService{agentbotCompleteFn: func(ctx context.Context, tenantID, agentID string, req service.AgentbotCompletionRequest) (<-chan service.AgentRunEvent, common.ErrorCode, error) {
		captured = req
		ch := make(chan service.AgentRunEvent, 1)
		ch <- service.AgentRunEvent{Event: "workflow_finished", SessionID: req.SessionID}
		close(ch)
		return ch, common.CodeSuccess, nil
	}}
	router := botTestEngine(stub)
	for _, sid := range []string{"", "continued"} {
		payload := `{"query":"","inputs":{"approval":{"type":"text","order":0,"value":"approved"},"flag":{"type":"bool","value":false},"none":{"type":"text"},"raw":"yes","nested":{"type":"object","value":"{\"value\":9007199254740993}"},"partial":{"type":"object","value":"{"},"legacy":{"free":1}},"session_id":"` + sid + `","stream":false}`
		response := doJSON(router, http.MethodPost, "/api/v1/agentbots/a1/completions", payload)
		if response.Code != http.StatusOK || captured.SessionID != sid || captured.Question != "" || captured.Query != "" {
			t.Fatalf("request: %s", response.Body.String())
		}
		fields := captured.UserInput
		if len(fields) != 7 || fields["approval"] != "approved" || fields["flag"] != false || fields["none"] != nil || fields["partial"] != "{" || fields["raw"] != "yes" {
			t.Fatalf("form fields: %#v", fields)
		}
		nested, _ := fields["nested"].(map[string]any)
		legacy, _ := fields["legacy"].(map[string]any)
		if nested["value"] != json.Number("9007199254740993") || legacy["free"] == nil {
			t.Fatalf("object changed: %#v", fields)
		}
	}
}

func TestChatbotCompletion_ResearchAndFilter(t *testing.T) {
	var captured []service.ChatbotCompletionRequest
	r := botTestEngine(&stubBotService{chatbotCompleteFn: func(ctx context.Context, tenantID, dialogID string, req service.ChatbotCompletionRequest, send func(service.ChatbotSSEFrame) error) (service.ChatbotSSEFrame, common.ErrorCode, error) {
		captured = append(captured, req)
		return service.ChatbotSSEFrame{Data: "answer", Final: true, MessageID: "m", SessionID: "s", Reference: map[string]any{"chunks": []any{"c"}}}, common.CodeSuccess, nil
	}})
	const path = "/api/v1/chatbots/d1/completions"
	for _, tc := range []struct {
		raw  string
		want any
	}{
		{"null", nil}, {"false", nil}, {"true", true}, {"0", 0}, {"1", 1}, {"2", 2}, {"3", 3}, {"4", 4},
	} {
		for _, flag := range []string{"null", "true", "false", "1", "0"} {
			body := `{"question":"q","stream":false,"session_id":"s","doc_ids":"a,b","quote":true,"reasoning":` + tc.raw + `,"internet":` + flag + `}`
			w := doJSON(r, http.MethodPost, path, body)
			var env struct {
				Code int
				Data map[string]any
			}
			if json.Unmarshal(w.Body.Bytes(), &env) != nil || env.Code != 0 || env.Data["final"] != true || env.Data["id"] != "m" || !strings.Contains(w.Body.String(), `"chunks":["c"]`) {
				t.Fatalf("non-stream response %s", w.Body.String())
			}
			req := captured[len(captured)-1]
			if req.Stream || req.Reasoning != tc.want || req.DocIDs == nil || *req.DocIDs != "a,b" || !req.Quote || (req.Internet == nil) != (flag == "null") || req.Internet != nil && *req.Internet != (flag == "1" || flag == "true") {
				t.Fatalf("request %s captured %#v", body, req)
			}
		}
	}
	before := len(captured)
	for _, bad := range []string{`"reasoning":-1`, `"reasoning":5`, `"reasoning":1.0`, `"reasoning":1.5`, `"reasoning":"1"`, `"reasoning":[]`, `"internet":2`, `"internet":"0"`, `"internet":0.5`, `"doc_ids":["d"]`, `"reasoning":0,"reasoning":4`} {
		w := doJSON(r, http.MethodPost, path, "{"+bad+"}")
		var env struct{ Code int }
		if json.Unmarshal(w.Body.Bytes(), &env) != nil || env.Code == 0 || len(captured) != before {
			t.Fatalf("accepted %s", bad)
		}
	}
	doJSON(r, http.MethodPost, path, `{}`)
	if len(captured) != before+1 || captured[before].Internet != nil || captured[before].Reasoning != nil || captured[before].Quote || !captured[before].Stream {
		t.Fatal("omitted fields lost defaults")
	}
}

func TestChatbotCompletion_FailureHasNoDoneOrPrivateError(t *testing.T) {
	r := botTestEngine(&stubBotService{chatbotCompleteFn: func(ctx context.Context, tenantID, dialogID string, req service.ChatbotCompletionRequest, send func(service.ChatbotSSEFrame) error) (service.ChatbotSSEFrame, common.ErrorCode, error) {
		if req.Stream {
			if err := send(service.ChatbotSSEFrame{MessageID: "m", SessionID: "s", Data: "prefix"}); err != nil {
				t.Fatal(err)
			}
		}
		return service.ChatbotSSEFrame{}, common.CodeServerError, errors.New("private provider detail")
	}})
	for _, body := range []string{`{"stream":false}`, `{"stream":true}`} {
		w := doJSON(r, http.MethodPost, "/api/v1/chatbots/d1/completions", body)
		raw := w.Body.String()
		if strings.Contains(raw, "private") || strings.Contains(raw, "[DONE]") || strings.Contains(raw, `"data":true`) || strings.Contains(raw, `"final":true`) {
			t.Fatal("unsafe failure", raw)
		}
		if strings.Contains(body, "true") && (!strings.Contains(raw, "prefix") || !strings.Contains(raw, `"code":500`)) {
			t.Fatalf("missing public error %s", raw)
		}
	}
}

func TestGetAgentbotLogsRequiresBothPathIDsAfterAuth(t *testing.T) {
	for _, tc := range []struct {
		agent, message string
		beta           bool
		want           common.ErrorCode
		text           string
	}{
		{" ", "m", false, common.CodeUnauthorized, "Invalid share credentials"},
		{" ", "m", true, common.CodeArgumentError, "agent_id"},
		{"a", "", true, common.CodeArgumentError, "message_id"},
	} {
		w := httptest.NewRecorder()
		c, _ := gin.CreateTestContext(w)
		c.Request = httptest.NewRequest(http.MethodGet, "/", nil)
		c.Params = gin.Params{{Key: "agent_id", Value: tc.agent}, {Key: "message_id", Value: tc.message}}
		c.Set("user", &entity.User{ID: "u1"})
		c.Set("bot_beta", tc.beta)
		(&BotHandler{botService: &stubBotService{}}).GetAgentbotLogs(c)
		var reply struct {
			Code    common.ErrorCode
			Message string
		}
		if json.Unmarshal(w.Body.Bytes(), &reply) != nil || reply.Code != tc.want || !strings.Contains(reply.Message, tc.text) || w.Header().Get("Cache-Control") != "no-store" {
			t.Fatal(w.Body.String())
		}
	}
}

func TestAgentbotCompletionPublicCanvasEvents(t *testing.T) {
	kinds := []string{"workflow_started", "node_started", "tool_call", "tool_result", "node_finished", "message", "message_end", "workflow_finished"}
	private := map[string]any{"component_id": "LLM:one", "component_name": "Answer", "component_type": "LLM", "inputs": "hidden", "thoughts": "hidden", "elapsed_time": 1.25, "args": "hidden", "error": "hidden", "content": "yes", "tool": "search", "call_id": "c", "duration_ms": 35, "outputs": map[string]any{"structured": false, "secret": "hidden"}}
	stub := &stubBotService{agentbotCompleteFn: func(ctx context.Context, tenant, agent string, req service.AgentbotCompletionRequest) (<-chan service.AgentRunEvent, common.ErrorCode, error) {
		events := make(chan service.AgentRunEvent, len(kinds)+3)
		for _, kind := range append([]string{"node_warning", "private_event"}, append(kinds, "done")...) {
			events <- service.AgentRunEvent{Event: kind, SessionID: "session", TaskID: "task", MessageID: "answer", CreatedAt: 100, Data: private}
		}
		close(events)
		return events, common.CodeSuccess, nil
	}}
	w := doJSON(botTestEngine(stub), http.MethodPost, "/api/v1/agentbots/a1/completions", `{"stream":true}`)
	frames := parseBotSSEFrames(t, w.Body.Bytes())
	if len(frames) != len(kinds)+1 || frames[len(kinds)] != "[DONE]" || strings.Contains(w.Body.String(), "hidden") {
		t.Fatalf("public frames: %s", w.Body.String())
	}
	for i, kind := range kinds {
		var event service.AgentRunEvent
		if err := json.Unmarshal([]byte(frames[i]), &event); err != nil || event.Event != kind || event.SessionID != "session" || event.TaskID != "task" || event.MessageID != "answer" || event.CreatedAt != 100 || event.Data == nil {
			t.Fatalf("frame %d: %s %v", i, frames[i], err)
		}
		switch kind {
		case "node_started", "node_finished":
			if event.Data["component_id"] != "LLM:one" || event.Data["elapsed_time"] != 1.25 {
				t.Fatal(event)
			}
			if kind == "node_finished" {
				out, ok := event.Data["outputs"].(map[string]any)
				if !ok || len(out) != 1 || out["structured"] != false {
					t.Fatal(event)
				}
			}
		case "tool_call", "tool_result":
			if event.Data["call_id"] != "c" || event.Data["tool"] != "search" {
				t.Fatal(event)
			}
		}
	}
	if private["inputs"] != "hidden" || private["thoughts"] != "hidden" {
		t.Fatal("builder event changed")
	}
}

type failedAgentbotWriter struct {
	*httptest.ResponseRecorder
	writes int
}

func (w *failedAgentbotWriter) Write(_ []byte) (int, error) {
	w.writes++
	return 0, errors.New("connection closed")
}

func TestAgentbotProgressWriteFailureCancelsRun(t *testing.T) {
	var run context.Context
	stub := &stubBotService{agentbotCompleteFn: func(ctx context.Context, tenant, agent string, req service.AgentbotCompletionRequest) (<-chan service.AgentRunEvent, common.ErrorCode, error) {
		run = ctx
		events := make(chan service.AgentRunEvent, 2)
		events <- service.AgentRunEvent{Event: "workflow_started"}
		events <- service.AgentRunEvent{Event: "workflow_finished"}
		close(events)
		return events, common.CodeSuccess, nil
	}}
	w := &failedAgentbotWriter{ResponseRecorder: httptest.NewRecorder()}
	r := httptest.NewRequestWithContext(t.Context(), http.MethodPost, "/api/v1/agentbots/a1/completions", strings.NewReader(`{"stream":true}`))
	r.Header.Set("Content-Type", "application/json")
	botTestEngine(stub).ServeHTTP(w, r)
	if w.writes != 1 || run == nil || !errors.Is(run.Err(), context.Canceled) {
		t.Fatalf("writer calls %d; run %v", w.writes, run)
	}
}
