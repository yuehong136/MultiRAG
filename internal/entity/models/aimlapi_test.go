package models

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/cloudwego/eino/schema"
	"multirag/internal/common"
)

func aimlFixture(t *testing.T, endpoint string) (ModelDriver, *APIConfig) {
	t.Helper()
	config := map[string]string{"default": endpoint}
	driver, err := NewModelFactory().CreateModelDriver("aimlapi.com", config, URLSuffix{Models: "models", Chat: "chat/completions", Embedding: "embeddings"})
	if err != nil || driver == nil || driver.Name() != "aimlapi.com" || config["default"] != endpoint {
		t.Fatalf("AIMLAPI driver: %v", err)
	}
	key := "draft-fixture"
	return driver, &APIConfig{APIKey: &key}
}

func TestAIMLAPIListsEndpointCapabilities(t *testing.T) {
	const data = `[{"id":"OpenAI/gpt-4o","type":"openai/chat-completions","info":{"contextLength":100000}},{"id":"OpenAI/gpt-4o","type":"openai/responses/submit"},{"id":"OpenAI/gpt-4o","type":"openai/embeddings"},{"id":"imagine","type":"internal/text-to-speech"},{"id":"skip","type":"image/generations"},{"id":"next","type":"anthropic/messages"},{"id":"emb","type":"openai/embeddings"}]`
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-AIMLAPI-Source") != "agent/team+dev" || r.Header.Get("X-AIMLAPI-Partner-ID") != "test-partner" {
			t.Error("trusted catalog attribution")
		}
		if r.Method != http.MethodGet || r.URL.Path != "/proxy/v1/models" || r.URL.RawQuery != "" || r.Header.Get("Authorization") != "Bearer draft-fixture" {
			t.Error("invalid discovery request")
		}
		if calls.Add(1) == 1 {
			fmt.Fprint(w, data)
		} else {
			fmt.Fprintf(w, `{"data":%s,"total":7,"has_more":false}`, data)
		}
	}))
	defer server.Close()
	t.Setenv("AIMLAPI_API_URL", server.URL+"/proxy")
	t.Setenv("AIMLAPI_PARTNER_ID", "test-partner")
	t.Setenv("AIMLAPI_SOURCE", "agent/team+dev")
	for _, endpoint := range []string{"", server.URL + "/proxy/v1/", server.URL + "/proxy"} {
		driver, api := aimlFixture(t, endpoint)
		rows, err := driver.ListModels(t.Context(), api)
		if err != nil || len(rows) != 3 {
			t.Fatalf("discovery len=%d err=%v", len(rows), err)
		}
		if rows[0].Name != "OpenAI/gpt-4o" || *rows[0].MaxTokens != 100000 || !slices.Equal(rows[0].ModelTypes, []string{"chat", "image2text", "embedding"}) || !slices.Equal(rows[1].ModelTypes, []string{"chat"}) || *rows[1].MaxTokens != 8192 || !slices.Equal(rows[2].ModelTypes, []string{"embedding"}) {
			t.Fatalf("inventory mismatch: %+v", rows)
		}
	}
	if calls.Load() != 3 {
		t.Fatal("unexpected requests")
	}
}

func TestAIMLAPIRejectsIncompleteInventory(t *testing.T) {
	for i, body := range []string{`{}`, `{"error":{"message":"private"},"data":[]}`, `{"data":[],"total":1}`, `{"data":[],"has_more":true}`, `{"data":[],"next":"page2"}`, `{"data":[],"next_page":1}`, `[null]`, `[{"id":"name@provider","type":"anthropic/messages"}]`, `[{"id":"name","type":"anthropic/messages","info":{"contextLength":-1}}]`, `[` + strings.Repeat(`{},`, 2000) + `{}]`, `[]{}`} {
		t.Run(fmt.Sprint(i), func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, body) }))
			defer srv.Close()
			d, a := aimlFixture(t, srv.URL)
			if rows, err := d.ListModels(t.Context(), a); err == nil || rows != nil || strings.Contains(err.Error(), "private") || strings.Contains(err.Error(), *a.APIKey) {
				t.Fatal("invalid catalogue was accepted or leaked details")
			}
		})
	}
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		http.Redirect(w, r, "/untrusted", http.StatusTemporaryRedirect)
	}))
	defer srv.Close()
	d, a := aimlFixture(t, srv.URL)
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := d.ListModels(ctx, a); !errors.Is(err, context.Canceled) {
		t.Fatalf("canceled: %v", err)
	}
	if err := d.CheckConnection(t.Context(), &APIConfig{}); err == nil {
		t.Error("missing API key")
	}
	if err := d.CheckConnection(t.Context(), a); err == nil || calls.Load() != 1 {
		t.Error("unexpected request on redirect")
	}
}

