package models

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"testing"

	"github.com/cloudwego/eino/schema"
)

type toolProviderCase struct {
	provider, name string
	build          func(map[string]string, URLSuffix) ModelDriver
}

func hostedToolProviders() []toolProviderCase {
	return []toolProviderCase{
		{"HuaweiCloud", "deepseek-v4-pro", func(urls map[string]string, suffix URLSuffix) ModelDriver { return NewHuaweiCloudModel(urls, suffix) }},
		{"Qiniu", "deepseek/deepseek-v4-flash", func(urls map[string]string, suffix URLSuffix) ModelDriver { return NewQiniuModel(urls, suffix) }},
		{"SILICONFLOW", "Pro/deepseek-ai/DeepSeek-V4-Pro", func(urls map[string]string, suffix URLSuffix) ModelDriver { return NewSiliconFlowModel(urls, suffix) }},
		{"Jina", "jina-vlm", func(urls map[string]string, suffix URLSuffix) ModelDriver { return NewJinaModel(urls, suffix) }},
	}
}

func (tc toolProviderCase) driver(url string) ModelDriver {
	return tc.build(map[string]string{"default": url}, URLSuffix{Chat: "chat/completions"})
}

func TestHostedAgentToolHistory(t *testing.T) {
	for _, tc := range hostedToolProviders() {
		t.Run(tc.provider, func(t *testing.T) {
			checkBoundToolsAndHistory(t, tc.name, &Model{Tools: &ModelTools{Support: true}}, tc.driver)
			disabled := NewChatModel(tc.driver("https://unused.invalid"), &tc.name, &APIConfig{ModelInfo: &Model{}})
			if _, err := NewEinoChatModel(disabled, nil).WithTools([]*schema.ToolInfo{{Name: "search"}}); !errors.Is(err, ErrUnsupportedCapability) {
				t.Fatal("catalog did not opt in", err)
			}
		})
	}
}

func TestHostedAgentToolCatalog(t *testing.T) {
	expected := map[string]int{"HuaweiCloud": 14, "Qiniu": 45, "SILICONFLOW": 7, "Jina": 1}
	for _, tc := range hostedToolProviders() {
		t.Run(tc.provider, func(t *testing.T) {
			p := voiceCatalog(t, tc.provider)
			matched, count := false, 0
			for _, m := range p.Models {
				if m.Tools != nil && m.Tools.Support {
					count++
					if m.Name == tc.name {
						matched = true
					}
				}
			}
			if !matched || count != expected[tc.provider] {
				t.Fatalf("model enabled = %v, enabled tools: %d", matched, count)
			}
		})
	}
}

func TestHostedAgentToolFailures(t *testing.T) {
	for _, tc := range hostedToolProviders() {
		t.Run(tc.provider, func(t *testing.T) {
			srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body map[string]any
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body["tool_choice"] != "required" || body["tools"] == nil {
					t.Error("lost tool binding", err)
				}
				if r.Header.Get("Authorization") != "Bearer fixture" {
					t.Error("bad authorization")
				}
				if body["stream"] == true {
					io.WriteString(w, "data: {\"choices\":[{\"delta\":{\"tool_calls\":[{\"index\":0,\"id\":\"call\",\"function\":{\"name\":\"find\",\"arguments\":\"{}\"}}]}}]}\n\n")
					return
				}
				fmt.Fprint(w, `{"choices":[{"message":{"content":null,"tool_calls":[{"id":"call","function":{"name":"find","arguments":"{"}}]}}]}`)
			}))
			d := tc.driver(srv.URL)
			api := &APIConfig{APIKey: stringPtr("fixture")}
			stale := []map[string]any{{"id": "old"}}
			config := &ChatConfig{Tools: []map[string]any{{"type": "function", "function": map[string]any{"name": "find"}}}, ToolChoice: stringPtr("required"), ToolCallsResult: &stale, UsageResult: &TokenUsage{}}
			msgs := []Message{{Role: "user", Content: "q"}}
			if _, err := d.ChatWithMessages(t.Context(), tc.name, msgs, api, config, nil); err == nil {
				t.Fatal("accepted malformed tool arguments")
			}
			sender := func(*string, *string) error { t.Error("incomplete stream was published"); return nil }
			if err := d.ChatStreamlyWithSender(t.Context(), tc.name, msgs, api, config, nil, sender); err == nil || stale != nil || config.UsageResult != nil {
				t.Fatal("truncated tool result escaped", err, stale, config.UsageResult)
			}
			ctx, cancel := context.WithCancel(t.Context())
			cancel()
			api.Context = ctx
			stale = []map[string]any{{"id": "old"}}
			if err := d.ChatStreamlyWithSender(ctx, tc.name, msgs, api, config, nil, sender); !errors.Is(err, context.Canceled) || stale != nil {
				t.Fatal("cancellation lost", err, stale)
			}
		})
	}
}
