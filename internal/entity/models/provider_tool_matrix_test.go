package models

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"path/filepath"
	"strings"
	"testing"
)

// Use the registered constructors, including their provider-specific payload builders.
// The shared probe verifies tool-only generation, replay with a result, indexed SSE
// fragments, isolation of a later text call and an explicitly disabled binding.
func TestHostedToolBindings(t *testing.T) {
	manager, err := NewProviderManager(filepath.Join("..", "..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}

	for _, tc := range []struct{ provider, model string }{
		{"302.AI", "gpt-3.5-turbo"},
		{"Astraflow", "MiniMax-M2"},
		{"Avian", "deepseek/deepseek-v3.2"},
		{"BaiChuan", "Baichuan-M2"},
		{"CometAPI", "claude-sonnet-4-6"},
		{"DeepInfra", "deepseek-ai/DeepSeek-V3.2"},
		{"FuturMix", "claude-haiku-4-5-20251001"},
		{"Groq", "groq/compound"},
		{"Tencent Hunyuan", "deepseek-v3.2"},
		{"Jiekou.AI", "deepseek-v4-flash"},
		{"LongCat", "LongCat-2.0-Preview"},
		{"Mistral", "codestral-latest"},
		{"n1n", "claude-sonnet-4-6"},
		{"NovitaAI", "deepseek/deepseek-v4-pro"},
		{"NVIDIA", "abacusai/dracarys-llama-3.1-70b-instruct"},
		{"OpenRouter", "google/gemma-4-31b-it"},
		{"OrcaRouter", "orcarouter/auto"},
		{"PPIO", "01-ai/yi-1.5-34b-chat"},
		{"StepFun", "step-1-128k"},
		{"TogetherAI", "Qwen/Qwen3-Coder-480B-A35B-Instruct-FP8"},
		{model: "claude-3-5-sonnet", provider: "TokenHub"},
		{"TokenPony", "deepseek-ocr"},
		{"Upstage", "solar-mini"},
		{"xAI", "grok-3"},
		{"XunFei Spark", "spark-x"},
		{"GPUStack", "local-chat"},
		{"HuggingFace", "local-chat"},
		{"LM-Studio", "local-chat"},
		{"LocalAI", "local-chat"},
		{"ModelScope", "local-chat"},
		{"VLLM", "local-chat"},
	} {
		t.Run(tc.provider, func(t *testing.T) {
			info := &Model{Name: tc.model, Tools: &ModelTools{Support: true}}
			if tc.model != "local-chat" {
				entry, err := manager.GetModelByName(tc.provider, tc.model)
				if err != nil {
					t.Fatal(err)
				}
				info = entry
				if info == nil || info.Tools == nil || !info.Tools.Support {
					t.Fatal("enabled catalog entry missing", tc.model)
				}
			}
			reasoningField := "reasoning_content"
			if tc.provider == "OpenRouter" {
				reasoningField = "reasoning"
			}
			checkBoundToolWire(t, tc.model, info, reasoningField, func(url string) ModelDriver {
				driver, err := NewModelFactory().CreateModelDriver(tc.provider, map[string]string{"default": url}, URLSuffix{Chat: "chat"})
				if err != nil {
					t.Fatal(err)
				}
				return driver
			})
		})
	}
}

func TestHostedToolsPreserveThinkingAndFragmentedIdentity(t *testing.T) {
	for _, tc := range []struct{ provider, payload string }{
		{"NovitaAI", `{"content":"<thi"}`},
		{"Avian", `{"reasoning":"plan","content":"ok"}`},
		{"Mistral", `{"content":[{"type":"thinking","thinking":[{"type":"text","text":"plan"}]},{"type":"text","text":"ok"}]}`},
	} {
		t.Run(tc.provider, func(t *testing.T) {
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				fmt.Fprintf(w, "data: {\"choices\":[{\"delta\":%s}]}\n\n", tc.payload)
				if tc.provider == "NovitaAI" {
					fmt.Fprint(w, "data: "+`{"choices":[{"delta":{"content":"nk>plan</think>ok"}}]}`+"\n\n")
				}
				for _, frame := range []string{
					`{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"id-","function":{"name":"sear","arguments":"{\"q\":\"中"}}]}}]}`,
					`{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"1","function":{"name":"ch","arguments":"文\"}"}}]},"finish_reason":"tool_calls"}]}`,
					`{"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":4,"total_tokens":7}}`,
					"[DONE]",
				} {
					fmt.Fprintf(w, "data: %s\n\n", frame)
				}
			}))
			driver, err := NewModelFactory().CreateModelDriver(tc.provider, map[string]string{"default": server.URL}, URLSuffix{Chat: "chat"})
			if err != nil {
				t.Fatal(err)
			}
			key := "fixture"
			cfg := &ChatConfig{Tools: []map[string]any{{"type": "function", "function": map[string]any{"name": "search"}}}}
			var text, thoughts strings.Builder
			err = driver.ChatStreamlyWithSender(t.Context(), "sample", []Message{{Role: "user", Content: "question"}}, &APIConfig{APIKey: &key}, cfg, nil, func(content, reason *string) error {
				if content != nil {
					text.WriteString(*content)
				}
				if reason != nil {
					thoughts.WriteString(*reason)
				}
				return nil
			})
			if err != nil || text.String() != "ok[DONE]" || thoughts.String() != "plan" || cfg.ToolCallsResult == nil || cfg.UsageResult == nil || cfg.UsageResult.TotalTokens != 7 {
				t.Fatalf("content=%q reasoning=%q err=%v usage=%v", text.String(), thoughts.String(), err, cfg.UsageResult)
			}
			calls, err := toolCallsFromInternal(*cfg.ToolCallsResult)
			if err != nil || len(calls) != 1 || calls[0].ID != "id-1" || calls[0].Function.Arguments != `{"q":"中文"}` || calls[0].Function.Name != "search" {
				t.Fatalf("calls=%+v err=%v", calls, err)
			}
		})
	}
}

