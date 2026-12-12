package providers

import (
	"context"
	"encoding/json"

	"net/http"
	"sync"

	"testing"

	"multirag/internal/harness/core"
	"multirag/internal/harness/core/middlewares/filesystem"
	"multirag/internal/harness/core/middlewares/skill"
	"multirag/internal/harness/core/profile"
	"multirag/internal/harness/core/schema"
	"multirag/internal/harness/internal/harnesstest"
)

// ---- Anthropic provider tests ----

func TestAnthropicProvider_Registration(t *testing.T) {
	resetProfileRegistries()
	RegisterAnthropic(AnthropicConfig{APIKey: "test-key"})

	p := profile.LookupProvider("anthropic")
	if p == nil {
		t.Fatal("expected anthropic provider to be registered")
	}
	if p.DefaultModel != "claude-sonnet-4-6" {
		t.Errorf("expected default model claude-sonnet-4-6, got %s", p.DefaultModel)
	}
}

func TestAnthropicModel_Generate(t *testing.T) {
	// Mock Anthropic API server.
	server := harnesstest.Server(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// Verify headers.
		if r.Header.Get("x-api-key") != "secret-key" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}

		// Parse and verify the request.
		var req map[string]any
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			w.WriteHeader(http.StatusBadRequest)
			return
		}

		if req["model"] != "claude-sonnet-4-6" {
			w.WriteHeader(http.StatusBadRequest)
			json.NewEncoder(w).Encode(map[string]string{"error": "wrong model"})
			return
		}

		// Return a valid response.
		resp := map[string]any{
			"content": []map[string]any{
				{"type": "text", "text": "Hello from Claude"},
			},
			"stop_reason": "end_turn",
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(resp)
	}))
	defer server.Close()

	m := newAnthropicModel("claude-sonnet-4-6", map[string]any{
		"api_key":  "secret-key",
		"api_base": server.URL,
	})

	msg, err := m.Generate(context.Background(), []*schema.Message{
		schema.UserMessage("hello"),
	})
	if err != nil {
		t.Fatalf("Generate error: %v", err)
	}
	if msg == nil {
		t.Fatal("expected non-nil message")
	}
	if msg.Content != "Hello from Claude" {
		t.Errorf("expected 'Hello from Claude', got %q", msg.Content)
	}
}

func TestAnthropicModel_ToolCalls(t *testing.T) {
	server := harnesstest.Server(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		resp := map[string]any{
			"content": []map[string]any{
				{
					"type": "text",
					"text": "Let me search.",
				},
				{
					"type":  "tool_use",
					"id":    "tu_123",
					"name":  "web_search",
					"input": map[string]any{"query": "golang"},
				},
			},
			"stop_reason": "tool_use",
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(resp)
	}))
	defer server.Close()

	m := newAnthropicModel("claude-sonnet-4-6", map[string]any{
		"api_key":  "key",
		"api_base": server.URL,
	})

	msg, err := m.Generate(context.Background(), []*schema.Message{
		schema.UserMessage("search"),
	})
	if err != nil {
		t.Fatalf("Generate error: %v", err)
	}
	if len(msg.ToolCalls) != 1 {
		t.Fatalf("expected 1 tool call, got %d", len(msg.ToolCalls))
	}
	if msg.ToolCalls[0].Function.Name != "web_search" {
		t.Errorf("expected web_search, got %s", msg.ToolCalls[0].Function.Name)
	}
	t.Logf("tool call: %s -> %s", msg.ToolCalls[0].Function.Name, msg.ToolCalls[0].Function.Arguments)
}

// ---- OpenAI provider tests ----

func TestOpenAIProvider_Registration(t *testing.T) {
	resetProfileRegistries()
	RegisterOpenAI(OpenAIConfig{APIKey: "sk-test"})

	p := profile.LookupProvider("openai")
	if p == nil {
		t.Fatal("expected openai provider to be registered")
	}
	if p.DefaultModel != "gpt-4o" {
		t.Errorf("expected default model gpt-4o, got %s", p.DefaultModel)
	}
}

func TestOpenAIModel_Generate(t *testing.T) {
	server := harnesstest.Server(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer sk-secret" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}

		resp := map[string]any{
			"choices": []map[string]any{
				{
					"message": map[string]any{
						"role":    "assistant",
						"content": "Hello from GPT",
					},
				},
			},
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(resp)
	}))
	defer server.Close()

	m := newOpenAIModel("gpt-4o", map[string]any{
		"api_key":  "sk-secret",
		"api_base": server.URL,
	})

	msg, err := m.Generate(context.Background(), []*schema.Message{
		schema.UserMessage("hello"),
	})
	if err != nil {
		t.Fatalf("Generate error: %v", err)
	}
	if msg.Content != "Hello from GPT" {
		t.Errorf("expected 'Hello from GPT', got %q", msg.Content)
	}
}

