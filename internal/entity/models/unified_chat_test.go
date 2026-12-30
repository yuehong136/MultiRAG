package models

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"

	"multirag/internal/common"
)

func TestUnifiedChatProviderWire(t *testing.T) {
	for _, provider := range []string{"Groq", "NVIDIA", "LongCat", "SILICONFLOW", "302.AI", "Tongyi-Qianwen", "Astraflow", "Avian", "BaiChuan", "BaiduYiyan", "CometAPI", "DeepInfra", "FuturMix", "Azure-OpenAI", "GPUStack", "GreenPT", "HuaweiCloud", "HuggingFace", "Tencent Hunyuan", "Jiekou.AI", "Mistral", "ModelScope", "n1n", "NovitaAI", "OpenAI", "OpenRouter", "GiteeAI", "LocalAI", "LM-Studio", "MiniMax", "Moonshot", "Jina", "OpenAI-API-Compatible", "OrcaRouter", "PPIO", "Qiniu", "Perplexity", "RAGcon", "StepFun", "Upstage", "TokenHub", "TokenPony", "TogetherAI", "vLLM", "Xinference", "xAI", "VolcEngine", "Xiaomi", "XunFei Spark", "Zhipu-AI"} {
		t.Run(provider, func(t *testing.T) {
			var received atomic.Int32
			azure := provider == "Azure-OpenAI"
			path := "/selected/chat/completions"
			if provider == "HuggingFace" || provider == "OpenAI-API-Compatible" {
				path = "/selected/v1/chat/completions"
			}
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				received.Add(1)
				var req struct {
					Model   string
					Stream  bool
					Options map[string]bool `json:"stream_options"`
					Tools   []any
				}
				if json.NewDecoder(r.Body).Decode(&req) != nil || r.Method != http.MethodPost {
					t.Error("invalid chat POST")
					return
				}
				if azure {
					if r.URL.RequestURI() != "/selected/deployments/bound/chat/completions?api-version=2024-10-21" || r.Header.Get("Authorization") != "" || r.Header.Get("api-key") != "fixture" || req.Model != "" {
						t.Error("wrong Azure endpoint or authentication")
					}
				} else if provider == "Xiaomi" {
					if r.URL.Path != path || r.Header.Get("api-key") != "fixture" || r.Header.Get("Authorization") != "" || req.Model != "bound" {
						t.Error("wrong Xiaomi endpoint or authentication")
					}
				} else if r.URL.Path != path || r.Header.Get("Authorization") != "Bearer fixture" || req.Model != "bound" {
					t.Error("changed endpoint, credential or selected model")
				}
				if req.Stream != (r.Header.Get("Accept") == "text/event-stream") || req.Options["include_usage"] != req.Stream || (!req.Stream && req.Options != nil) {
					t.Error("wrong stream usage or content negotiation")
				}
				if req.Stream {
					w.Header().Set("Content-Type", "text/event-stream")
					if len(req.Tools) > 0 {
						fmt.Fprintln(w, `data: {"id":"bound-tool","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call","type":"function","function":{"name":"search","arguments":"{\"q\":"}}]}}]}`)
						fmt.Fprintln(w, "\n"+`data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"1}"}}]},"finish_reason":"tool_calls"}],"usage":{"total_tokens":1}}`)
					} else if provider == "TokenPony" {
						fmt.Fprintln(w, `data: {"id":"bound-text","choices":[{"index":0,"delta":{"content":"answer"}}]}`)
						fmt.Fprintln(w, "\n"+`data: {"finish_reason":"stop"}`)
					} else {
						fmt.Fprintln(w, `data: {"id":"bound-text","choices":[{"index":0,"delta":{"content":"answer"},"finish_reason":"stop"}],"usage":{"total_tokens":1}}`)
					}
					fmt.Fprint(w, "\n"+`data: {"choices":[],"usage":{"prompt_tokens":4,"completion_tokens":3,"total_tokens":7}}`+"\n\ndata: [DONE]\n\n")
					return
				}
				if len(req.Tools) > 0 {
					fmt.Fprint(w, `{"id":"bound-tool","choices":[{"message":{"content":null,"tool_calls":[{"id":"call","type":"function","function":{"name":"search","arguments":"{\"q\":1}"}}]},"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":4,"completion_tokens":3,"total_tokens":7}}`)
				} else {
					fmt.Fprint(w, `{"id":"bound-text","choices":[{"message":{"content":"answer","reasoning_content":"reason"},"finish_reason":"stop"}],"usage":{"prompt_tokens":4,"completion_tokens":3,"total_tokens":7}}`)
				}
			}))
			driver, err := NewModelFactory().CreateModelDriver(provider, map[string]string{"default": server.URL + "/selected"}, URLSuffix{Chat: "chat/completions"})
			if err != nil {
				t.Fatal(err)
			}
			key := "fixture"
			if azure {
				key = `{"api_key":"fixture","api_version":"2024-10-21"}`
			}
			api := &APIConfig{APIKey: &key}
			input := []Message{{Role: "user", Content: "question"}}
			for _, tools := range []bool{false, true} {
				config := &ChatConfig{collectUsage: true}
				if provider == "Zhipu-AI" {
					enabled := true
					config.Thinking = &enabled
				}
				id := "bound-text"
				if tools {
					config.Tools = []map[string]any{{"type": "function", "function": map[string]any{"name": "search"}}}
					id = "bound-tool"
				}
				usage := common.ModelUsage{Reported: true, TotalTokens: 123}
				reply, e := driver.ChatWithMessages(t.Context(), "bound", input, api, config, &usage)
				if e != nil || reply == nil || reply.Usage == nil || !usage.Reported || usage.RequestID != id || usage.TotalTokens != 7 || usage.InputTokens != 4 || usage.OutputTokens != 3 {
					t.Fatalf("incomplete response %v %+v", e, usage)
				}
				if tools {
					if len(reply.ToolCalls) != 1 || reply.ToolCalls[0]["id"] != "call" {
						t.Fatal("missing tool call")
					}
				} else if reply.Answer == nil || *reply.Answer != "answer" || reply.ReasoningContent == nil || *reply.ReasoningContent != "reason" {
					t.Fatal("lost response or reasoning")
				}
				for _, fail := range []bool{false, true} {
					var text strings.Builder
					err = driver.ChatStreamlyWithSender(t.Context(), "bound", input, api, config, &usage, func(content, _ *string) error {
						if content != nil {
							if fail && *content == "[DONE]" {
								return io.ErrClosedPipe
							}
							text.WriteString(*content)
						}
						return nil
					})
					if fail {
						if !errors.Is(err, io.ErrClosedPipe) || usage.Reported || usage.TotalTokens != 0 || usage.RequestID != "" || config.UsageResult != nil || config.ToolCallsResult != nil && len(*config.ToolCallsResult) != 0 {
							t.Fatalf("failed sender leaked state %v %+v", err, usage)
						}
						continue
					}
					if err != nil || !usage.Reported || usage.RequestID != id || usage.TotalTokens != 7 || usage.InputTokens != 4 || usage.OutputTokens != 3 || config.UsageResult == nil || config.UsageResult.TotalTokens != 7 {
						t.Fatalf("lost terminal usage %v %+v", err, usage)
					}
					if tools {
						if text.String() != "[DONE]" || config.ToolCallsResult == nil || len(*config.ToolCallsResult) != 1 || (*config.ToolCallsResult)[0]["id"] != "call" {
							t.Fatal("partial tool stream")
						}
					} else if text.String() != "answer[DONE]" {
						t.Fatal("partial text stream")
					}
				}
			}
			ctx, cancel := context.WithCancel(t.Context())
			cancel()
			if _, err = driver.ChatWithMessages(ctx, "bound", input, api, nil, nil); !errors.Is(err, context.Canceled) || received.Load() != 6 {
				t.Fatal("cancellation or duplicate requests", err, received.Load())
			}
		})
	}
}