func TestAIMLAPIChatToolsAndEmbedding(t *testing.T) {
	var calls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.Header.Get("X-AIMLAPI-Source") != "agent/multirag" || r.Header.Get("X-AIMLAPI-Partner-ID") != "" {
			t.Error("private gateway received operator identity")
		}
		if r.Header.Get("Authorization") != "Bearer draft-fixture" || r.Method != http.MethodPost {
			t.Error("invalid transport")
		}
		var in map[string]any
		if err := json.NewDecoder(r.Body).Decode(&in); err != nil {
			t.Error(err)
			return
		}
		switch r.URL.Path {
		case "/gateway/v1/chat/completions":
			if in["model"] != "openai/gpt-4o" {
				t.Error("lost model")
			}
			switch {
			case in["stream"] == true:
				w.Header().Set("Content-Type", "text/event-stream")
				fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"content\":\"part\"},\"finish_reason\":\"stop\"}]}\n\ndata: {\"choices\":[],\"usage\":{\"prompt_tokens\":4,\"completion_tokens\":1,\"total_tokens\":5}}\n\ndata: [DONE]\n\n")
			case in["tools"] != nil && len(in["messages"].([]any)) == 3:
				reply := in["messages"].([]any)[2].(map[string]any)
				if reply["role"] != "tool" || reply["tool_call_id"] != "a1" || reply["content"] != "read-result" {
					t.Error("lost tool response binding")
				}
				fmt.Fprint(w, `{"choices":[{"finish_reason":"stop","message":{"content":"finished"}}]}`)
			case in["tools"] != nil:
				fmt.Fprint(w, `{"choices":[{"finish_reason":"tool_calls","message":{"content":null,"tool_calls":[{"id":"a1","type":"function","function":{"name":"read","arguments":"{}"}}]}}]}`)
			default:
				if !strings.Contains(fmt.Sprint(in["messages"]), "data:image/png;base64,YQ==") {
					t.Error("image lost")
				}
				fmt.Fprint(w, `{"choices":[{"finish_reason":"stop","message":{"content":"image"}}],"usage":{"prompt_tokens":1,"completion_tokens":2,"total_tokens":3}}`)
			}
		case "/gateway/v1/embeddings":
			if in["model"] != "enc" || fmt.Sprint(in["input"]) != "[first second]" {
				t.Error("embedding input")
			}
			fmt.Fprint(w, `{"data":[{"index":1,"embedding":[3,4]},{"index":0,"embedding":[1,2]}],"usage":{"prompt_tokens":7,"total_tokens":7}}`)
		default:
			t.Error("wrong path")
			w.WriteHeader(http.StatusBadRequest)
		}
	}))
	defer srv.Close()
	t.Setenv("AIMLAPI_API_URL", srv.URL+"/wrong")
	t.Setenv("AIMLAPI_PARTNER_ID", "test-partner")
	t.Setenv("AIMLAPI_SOURCE", "agent/team+dev")
	d, a := aimlFixture(t, srv.URL+"/gateway/v1/")
	name := "openai/gpt-4o"
	msg := []Message{{Role: "user", Content: []map[string]any{{"type": "image_url", "image_url": map[string]any{"url": "data:image/png;base64,YQ=="}}}}}
	var usage common.ModelUsage
	res, err := d.ChatWithMessages(t.Context(), name, msg, a, nil, &usage)
	if err != nil || res == nil || res.Answer == nil || *res.Answer != "image" || !usage.Reported || usage.TotalTokens != 3 {
		t.Fatalf("image response %v %+v", err, usage)
	}
	usage = common.ModelUsage{}
	var out string
	err = d.ChatStreamlyWithSender(t.Context(), name, msg, a, nil, &usage, func(content, reasoning *string) error {
		if content != nil {
			out += *content
		}
		return nil
	})
	if err != nil || out != "part[DONE]" || !usage.Reported || usage.TotalTokens != 5 {
		t.Fatalf("stream answer %q %v %+v", out, err, usage)
	}
	tools := []*schema.ToolInfo{{Name: "read", Desc: "read"}}
	cm := NewEinoChatModel(NewChatModel(d, &name, a), nil)
	for _, meta := range []*Model{nil, {}, {Tools: &ModelTools{Support: false}}} {
		a.ModelInfo = meta
		if _, err := cm.WithTools(tools); !errors.Is(err, ErrUnsupportedCapability) {
			t.Fatalf("undeclared tools allowed: %v", err)
		}
	}
	a.ModelInfo = &Model{Tools: &ModelTools{Support: true}}
	bound, err := cm.WithTools(tools)
	if err != nil {
		t.Fatal(err)
	}
	answer, err := bound.Generate(t.Context(), []*schema.Message{schema.UserMessage("read")})
	if err != nil || answer == nil || len(answer.ToolCalls) != 1 || answer.ToolCalls[0].Function.Name != "read" {
		t.Fatalf("tool response: %v %v", answer, err)
	}
	continued, err := bound.Generate(t.Context(), []*schema.Message{schema.UserMessage("read"), answer, {Role: schema.Tool, ToolCallID: "a1", Content: "read-result"}})
	if err != nil || continued == nil || continued.Content != "finished" {
		t.Fatalf("tool continuation %v %v", continued, err)
	}
	usage = common.ModelUsage{}
	embedding := "enc"
	vectors, err := d.Embed(t.Context(), &embedding, []string{"first", "second"}, a, nil, &usage)
	if err != nil || len(vectors) != 2 || !slices.Equal(vectors[0].Embedding, []float64{1, 2}) || !slices.Equal(vectors[1].Embedding, []float64{3, 4}) || !usage.Reported || usage.TotalTokens != 7 || calls.Load() != 5 {
		t.Fatalf("vectors or usage %+v %+v %v", vectors, usage, err)
	}
}