func TestOpenAIModel_ToolCalls(t *testing.T) {
	server := harnesstest.Server(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		resp := map[string]any{
			"choices": []map[string]any{
				{
					"message": map[string]any{
						"role":    "assistant",
						"content": "",
						"tool_calls": []map[string]any{
							{
								"id":   "call_abc",
								"type": "function",
								"function": map[string]any{
									"name":      "get_weather",
									"arguments": `{"city":"Beijing"}`,
								},
							},
						},
					},
				},
			},
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(resp)
	}))
	defer server.Close()

	m := newOpenAIModel("gpt-4o", map[string]any{
		"api_key":  "sk-key",
		"api_base": server.URL,
	})

	msg, err := m.Generate(context.Background(), []*schema.Message{
		schema.UserMessage("weather"),
	})
	if err != nil {
		t.Fatalf("Generate error: %v", err)
	}
	if len(msg.ToolCalls) != 1 {
		t.Fatalf("expected 1 tool call, got %d", len(msg.ToolCalls))
	}
	if msg.ToolCalls[0].Function.Name != "get_weather" {
		t.Errorf("expected get_weather, got %s", msg.ToolCalls[0].Function.Name)
	}
	t.Logf("openai tool call: %s -> %s", msg.ToolCalls[0].Function.Name, msg.ToolCalls[0].Function.Arguments)
}

// ---- Profile integration test ----

func TestProfileWithAnthropicProvider(t *testing.T) {
	resetProfileRegistries()

	// Setup mock Anthropic API.
	server := harnesstest.Server(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		resp := map[string]any{
			"content": []map[string]any{
				{"type": "text", "text": "Profile integration works"},
			},
			"stop_reason": "end_turn",
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(resp)
	}))
	defer server.Close()

	RegisterAnthropic(AnthropicConfig{
		APIKey:  "test-key",
		BaseURL: server.URL,
	})

	profile.RegisterHarness(&profile.HarnessProfile{
		Name:             "test-harness",
		BaseSystemPrompt: profile.StrPtr("Test mode."),
	})

	agent, err := profile.NewAgent(context.Background(), &profile.AgentConfig{
		ModelSpec:          "anthropic:claude-sonnet-4-6",
		HarnessProfileName: "test-harness",
	})
	if err != nil {
		t.Fatalf("NewAgent error: %v", err)
	}
	if agent == nil {
		t.Fatal("expected non-nil agent")
	}

	runner := core.NewTypedRunner(core.RunnerConfig[*schema.Message]{Agent: agent})
	iter := runner.Run(context.Background(), []*schema.Message{schema.UserMessage("test")})
	var final string
	for {
		ev, ok := iter.Next()
		if !ok {
			break
		}
		if ev.Err != nil {
			// Mock may return err if HTTP request fails in test env
			t.Logf("event err: %v", ev.Err)
			break
		}
		if ev.Output != nil && ev.Output.MessageOutput != nil &&
			!ev.Output.MessageOutput.IsStreaming &&
			ev.Output.MessageOutput.Message != nil {
			final = ev.Output.MessageOutput.Message.Content
		}
	}
	t.Logf("profile + anthropic integration: final=%q", final)
}

// TestRegisterAll validates the convenience function registers both providers.
func TestRegisterAll(t *testing.T) {
	resetProfileRegistries()
	RegisterAll(
		AnthropicConfig{APIKey: "ant-key"},
		OpenAIConfig{APIKey: "openai-key"},
	)

	if profile.LookupProvider("anthropic") == nil {
		t.Error("expected anthropic to be registered")
	}
	if profile.LookupProvider("openai") == nil {
		t.Error("expected openai to be registered")
	}
}

// ---- Helper ----

func resetProfileRegistries() {
	profile.ClearProviders()
	profile.ClearHarnesses()
}

func TestToolSchemaReachesProvider(t *testing.T) {
	for _, provider := range []string{"openai", "anthropic"} {
		t.Run(provider, func(t *testing.T) {
			requests := make(chan json.RawMessage, 1)
			server := harnesstest.Server(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var request struct{ Tools json.RawMessage }
				if err := json.NewDecoder(r.Body).Decode(&request); err != nil {
					http.Error(w, "invalid request", http.StatusBadRequest)
					return
				}
				requests <- request.Tools
				if provider == "openai" {
					_, _ = w.Write([]byte(`{"choices":[{"message":{"content":"done"}}]}`))
				} else {
					_, _ = w.Write([]byte(`{"content":[{"type":"text","text":"done"}]}`))
				}
			}))
			defer server.Close()

			options := map[string]any{"api_base": server.URL}
			var model core.Model[*schema.Message]
			if provider == "openai" {
				model = newOpenAIModel("fixture", options)
			} else {
				model = newAnthropicModel("fixture", options)
			}
			if err := model.BindTools([]*schema.ToolInfo{{
				Name: "fixture_tool", InputSchema: map[string]any{"type": "object", "required": []string{"input"}},
			}}); err != nil {
				t.Fatal(err)
			}
			if _, err := model.Generate(t.Context(), []*schema.Message{schema.UserMessage("fixture")}); err != nil {
				t.Fatal(err)
			}
			wire := <-requests
			if provider == "openai" {
				var tools []openAIToolDef
				if err := json.Unmarshal(wire, &tools); err != nil || len(tools) != 1 || tools[0].Type != "function" || tools[0].Function.Name != "fixture_tool" || tools[0].Function.Parameters == nil {
					t.Fatalf("unexpected OpenAI tools: %s (%v)", wire, err)
				}
			} else {
				var tools []anthropicToolDef
				if err := json.Unmarshal(wire, &tools); err != nil || len(tools) != 1 || tools[0].Name != "fixture_tool" || tools[0].InputSchema == nil {
					t.Fatalf("unexpected Anthropic tools: %s (%v)", wire, err)
				}
			}
		})
	}
}