func TestUnifiedChatRejectsBrokenUsageAndHTTPFailure(t *testing.T) {
	for _, provider := range []string{"SILICONFLOW", "Tongyi-Qianwen", "Groq", "CometAPI", "Azure-OpenAI", "GPUStack", "GreenPT", "HuaweiCloud", "HuggingFace", "Tencent Hunyuan", "Jiekou.AI", "Mistral", "ModelScope", "n1n", "NovitaAI", "OpenAI", "OpenRouter", "GiteeAI", "LocalAI", "LM-Studio", "MiniMax", "Moonshot", "Jina", "OpenAI-API-Compatible", "OrcaRouter", "PPIO", "Qiniu", "Perplexity", "RAGcon", "StepFun", "Upstage", "TokenHub", "TokenPony", "TogetherAI", "vLLM", "Xinference", "xAI", "VolcEngine", "Xiaomi", "XunFei Spark", "Zhipu-AI"} {
		t.Run(provider, func(t *testing.T) {
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var req struct{ Stream bool }
				if json.NewDecoder(r.Body).Decode(&req) != nil {
					t.Error("malformed request")
					return
				}
				if strings.Contains(r.URL.Path, "/deny/") {
					http.Error(w, "private-body: fixture-secret", http.StatusUnauthorized)
					return
				}
				if req.Stream {
					fmt.Fprint(w, `data: {"id":"old","choices":[{"delta":{"content":"answer"},"finish_reason":"stop"}],"usage":{"total_tokens":3}}`+"\n\n"+`data: {"choices":[],"usage":{"prompt_tokens":-1}}`+"\n\ndata: [DONE]\n\n")
				} else {
					fmt.Fprint(w, `{"id":"old","choices":[{"message":{"content":"answer"}}],"usage":{"completion_tokens":"private-body"}}`)
				}
			}))
			for _, route := range []string{"deny", "broken"} {
				d, err := NewModelFactory().CreateModelDriver(provider, map[string]string{"default": server.URL + "/" + route}, URLSuffix{Chat: "chat"})
				if err != nil {
					t.Fatal(err)
				}
				usage := common.ModelUsage{RequestID: "previous", Reported: true, TotalTokens: 42}
				cfg := &ChatConfig{collectUsage: true}
				input := []Message{{Role: "user", Content: "hello"}}
				api := &APIConfig{APIKey: stringPtr("fixture-secret")}
				reply, err := d.ChatWithMessages(t.Context(), "bound", input, api, cfg, &usage)
				if err == nil || reply != nil || usage.Reported || usage.RequestID != "" || usage.TotalTokens != 0 || strings.Contains(err.Error(), "private-body") || strings.Contains(err.Error(), "fixture-secret") || route == "deny" && !strings.Contains(err.Error(), "401") {
					t.Fatal("failed HTTP or usage published a response", route, err, usage)
				}
				done := false
				err = d.ChatStreamlyWithSender(t.Context(), "bound", input, api, cfg, &usage, func(c, _ *string) error {
					done = done || (c != nil && *c == "[DONE]")
					return nil
				})
				if err == nil || done || usage.Reported || usage.RequestID != "" || cfg.UsageResult != nil || strings.Contains(err.Error(), "private-body") || strings.Contains(err.Error(), "fixture-secret") {
					t.Fatal("failed stream published state", route, err, usage)
				}
			}
		})
	}
}

