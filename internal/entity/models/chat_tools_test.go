package models

import (
	"context"
	"encoding/json"
	"fmt"
	"github.com/cloudwego/eino/schema"
	"multirag/internal/common"
	"multirag/internal/tokenizer"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
)

type countedTool struct{ calls atomic.Int32 }

func (s *countedTool) ToolCall(name string, args map[string]interface{}) (string, error) {
	if name != "lookup" || args["key"] != "book" {
		return "", fmt.Errorf("invalid lookup")
	}
	s.calls.Add(1)
	return "found", nil
}

func TestBoundOpenAIToolRounds(t *testing.T) {
	const schema = `[{"type":"function","function":{"name":"lookup","parameters":{"type":"object"}}}]`
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream_%t", stream), func(t *testing.T) {
			var rounds atomic.Int32
			peer := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body struct {
					Messages      []Message
					Tools         []any
					StreamOptions map[string]bool `json:"stream_options"`
				}
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Error(err)
					return
				}
				if body.StreamOptions["include_usage"] != stream {
					t.Error("usage request flag")
				}
				if len(body.Tools) != 1 {
					t.Error("missing tool schema")
				}
				round := rounds.Add(1)
				if round == 2 {
					http.Error(w, "temporary", 503)
					return
				}
				if round > 1 {
					if len(body.Messages) != 3 || body.Messages[1].Role != "assistant" || body.Messages[2].ToolCallID != "call" || body.Messages[2].Content != "found" {
						t.Errorf("tool result history: %#v", body.Messages)
					}
					if stream {
						fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"content\":\"done\"}}]}\n\ndata: {\"choices\":[],\"usage\":{\"input_tokens\":5,\"output_tokens\":7}}\n\ndata: [DONE]\n\n")
					} else {
						fmt.Fprint(w, `{"choices":[{"message":{"content":"done"}}],"usage":{"input_tokens":5,"output_tokens":7}}`)
					}
					return
				}
				f := map[string]any{"name": "lookup", "arguments": `{"key":"book"}`}
				call := map[string]any{"id": "call", "type": "function", "function": f}
				if stream {
					call["index"] = 0
					data, _ := json.Marshal(map[string]any{"choices": []any{map[string]any{"delta": map[string]any{"tool_calls": []any{call}}}}})
					fmt.Fprintf(w, "data: %s\n\ndata: {\"choices\":[],\"usage\":{\"prompt_tokens\":2,\"completion_tokens\":3,\"total_tokens\":5}}\n\ndata: [DONE]\n\n", data)
				} else {
					json.NewEncoder(w).Encode(map[string]any{"usage": map[string]any{"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}, "choices": []any{map[string]any{"message": map[string]any{"tool_calls": []any{call}}}}})
				}
			}))
			defer peer.Close()
			key, name := "test", "local"
			driver := NewOpenAIModel(map[string]string{"default": peer.URL}, URLSuffix{Chat: "chat/completions"})
			session := new(countedTool)
			ctx := tokenizer.WithRunUsage(t.Context())
			model := NewChatModel(driver, &name, &APIConfig{APIKey: &key, Context: ctx})
			model.BindTools(session, schema)
			msgs := []Message{{Role: "user", Content: "search"}}
			var answer string
			var usage common.ModelUsage
			if stream {
				err := model.ChatStreamlyWithSender(msgs, nil, &usage, func(delta, _ *string) error {
					if delta != nil && *delta != "[DONE]" {
						answer += *delta
					}
					return nil
				})
				if err != nil {
					t.Fatal(err)
				}
			} else {
				response, err := model.ChatWithMessages(msgs, nil, &usage)
				if err != nil {
					t.Fatal(err)
				}
				answer = *response.Answer
			}
			if p, c, n, calls := tokenizer.GetRunUsage(ctx).Snapshot(); p != 7 || c != 10 || n != 17 || calls != 2 {
				t.Fatal(p, c, n, calls)
			}
			if !usage.Reported || usage.InputTokens != 7 || usage.OutputTokens != 10 || usage.TotalTokens != 17 {
				t.Fatalf("usage duplicated or lost across tool retry: %+v", usage)
			}
			if answer != "done" || rounds.Load() != 3 || session.calls.Load() != 1 {
				t.Fatal(answer, rounds.Load(), session.calls.Load())
			}
		})
	}
	var def any
	json.Unmarshal([]byte(schema), &def)
	session := new(countedTool)
	for _, input := range []string{`{"id":"x","function":{"name":"lookup","arguments":"bad"}}`, `{"id":"x","function":{"name":"unbound","arguments":"{}"}}`} {
		var call map[string]any
		json.Unmarshal([]byte(input), &call)
		if _, err := invokeTools(context.Background(), nil, []map[string]any{call}, def, session); err == nil || !strings.Contains(err.Error(), "invalid") || session.calls.Load() != 0 {
			t.Fatal("invalid invocation reached a tool")
		}
	}
}

func TestEinoUsageIsRequestLocal(t *testing.T) {
	var requests atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		if requests.Add(1) == 1 {
			fmt.Fprint(w, `{"choices":[{"message":{"content":"ok"}}],"usage":{"prompt_tokens":2,"completion_tokens":3}}`)
		} else {
			fmt.Fprint(w, `{"choices":[{"message":{"content":"ok"}}]}`)
		}
	}))
	defer srv.Close()
	key, name := "test", "fixture"
	m := NewEinoChatModel(NewChatModel(NewOpenAIModel(map[string]string{"default": srv.URL}, URLSuffix{Chat: "chat/completions"}), &name, &APIConfig{APIKey: &key}), nil)
	ctx := tokenizer.WithRunUsage(t.Context())
	msgs := []*schema.Message{{Role: schema.User, Content: "question"}}
	out, err := m.Generate(ctx, msgs)
	if err != nil || out.ResponseMeta == nil || out.ResponseMeta.Usage.TotalTokens != 5 {
		t.Fatal(out, err)
	}
	out, err = m.Generate(ctx, msgs)
	if err != nil || out.ResponseMeta != nil {
		t.Fatal(out, err)
	}
	if p, c, n, calls := tokenizer.GetRunUsage(ctx).Snapshot(); p != 2 || c != 3 || n != 5 || calls != 1 {
		t.Fatal(p, c, n, calls)
	}
}
