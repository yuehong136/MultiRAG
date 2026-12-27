package models

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/cloudwego/eino/schema"
)

func cohereBoundConfig() *ChatConfig {
	return &ChatConfig{Tools: []map[string]any{{"type": "function", "function": map[string]any{"name": "search", "parameters": map[string]any{"type": "object"}}}}}
}

func TestCohereNativeToolCallsAndHistory(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprint(stream), func(t *testing.T) {
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body struct {
					Messages []Message
					Tools    []map[string]any
					Stream   bool
					Choice   string `json:"tool_choice"`
				}
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil || len(body.Tools) != 1 || r.URL.Path != "/v2/chat" || r.Header.Get("Authorization") != "Bearer fixture" {
					t.Error("bad Cohere binding", err)
					w.WriteHeader(400)
					return
				}
				if len(body.Messages) == 3 {
					if body.Choice != "" || body.Messages[1].ToolCalls[0]["id"] != "lookup" || body.Messages[2].ToolCallID != "lookup" || body.Messages[2].Content != "sunny" {
						t.Error("Cohere lost tool history")
					}
					fmt.Fprint(w, `{"message":{"content":[{"type":"text","text":"final"}]},"finish_reason":"COMPLETE"}`)
					return
				}
				if body.Choice != "REQUIRED" || body.Stream != stream {
					t.Error("Cohere missing native choice")
				}
				if !stream {
					fmt.Fprint(w, `{"message":{"content":[],"tool_calls":[{"id":"lookup","type":"function","function":{"name":"search","arguments":"{\"q\":\"北京\"}"}}]},"finish_reason":"TOOL_CALLS","usage":{"tokens":{"input_tokens":3,"output_tokens":2}}}`)
					return
				}
				for _, event := range []string{
					`{"type":"message-start"}`,
					`{"type":"tool-plan-delta","delta":{"message":{"tool_plan":"search"}}}`,
					`{"type":"tool-call-start","index":0,"delta":{"message":{"tool_calls":{"id":"lookup","type":"function","function":{"name":"search","arguments":""}}}}}`,
					`{"type":"tool-call-delta","index":0,"delta":{"message":{"tool_calls":{"function":{"arguments":"{\"q\":\"北"}}}}}`,
					`{"type":"tool-call-delta","index":0,"delta":{"message":{"tool_calls":{"function":{"arguments":"京\"}"}}}}}`,
					`{"type":"tool-call-end","index":0}`,
					`{"type":"message-end","delta":{"finish_reason":"TOOL_CALLS","usage":{"tokens":{"input_tokens":3,"output_tokens":2}}}}`,
				} {
					fmt.Fprintln(w, "data:", event)
				}
			}))
			defer server.Close()
			driver := NewCoHereModel(map[string]string{"default": server.URL}, URLSuffix{Chat: "v2/chat"})
			key, name, choice := "fixture", "command-a-03-2025", "required"
			api := &APIConfig{APIKey: &key, ModelInfo: &Model{Tools: &ModelTools{Support: true}}}
			if _, err := NewEinoChatModel(NewChatModel(driver, &name, api), nil).WithTools([]*schema.ToolInfo{{Name: "search"}}); err != nil {
				t.Fatal(err)
			}
			cfg := cohereBoundConfig()
			cfg.ToolChoice = &choice
			msgs := []Message{{Role: "user", Content: "weather"}}
			var calls []map[string]any
			var usage *TokenUsage
			if stream {
				var frames []string
				err := driver.ChatStreamlyWithSender(t.Context(), name, msgs, api, cfg, nil, func(a, r *string) error {
					if a != nil {
						frames = append(frames, *a)
					}
					return nil
				})
				if err != nil || cfg.ToolCallsResult == nil || strings.Join(frames, ",") != "[DONE]" {
					t.Fatalf("stream: %v %v", err, frames)
				}
				calls = *cfg.ToolCallsResult
				usage = cfg.UsageResult
			} else {
				response, err := driver.ChatWithMessages(t.Context(), name, msgs, api, cfg, nil)
				if err != nil {
					t.Fatal(err)
				}
				calls = response.ToolCalls
				usage = response.Usage
			}
			parsed, err := toolCallsFromInternal(calls)
			if err != nil || len(parsed) != 1 || parsed[0].ID != "lookup" || parsed[0].Function.Arguments != `{"q":"北京"}` || usage == nil || usage.TotalTokens != 5 {
				t.Fatalf("invalid calls=%v usage=%v, %v", parsed, usage, err)
			}
			msgs = append(msgs, Message{Role: "assistant", ToolCalls: calls}, Message{Role: "tool", ToolCallID: "lookup", Content: "sunny"})
			response, err := driver.ChatWithMessages(t.Context(), name, msgs, api, cohereBoundConfig(), nil)
			if err != nil || response.Answer == nil || *response.Answer != "final" {
				t.Fatalf("second turn: %v %v", response, err)
			}
		})
	}
}