func TestAzureDeploymentStreamOptionsAreRequestScoped(t *testing.T) {
	var calls atomic.Int32
	versions := map[string]bool{"2024-02-01": false, "2024-09-01-preview": true, "2024-10-21": true, "latest": true}
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		version := r.URL.Query().Get("api-version")
		include, known := versions[version]
		if !known || len(r.URL.Query()) != 1 || r.URL.EscapedPath() != "/api/deployments/account%2F"+version+"/chat/completions" || r.Header.Get("api-key") != "key-"+version || r.Header.Get("Authorization") != "" {
			t.Error("mixed credentials or deployments")
		}
		var body map[string]any
		if json.NewDecoder(r.Body).Decode(&body) != nil {
			t.Error("invalid Azure body")
		}
		opts, ok := body["stream_options"].(map[string]any)
		if include != ok || (include && opts["include_usage"] != true) || (!include && body["stream_options"] != nil) || body["model"] != nil {
			t.Error("stream options do not match deployment version")
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, `data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}`+"\n\n")
		if include {
			fmt.Fprint(w, `data: {"choices":[],"usage":{"prompt_tokens":2,"completion_tokens":1}}`+"\n\n")
		}
		fmt.Fprint(w, "data: [DONE]\n\n")
	}))
	d := NewAzureOpenAIModel(map[string]string{"default": server.URL + "/api"}, URLSuffix{Chat: "chat/completions"})
	input := []Message{{Role: "user", Content: "hello"}}
	for _, bad := range []string{`{"api_key":"secret","api_version":"2024-10-21?private=x"}`, `{"api_key":"secret","api_version":false}`, `{"api_version":"latest"}`, `["secret"]`, `{"api_key":"secret"`} {
		usage := common.ModelUsage{Reported: true, TotalTokens: 11}
		if reply, err := d.ChatWithMessages(t.Context(), "selected", input, &APIConfig{APIKey: &bad}, nil, &usage); err == nil || reply != nil || usage.Reported || strings.Contains(err.Error(), "secret") {
			t.Fatal("invalid credential sent or logged")
		}
	}
	if calls.Load() != 0 {
		t.Fatal("invalid Azure selection reached the provider")
	}
	t.Run("versions", func(t *testing.T) {
		for version, include := range versions {
			t.Run(version, func(t *testing.T) {
				t.Parallel()
				key := fmt.Sprintf(`{"api_key":"key-%s","api_version":"%s"}`, version, version)
				api := &APIConfig{APIKey: &key}
				var usage common.ModelUsage
				var text strings.Builder
				err := d.ChatStreamlyWithSender(t.Context(), "account/"+version, input, api, nil, &usage, func(c, _ *string) error {
					if c != nil {
						text.WriteString(*c)
					}
					return nil
				})
				if err != nil || text.String() != "ok[DONE]" || usage.Reported != include || (include && usage.TotalTokens != 3) || *api.APIKey != key || api.Context != nil {
					t.Fatal("mixed version state", err, usage)
				}
			})
		}
	})
	if calls.Load() != int32(len(versions)) || !OpenAIParserConfig.RequestStreamUsage {
		t.Fatal("duplicate calls or global parser changed", calls.Load())
	}
}