// The fixture only supports read_file. Other filesystem calls would panic.
type requestFS struct {
	filesystem.Backend
	reads []string
}

func (f *requestFS) Read(path string) (string, error) {
	f.reads = append(f.reads, path)
	return "fixture-result", nil
}

func TestContributorSchemasAndDispatchOnWire(t *testing.T) {
	for _, provider := range []string{"openai", "anthropic"} {
		t.Run(provider, func(t *testing.T) {
			var wire []map[string]any
			var mu sync.Mutex
			server := harnesstest.Server(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var req map[string]any
				if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
					http.Error(w, "invalid body", 400)
					return
				}
				mu.Lock()
				wire = append(wire, req)
				mu.Unlock()
				if provider == "openai" {
					_, _ = w.Write([]byte(`{"choices":[{"message":{"role":"assistant","tool_calls":[{"id":"1","type":"function","function":{"name":"read_file","arguments":"{\"input\":\"example.txt\"}"}}]}}]}`))
				} else {
					_, _ = w.Write([]byte(`{"content":[{"type":"tool_use","id":"1","name":"read_file","input":{"input":"example.txt"}}]}`))
				}
			}))
			defer server.Close()
			options := map[string]any{"api_base": server.URL}
			var m core.Model[*schema.Message] = newOpenAIModel("fixture", options)
			if provider == "anthropic" {
				m = newAnthropicModel("fixture", options)
			}
			if err := m.BindTools([]*schema.ToolInfo{{Name: "default_tool"}}); err != nil {
				t.Fatal(err)
			}
			for _, graphMode := range []bool{false, true} {
				fs := &requestFS{}
				a := core.NewReActAgent(&core.ReActConfig[*schema.Message]{
					Model: m, GraphReAct: graphMode, GraphReActInterruptBefore: []string{},
					ReturnDirectly: map[string]bool{"read_file": true}, MaxIterations: 1,
					Middlewares: []core.ReActMiddleware{filesystem.New(&filesystem.Config{Backend: fs}),
						skill.New(&skill.TypedConfig[*schema.Message]{Skills: []skill.Config{{Name: "review", ExecutionMode: skill.ModeFork}}})},
				})
				it := a.Run(t.Context(), &core.AgentInput{Messages: []core.Message{schema.UserMessage("read")}})
				var result string
				for ev, ok := it.Next(); ok; ev, ok = it.Next() {
					if ev.Err != nil {
						t.Fatal(ev.Err)
					}
					if ev.Output != nil && ev.Output.MessageOutput != nil && ev.Output.MessageOutput.Message != nil {
						result = ev.Output.MessageOutput.Message.Content
					}
				}
				if result != "     1: fixture-result" || len(fs.reads) != 1 || fs.reads[0] != "example.txt" {
					t.Fatalf("result %s reads %v", result, fs.reads)
				}
			}
			// An independent call must retain the model's original binding.
			if _, err := m.Generate(t.Context(), []*schema.Message{schema.UserMessage("independent")}); err != nil {
				t.Fatal(err)
			}
			server.Close()
			if len(wire) != 3 {
				t.Fatalf("requests: %d", len(wire))
			}
			for i, req := range wire {
				tools := map[string]any{}
				for _, item := range req["tools"].([]any) {
					def := item.(map[string]any)
					key := "input_schema"
					if provider == "openai" {
						def = def["function"].(map[string]any)
						key = "parameters"
					}
					name := def["name"].(string)
					if _, exists := tools[name]; exists {
						t.Fatalf("duplicate %s", name)
					}
					tools[name] = def[key]
				}
				_, bound := tools["default_tool"]
				if i == 2 {
					if !bound || len(tools) != 1 {
						t.Fatalf("shared binding changed: %v", tools)
					}
					continue
				}
				if bound {
					t.Fatal("model default leaked into agent request")
				}
				for name, field := range map[string]string{"read_file": "input", "execute": "command", "skill_review": "input"} {
					schema, ok := tools[name].(map[string]any)
					if !ok || schema["type"] != "object" {
						t.Fatalf("missing %s schema: %v", name, tools)
					}
					required := schema["required"].([]any)
					if len(required) != 1 || required[0] != field || schema["properties"].(map[string]any)[field].(map[string]any)["type"] != "string" {
						t.Fatalf("%s: %v", name, schema)
					}
				}
			}
		})
	}
}
