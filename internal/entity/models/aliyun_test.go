package models

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/cloudwego/eino/schema"
)

func aliyunTestModel(baseURL string) *AliyunModel {
	return NewAliyunModel(
		map[string]string{"default": baseURL, "singapore": baseURL + "/intl"},
		URLSuffix{Chat: "chat/completions", Models: "models"},
	)
}

func TestAliyunChatAndMessages(t *testing.T) {
	var requests []map[string]interface{}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/chat/completions" {
			t.Errorf("request = %s %s", r.Method, r.URL.Path)
		}
		if r.Header.Get("Authorization") != "Bearer test-key" {
			t.Errorf("authorization = %q", r.Header.Get("Authorization"))
		}
		var body map[string]interface{}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Errorf("decode request: %v", err)
		}
		requests = append(requests, body)
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"choices":[{"message":{"content":"answer","reasoning_content":"\nreason"}}]}`)
	}))
	defer server.Close()

	model := aliyunTestModel(server.URL)
	key, name, prompt := "test-key", "qwen-flash", "hello"
	thinking, stream := true, true
	response, err := model.ChatWithMessages(t.Context(), name, []Message{{Role: "user", Content: prompt}}, &APIConfig{APIKey: &key}, &ChatConfig{Thinking: &thinking, Stream: &stream}, nil)
	if err != nil || response.Answer == nil || *response.Answer != "answer" || response.ReasoningContent == nil || *response.ReasoningContent != "reason" {
		t.Fatalf("Chat() = %#v, %v", response, err)
	}
	answer, err := model.ChatWithMessages(t.Context(), name, []Message{{Role: "system", Content: "guide"}, {Role: "user", Content: prompt}}, &APIConfig{APIKey: &key}, nil, nil)
	if err != nil || answer == nil || answer.Answer == nil || *answer.Answer != "answer" {
		t.Fatalf("ChatWithMessages() = %v, %v", answer, err)
	}
	if len(requests) != 2 || requests[0]["model"] != name || requests[0]["stream"] != false || requests[0]["enable_thinking"] != true {
		t.Fatalf("chat request = %#v", requests)
	}
	messages, ok := requests[1]["messages"].([]interface{})
	if !ok || len(messages) != 2 || messages[0].(map[string]interface{})["role"] != "system" {
		t.Fatalf("messages request = %#v", requests[1])
	}
}

func TestAliyunStreamSendsDeltasAndDone(t *testing.T) {
	largeContent := strings.Repeat("x", 128*1024)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/intl/chat/completions" {
			t.Errorf("path = %q", r.URL.Path)
		}
		var body map[string]interface{}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Errorf("decode request: %v", err)
		}
		if body["stream"] != true {
			t.Errorf("stream = %#v", body["stream"])
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"reasoning_content\":\"thinking\"}}]}\n\n")
		fmt.Fprintf(w, "data: {\"choices\":[{\"delta\":{\"content\":%q}}]}\n\n", largeContent)
		fmt.Fprint(w, "data: [DONE]\n\n")
	}))
	defer server.Close()
	model := aliyunTestModel(server.URL)
	key, name, prompt, region := "test-key", "qwen-flash", "hello", "singapore"
	var content, reasoning, done string
	err := model.ChatStreamlyWithSender(t.Context(), name, []Message{{Role: "user", Content: prompt}}, &APIConfig{APIKey: &key, Region: &region}, nil, nil, func(answer, thought *string) error {
		if answer != nil {
			if *answer == "[DONE]" {
				done = *answer
			} else {
				content += *answer
			}
		}
		if thought != nil {
			reasoning += *thought
		}
		return nil
	})
	if err != nil || content != largeContent || reasoning != "thinking" || done != "[DONE]" {
		t.Fatalf("stream content length = %d, reasoning = %q, done = %q, err = %v", len(content), reasoning, done, err)
	}
}

func TestAliyunRejectsErrorsWithoutFalseDone(t *testing.T) {
	key, name, prompt, region := "test-key", "qwen-flash", "hello", "unknown"
	model := aliyunTestModel("https://example.invalid")
	if _, err := model.ChatWithMessages(t.Context(), name, []Message{{Role: "user", Content: prompt}}, &APIConfig{APIKey: &key, Region: &region}, nil, nil); err == nil || !strings.Contains(err.Error(), "region") {
		t.Fatalf("unknown region error = %v", err)
	}
	if _, err := model.ChatWithMessages(t.Context(), name, []Message{{Role: "user", Content: prompt}}, nil, nil, nil); err == nil || !strings.Contains(err.Error(), "API key") {
		t.Fatalf("missing API key error = %v", err)
	}

	for _, testCase := range []struct {
		name   string
		status int
		body   string
	}{
		{name: "HTTP failure", status: http.StatusUnauthorized, body: `{"error":"invalid key"}`},
		{name: "truncated stream", status: http.StatusOK, body: "data: {\"choices\":[{\"delta\":{\"content\":\"partial\"}}]}\n\n"},
		{name: "bad event", status: http.StatusOK, body: "data: {bad}\n\n"},
		{name: "business error", status: http.StatusOK, body: "data: {\"error\":{\"message\":\"rate limit\"}}\n\n"},
	} {
		t.Run(testCase.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(testCase.status)
				fmt.Fprint(w, testCase.body)
			}))
			defer server.Close()
			model := aliyunTestModel(server.URL)
			var received []string
			err := model.ChatStreamlyWithSender(t.Context(), name, []Message{{Role: "user", Content: prompt}}, &APIConfig{APIKey: &key}, nil, nil, func(answer, thought *string) error {
				if answer != nil {
					received = append(received, *answer)
				}
				return nil
			})
			if err == nil {
				t.Fatal("stream returned success for an error response")
			}
			for _, item := range received {
				if item == "[DONE]" {
					t.Fatalf("false DONE after %v", err)
				}
			}
		})
	}
}

func TestAliyunChatRejectsErrorResponses(t *testing.T) {
	for _, testCase := range []struct {
		name   string
		status int
		body   string
	}{
		{name: "HTTP failure", status: http.StatusUnauthorized, body: `{"error":"invalid key"}`},
		{name: "business error", status: http.StatusOK, body: `{"error":{"message":"rate limit"}}`},
		{name: "missing answer", status: http.StatusOK, body: `{"choices":[{"message":{}}]}`},
	} {
		t.Run(testCase.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(testCase.status)
				fmt.Fprint(w, testCase.body)
			}))
			defer server.Close()
			model := aliyunTestModel(server.URL)
			key, name, prompt := "test-key", "qwen-flash", "hello"
			if response, err := model.ChatWithMessages(t.Context(), name, []Message{{Role: "user", Content: prompt}}, &APIConfig{APIKey: &key}, nil, nil); err == nil || response != nil {
				t.Fatalf("Chat() = %#v, %v", response, err)
			}
		})
	}
}

func TestAliyunListModelsUsesConfiguredEndpoint(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet || r.URL.Path != "/models" {
			t.Errorf("request = %s %s", r.Method, r.URL.Path)
		}
		fmt.Fprint(w, `{"data":[{"id":"qwen-flash"}]}`)
	}))
	defer server.Close()
	model := aliyunTestModel(server.URL)
	key := "test-key"
	models, err := discoveredModelNames(model.ListModels(t.Context(), &APIConfig{APIKey: &key}))
	if err != nil || len(models) != 1 || models[0] != "qwen-flash" {
		t.Fatalf("ListModels() = %#v, %v", models, err)
	}
}

func TestAliyunListModelsRejectsBusinessError(t *testing.T) {
	for _, test := range []struct {
		name   string
		status int
		body   string
		want   string
	}{
		{"business error", http.StatusOK, `{"error":{"message":"bad key: test-secret-key"}}`, "aliyun: model list error"},
		{"partial inventory with error", http.StatusOK, `{"data":[{"id":"must-not-escape"}],"error":{"message":"bad key: test-secret-key"}}`, "aliyun: model list error"},
		{"HTTP error", http.StatusUnauthorized, `{"error":{"message":"bad key: test-secret-key"}}`, "aliyun: API request failed with status 401"},
	} {
		t.Run(test.name, func(t *testing.T) {
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodGet || r.URL.Path != "/models" || r.Header.Get("Authorization") != "Bearer test-secret-key" || r.ContentLength > 0 {
					t.Error("invalid model inventory request")
				}
				w.WriteHeader(test.status)
				fmt.Fprint(w, test.body)
			}))
			model := aliyunTestModel(server.URL)
			key := "test-secret-key"
			config := &APIConfig{APIKey: &key}
			// Inventory failures must not publish partial models or echo a
			// supplier response that can contain credentials.
			if listed, err := discoveredModelNames(model.ListModels(t.Context(), config)); listed != nil || err == nil || err.Error() != test.want {
				t.Fatalf("ListModels() = %#v, %v", listed, err)
			}
			if err := model.CheckConnection(t.Context(), config); err == nil || err.Error() != test.want {
				t.Fatalf("CheckConnection() error = %v", err)
			}
		})
	}
}

func TestAliyunEinoHistoryAndCapabilities(t *testing.T) {
	checkBoundToolsAndHistory(t, "qwen-plus", &Model{Tools: &ModelTools{Support: true}}, func(url string) ModelDriver { return aliyunTestModel(url) })
	key, name := "test", "qwen-flash"
	for _, info := range []*Model{{}, {Tools: &ModelTools{Support: false}}} {
		base := NewEinoChatModel(NewChatModel(aliyunTestModel("http://fixture.invalid"), &name, &APIConfig{APIKey: &key, ModelInfo: info}), nil)
		if _, err := base.WithTools([]*schema.ToolInfo{{Name: "search"}}); !errors.Is(err, ErrUnsupportedCapability) {
			t.Fatal("unsupported tools bound", err)
		}
	}
}

func TestAliyunToolChoice(t *testing.T) {
	tool := Message{Role: "tool", Content: "result", ToolCallID: "call"}
	for _, tc := range []struct {
		name, option, want string
		history            []Message
	}{
		{"qwen-flash", "", "auto", nil},
		{"qwen-flash", "auto", "none", []Message{tool}},
		{"qwen-flash-2025-07-28", "auto", "none", []Message{tool}},
		{"qwen-flash", "required", "required", []Message{tool}},
		{"qwen-flash", "none", "none", nil},
		{"qwen-plus", "auto", "auto", []Message{tool}},
		{"qwen-flash", "auto", "auto", []Message{tool, {Role: "user", Content: "next"}}},
		{"qwen-flash", "", "auto", []Message{{Role: "tool"}}},
	} {
		if got := aliyunToolChoice(tc.name, tc.history, &tc.option); got != tc.want {
			t.Errorf("%s %s choice=%s, want %s", tc.name, tc.option, got, tc.want)
		}
	}
}

func TestAliyunStreamingToolResults(t *testing.T) {
	const first = `data: {"choices":[{"delta":{"content":null,"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"get","arguments":"{\"q\":"}}]}}]}` + "\n\n"
	const last = `data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"1}"}}]},"finish_reason":"tool_calls"}]}` + "\n\n"
	const done = "data: [DONE]\n\n"
	for _, tc := range []struct {
		name, wire           string
		cancel, failSend, ok bool
	}{
		{name: "tool finish", wire: first + last, ok: true},
		{name: "done", wire: first + last + done, ok: true},
		{name: "truncated", wire: first},
		{name: "invalid arguments", wire: first + done},
		{name: "unbound tool", wire: strings.Replace(first, `"get"`, `"other"`, 1) + last + done},
		{name: "missing call", wire: `data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}` + "\n\n" + done},
		{name: "length", wire: first + strings.Replace(last, "tool_calls\"}]}", "length\"}]}", 1) + done},
		{name: "cancel", wire: first + last + done, cancel: true},
		{name: "sender", wire: first + last + done, failSend: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var req struct {
					Tools      []any
					ToolChoice string `json:"tool_choice"`
					Stream     bool
				}
				if json.NewDecoder(r.Body).Decode(&req) != nil || !req.Stream || len(req.Tools) != 1 || req.ToolChoice != "auto" {
					t.Error("missing tools or stream settings")
				}
				io.WriteString(w, tc.wire)
			}))
			key := "fixture"
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			if tc.cancel {
				cancel()
			}
			stale := []map[string]any{{"id": "stale"}}
			config := &ChatConfig{Tools: []any{map[string]any{"type": "function", "function": map[string]any{"name": "get"}}}, ToolCallsResult: &stale}
			var seen []string
			err := aliyunTestModel(srv.URL).ChatStreamlyWithSender(ctx, "qwen-flash", []Message{{Role: "user", Content: "test"}}, &APIConfig{Context: ctx, APIKey: &key}, config, nil, func(content, reason *string) error {
				if tc.failSend {
					return io.ErrClosedPipe
				}
				if reason != nil || content == nil {
					t.Fatal("unexpected reasoning")
				}
				seen = append(seen, *content)
				return nil
			})
			if tc.ok {
				if err != nil || len(stale) != 1 || stale[0]["id"] != "c1" || stale[0]["function"].(map[string]any)["arguments"] != `{"q":1}` || len(seen) != 1 || seen[0] != "[DONE]" {
					t.Fatalf("calls=%v seen=%v err=%v", stale, seen, err)
				}
			} else if err == nil || len(stale) != 0 || len(seen) != 0 || tc.failSend && !errors.Is(err, io.ErrClosedPipe) || tc.cancel && !errors.Is(err, context.Canceled) {
				t.Fatalf("failed stream published results %v %v %v", stale, seen, err)
			}
		})
	}
}

func TestAliyunQwen3ThinkingWire(t *testing.T) {
	for _, test := range []struct {
		name   string
		config *ChatConfig
		want   any
	}{
		{"QWEN3-VL-PLUS", nil, false},
		{"custom/Qwen3-32B", &ChatConfig{}, false},
		{"qwen3-vl-plus", &ChatConfig{Thinking: new(bool)}, false},
		{"qwen3-vl-plus", &ChatConfig{Thinking: new(true)}, true},
		{"qwen-flash", nil, nil},
	} {
		t.Run(test.name, func(t *testing.T) {
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body map[string]any
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body["enable_thinking"] != test.want {
					t.Errorf("enable_thinking = %v, want %v; error %v", body["enable_thinking"], test.want, err)
				}
				if body["stream"] == true {
					fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"content\":\"answer\"}}]}\n\ndata: [DONE]\n\n")
				} else {
					fmt.Fprint(w, `{"choices":[{"message":{"content":"answer"}}]}`)
				}
			}))
			driver := aliyunTestModel(server.URL)
			api := &APIConfig{APIKey: stringPtr("fixture")}
			msgs := []Message{{Role: "user", Content: "q"}}
			if _, err := driver.ChatWithMessages(t.Context(), test.name, msgs, api, test.config, nil); err != nil {
				t.Fatal(err)
			}
			if err := driver.ChatStreamlyWithSender(t.Context(), test.name, msgs, api, test.config, nil, func(*string, *string) error { return nil }); err != nil {
				t.Fatal(err)
			}
			other, err := openAIChatBody(test.name, msgs, test.config, false)
			if _, found := other["enable_thinking"]; err != nil || found {
				t.Fatal("DashScope option leaked to OpenAI", err)
			}
		})
	}
}