func TestCohereRejectsPartialAndUnboundTools(t *testing.T) {
	start := `{"type":"tool-call-start","index":0,"delta":{"message":{"tool_calls":{"id":"one","type":"function","function":{"name":"search","arguments":"{}"}}}}}`
	end := `{"type":"tool-call-end","index":0}`
	done := `{"type":"message-end","delta":{"finish_reason":"TOOL_CALLS"}}`
	for i, events := range [][]string{{start, done}, {start, end}, {end, done}, {start, start, end, done}, {strings.Replace(start, "search", "unknown", 1), end, done}, {strings.Replace(start, "{}", "{", 1), end, done}, {start, end, done}} {
		t.Run(fmt.Sprint(i), func(t *testing.T) {
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				for _, event := range events {
					fmt.Fprintln(w, "data:", event)
				}
			}))
			defer server.Close()
			d := NewCoHereModel(map[string]string{"default": server.URL}, URLSuffix{Chat: "v2/chat"})
			key := "fixture"
			cfg := cohereBoundConfig()
			err := d.ChatStreamlyWithSender(t.Context(), "command", []Message{{Role: "user", Content: "weather"}}, &APIConfig{APIKey: &key}, cfg, nil, func(a, r *string) error { return io.ErrClosedPipe })
			if err == nil || cfg.ToolCallsResult != nil || cfg.UsageResult != nil || errors.Is(err, io.ErrClosedPipe) != (i == 6) {
				t.Fatal("tool error or sender cancellation published a result", err)
			}
		})
	}
}

func TestCohereMessageEndUsage(t *testing.T) {
	for _, tc := range []struct {
		bounds string
		want   int
		valid  bool
	}{
		{`"response":{"usage":{"tokens":{"input_tokens":4,"output_tokens":2}}},"usage":{"tokens":{"input_tokens":999}}`, 6, true},
		{`"delta":{"finish_reason":"COMPLETE","usage":{"tokens":{"input_tokens":4,"output_tokens":2}}}`, 6, true},
		{`"usage":{"tokens":{"input_tokens":4,"output_tokens":2}}`, 6, true},
		{`"usage":{"tokens":{"input_tokens":-1}}`, 0, false},
		{`"usage":{"tokens":{"input_tokens":"bad"}}`, 0, false},
		{`"usage":{}`, 0, true},
	} {
		s := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			fmt.Fprintln(w, `data: {"type":"content-delta","delta":{"message":{"content":{"text":"hello"}}}}`)
			fmt.Fprintln(w, `data: {"type":"message-end",`+tc.bounds+"}")
		}))
		d := usageDriver(t, "cohere", s.URL)
		cfg := &ChatConfig{collectUsage: true}
		err := d.ChatStreamlyWithSender(t.Context(), "command", []Message{{Role: "user", Content: "test"}}, &APIConfig{APIKey: stringPtr("fixture")}, cfg, nil, func(_, _ *string) error { return nil })
		s.Close()
		if (err == nil) != tc.valid || ((cfg.UsageResult != nil) != (tc.want > 0)) || cfg.UsageResult != nil && cfg.UsageResult.TotalTokens != tc.want {
			t.Errorf("event %s: %v, %#v", tc.bounds, err, cfg.UsageResult)
		}
	}
}