func TestHostedToolsRejectIncompleteAndUnboundReplies(t *testing.T) {
	for _, frame := range []string{
		`{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"one","function":{"name":"search","arguments":"{}"}}]}}]}`,
		`{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"one","function":{"name":"missing","arguments":"{}"}}]},"finish_reason":"tool_calls"}]}`,
		`{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"one","function":{"name":"search","arguments":"{"}}]},"finish_reason":"tool_calls"}]}`,
		`{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"one","function":{"name":"search","arguments":"{}"}}]},"finish_reason":"length"}]}`,
		`{"error":{"message":"fixture-private"}}`,
	} {
		server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { fmt.Fprintf(w, "data: %s\n\n", frame) }))
		key := "fixture"
		driver := NewNovitaModel(map[string]string{"default": server.URL}, URLSuffix{Chat: "chat"})
		cfg := &ChatConfig{Tools: []map[string]any{{"type": "function", "function": map[string]any{"name": "search"}}}}
		ctx, cancel := context.WithCancel(t.Context())
		err := driver.ChatStreamlyWithSender(ctx, "sample", []Message{{Role: "user", Content: "go"}}, &APIConfig{APIKey: &key}, cfg, nil, func(content, reason *string) error {
			t.Fatal("a failed tool response emitted a success frame")
			return io.ErrUnexpectedEOF
		})
		cancel()
		if err == nil || strings.Contains(err.Error(), "fixture-private") || cfg.ToolCallsResult != nil || cfg.UsageResult != nil {
			t.Fatalf("invalid result accepted: %v", err)
		}
	}
}

func TestSparkToolRouteIsScopedToTheSelectedInstanceAndTurn(t *testing.T) {
	const official = "https://spark-api-open.xf-yun.com"
	const v1, v2, x2 = "v1/chat/completions", "v2/chat/completions", "x2/chat/completions"
	cfg := &ChatConfig{Tools: []map[string]any{{"type": "function", "function": map[string]any{"name": "lookup"}}}}
	result := Message{Role: "tool", ToolCallID: "one", Content: "ok"}
	for _, tc := range []struct {
		host, route, name string
		config            *ChatConfig
		history           []Message
		want              string
	}{
		{official, v2, "spark-x", cfg, nil, x2},
		{official, v2, "spark-x", nil, []Message{result}, x2},
		{official, v2, "spark-x", nil, []Message{result, {Role: "user", Content: "new"}}, v2},
		{official, v2, "spark-x", nil, nil, v2},
		{official, v2, "Spark-Max", cfg, nil, v1},
		{official, "custom", "spark-x", cfg, nil, "custom"},
		{official + "/v2", v2, "spark-x", cfg, nil, v2},
		{"https://private.invalid", v2, "spark-x", cfg, nil, v2},
	} {
		driver := NewXunFeiModel(map[string]string{"default": official, "active": tc.host}, URLSuffix{Chat: tc.route})
		region := "active"
		selected := driver.driverForModel(tc.name, tc.history, &APIConfig{Region: &region}, tc.config)
		if selected.URLSuffix.Chat != tc.want || driver.URLSuffix.Chat != tc.route || selected.BaseURL["active"] != tc.host {
			t.Fatalf("route=%s, original=%s, want=%s", selected.URLSuffix.Chat, driver.URLSuffix.Chat, tc.want)
		}
	}
}