func TestCometEmbeddingUsageCommitsAfterTheLastBatch(t *testing.T) {
	var calls atomic.Int32
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		var req struct{ Input []string }
		if r.Header.Get("Authorization") != "Bearer synthetic" || r.URL.Path != "/selected/embeddings" || json.NewDecoder(r.Body).Decode(&req) != nil || len(req.Input) == 0 {
			t.Error("invalid embeddings request")
			return
		}
		if req.Input[0] == "blocked" {
			http.Error(w, "private-response: synthetic", http.StatusUnauthorized)
			return
		}
		items := make([]map[string]any, len(req.Input))
		for i := range items {
			items[len(items)-1-i] = map[string]any{"index": i, "embedding": []float64{float64(i), 0.5}}
		}
		json.NewEncoder(w).Encode(map[string]any{"id": "vector-request", "data": items, "usage": map[string]int{"prompt_tokens": len(req.Input)}})
	}))
	d := NewCometAPIModel(map[string]string{"default": server.URL + "/selected"}, URLSuffix{Embedding: "embeddings"})
	api := &APIConfig{APIKey: stringPtr("synthetic")}
	input := make([]string, 33)
	for i := range input {
		input[i] = "allowed"
	}
	var usage common.ModelUsage
	rows, err := d.Embed(t.Context(), stringPtr("bound"), input, api, &EmbeddingConfig{Dimension: 2}, &usage)
	if err != nil || len(rows) != 33 || rows[2].Embedding[0] != 2 || !usage.Reported || usage.TotalTokens != 33 || usage.RequestID != "vector-request" || calls.Load() != 2 {
		t.Fatal("missing or unordered embeddings", err, usage)
	}
	input[32] = "blocked"
	rows, err = d.Embed(t.Context(), stringPtr("bound"), input, api, &EmbeddingConfig{Dimension: 2}, &usage)
	if err == nil || rows != nil || usage.Reported || usage.TotalTokens != 0 || usage.RequestID != "" || !strings.Contains(err.Error(), "401") || strings.Contains(err.Error(), "private-response") || strings.Contains(err.Error(), "synthetic") || calls.Load() != 4 {
		t.Fatal("failed embedding leaked results, credentials or usage", err, usage)
	}
}