func TestAIMLAPIEndpointSelection(t *testing.T) {
	t.Setenv("AIMLAPI_API_URL", "")
	if got := AIMLAPIEndpoint(""); got != "https://api.aimlapi.com/v1" {
		t.Fatalf("default URL: %q", got)
	}
	t.Setenv("AIMLAPI_API_URL", "https://gateway.invalid/proxy")
	for endpoint, want := range map[string]string{
		"":                                  "https://gateway.invalid/proxy/v1",
		"https://api.aimlapi.com/v1":        "https://api.aimlapi.com/v1",
		"https://private.invalid/v2.1/":     "https://private.invalid/v2.1",
		"https://private.invalid/proxy/v1/": "https://private.invalid/proxy/v1",
		"https://private.invalid/proxy/":    "https://private.invalid/proxy/v1",
	} {
		if got := AIMLAPIEndpoint(endpoint); got != want {
			t.Errorf("base endpoint %q: got %q, want %q", endpoint, got, want)
		}
	}
}

func TestAIMLAPIAttributionPerOrigin(t *testing.T) {
	var calls atomic.Int32
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer draft-fixture" || r.Header.Get("X-AIMLAPI-Source") != "agent/source+fixture" || r.Header.Get("X-AIMLAPI-Partner-ID") != "partner" {
			t.Error("missing scoped attribution")
		}
		calls.Add(1)
		switch r.URL.Path {
		case "/gateway/v1/embeddings":
			fmt.Fprint(w, `{"data":[{"index":0,"embedding":[1]}]}`)
		case "/gateway/v1/chat/completions":
			var body map[string]any
			if json.NewDecoder(r.Body).Decode(&body) != nil {
				t.Error("invalid request")
			}
			if body["stream"] == true {
				fmt.Fprint(w, `data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}

data: [DONE]

`)
			} else {
				fmt.Fprint(w, `{"choices":[{"finish_reason":"stop","message":{"content":"ok"}}]}`)
			}
		default:
			t.Error("unexpected endpoint")
		}
	}))
	defer server.Close()
	t.Setenv("AIMLAPI_SOURCE", "agent/source+fixture")
	t.Setenv("AIMLAPI_PARTNER_ID", "partner")
	t.Setenv("AIMLAPI_API_URL", server.URL+"/gateway/v1")
	d, api := aimlFixture(t, "")
	history := []Message{{Role: "user", Content: "q"}}
	if _, err := d.ChatWithMessages(t.Context(), "name", history, api, nil, nil); err != nil {
		t.Fatal(err)
	}
	if err := d.ChatStreamlyWithSender(t.Context(), "name", history, api, nil, nil, func(*string, *string) error { return nil }); err != nil {
		t.Fatal(err)
	}
	if _, err := d.Embed(t.Context(), stringPtr("dense"), []string{"a"}, api, nil, nil); err != nil {
		t.Fatal(err)
	}
	if calls.Load() != 3 {
		t.Fatal(calls.Load())
	}
	t.Setenv("AIMLAPI_SOURCE", "untrusted\nfield")
	if _, err := d.ChatWithMessages(t.Context(), "name", history, api, nil, nil); err == nil || calls.Load() != 3 {
		t.Fatal("forwarded invalid header")
	}
	t.Setenv("AIMLAPI_SOURCE", "")
	t.Setenv("AIMLAPI_PARTNER_ID", "")
	a, err := LoadAIMLAPIAttribution()
	h := make(http.Header)
	a.SetHeaders(h)
	if err != nil || h.Get("X-AIMLAPI-Source") != "agent/multirag" || h.Get("X-AIMLAPI-Partner-ID") != "" {
		t.Fatal("default headers")
	}
}