func TestUnifiedReasoningFieldSelection(t *testing.T) {
	for _, tc := range []struct {
		name     string
		parser   ParserConfig
		expected string
	}{
		{"default", OpenAIParserConfig, "primaryalias"},
		{"router", OpenRouterParserConfig, "routeralias"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			const chunks = `data: {"choices":[{"delta":{"reasoning_content":"primary","reasoning":"router"}}]}

data: {"choices":[{"delta":{"reasoning_content":"","reasoning":"alias","content":"answer"}}]}

data: [DONE]

`
			var answer, reasoning strings.Builder
			err := HandleStreamingResponse(strings.NewReader(chunks), nil, false, func(text, thought *string) error {
				if text != nil {
					answer.WriteString(*text)
				}
				if thought != nil {
					reasoning.WriteString(*thought)
				}
				return nil
			}, nil, nil, tc.parser)
			if err != nil || reasoning.String() != tc.expected || answer.String() != "answer[DONE]" {
				t.Fatal("reasoning fields duplicated", err, answer.String(), reasoning.String())
			}
		})
	}
}

func TestUnifiedChatRootTerminal(t *testing.T) {
	for _, tt := range []struct {
		name, wire           string
		requireDone, success bool
	}{
		{"standalone", `data: {"finish_reason":"stop","usage":{"total_tokens":7}}`, false, true},
		{"empty choices", `data: {"choices":[],"finish_reason":"stop","usage":{"total_tokens":7}}`, false, true},
		{"root stop then usage", `data: {"finish_reason":"stop"}` + "\n\n" + `data: {"choices":[],"usage":{"total_tokens":7}}`, false, true},
		{"failure", `data: {"finish_reason":"stop","error":{"message":"internal"}}`, false, false},
		{"filter", `data: {"finish_reason":"content_filter"}`, false, false},
		{"truncated", `data: {"choices":[{"delta":{"content":"prefix"}}]}`, false, false},
		{"requires sentinel", `data: {"finish_reason":"stop"}`, true, false},
		{"bad usage", `data: {"finish_reason":"stop","usage":{"total_tokens":-2}}`, false, false},
	} {
		t.Run(tt.name, func(t *testing.T) {
			var done int
			usage := common.ModelUsage{}
			err := HandleStreamingResponse(strings.NewReader(tt.wire+"\n\n"), &APIConfig{Context: t.Context()}, tt.requireDone, func(text, _ *string) error {
				if text != nil && *text == "[DONE]" {
					done++
				}
				return nil
			}, &ChatConfig{collectUsage: true}, &usage, OpenAIParserConfig)
			if tt.success {
				if err != nil || done != 1 || !usage.Reported || usage.TotalTokens != 7 {
					t.Fatal("missing terminal", err, done, usage)
				}
			} else if err == nil || done != 0 || usage.Reported {
				t.Fatal("invalid stream published success", err, done, usage)
			}
		})
	}
}
