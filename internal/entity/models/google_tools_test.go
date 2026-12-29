package models

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/cloudwego/eino/schema"
	"google.golang.org/genai"
)

func geminiBoundConfig() *ChatConfig {
	return &ChatConfig{Tools: []any{map[string]any{"type": "function", "function": map[string]any{"name": "search", "description": "Search dataset.", "parameters": map[string]any{"type": "object", "properties": map[string]any{"query": map[string]any{"type": "string"}}}}}}}
}

func TestGoogleNativeToolsSDKAndHistory(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprint(stream), func(t *testing.T) {
			srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body struct {
					Contents          []*genai.Content
					SystemInstruction *genai.Content
					ToolConfig        *genai.ToolConfig
					Tools             []*genai.Tool
				}
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body.SystemInstruction == nil || body.SystemInstruction.Parts[0].Text != "system" || len(body.Tools) != 1 || len(body.Tools[0].FunctionDeclarations) != 1 || body.ToolConfig == nil {
					t.Errorf("missing SDK instructions/tools: %v", err)
					w.WriteHeader(400)
					return
				}
				fn := body.Tools[0].FunctionDeclarations[0]
				if fn.Name != "search" || fn.Description != "Search dataset." || fn.ParametersJsonSchema == nil {
					t.Error("schema missing")
				}
				if len(body.Contents[0].Parts) != 2 || body.Contents[0].Parts[1].InlineData == nil {
					t.Error("lost multimodal user input")
				}
				if len(body.Contents) > 1 {
					if body.ToolConfig.FunctionCallingConfig.Mode != "AUTO" || len(body.Contents) != 3 || body.Contents[1].Role != "model" || len(body.Contents[1].Parts) != 2 || body.Contents[2].Role != "user" || len(body.Contents[2].Parts) != 2 {
						t.Errorf("parallel history lost, contents=%d", len(body.Contents))
						w.WriteHeader(400)
						return
					}
					first, second := body.Contents[2].Parts[0].FunctionResponse, body.Contents[2].Parts[1].FunctionResponse
					if first == nil || first.Name != "search" || first.ID != "gemini-call-0" || first.Response["result"] != "one" || second == nil || second.Name != "search" || second.ID != "gemini-call-1" || second.Response["output"] != "two" {
						t.Error("incorrect structured/text function results")
					}
					call := body.Contents[1].Parts[0]
					if call.FunctionCall == nil || call.FunctionCall.Args["query"] != "中文" || string(call.ThoughtSignature) != "abc" {
						t.Error("model tool call or thought signature lost")
					}
					fmt.Fprint(w, `{"candidates":[{"content":{"parts":[{"text":"done"}]},"finishReason":"STOP"}]}`)
					return
				}
				if body.ToolConfig.FunctionCallingConfig.Mode != "ANY" {
					t.Error("missing forced tool choice")
				}
				first := `{"functionCall":{"name":"search","args":{"query":"中文"}},"thoughtSignature":"YWJj"}`
				second := `{"functionCall":{"name":"search","args":{"query":"two"}}}`
				usage := `"usageMetadata":{"promptTokenCount":4,"candidatesTokenCount":3,"totalTokenCount":7}`
				if stream {
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprintf(w, "data: {\"candidates\":[{\"content\":{\"parts\":[%s]}}]}\n\ndata: {\"candidates\":[{\"content\":{\"parts\":[%s]},\"finishReason\":\"STOP\"}],%s}\n\n", first, second, usage)
				} else {
					fmt.Fprintf(w, `{"candidates":[{"content":{"parts":[%s,%s]},"finishReason":"STOP"}],%s}`, first, second, usage)
				}
			}))
			defer srv.Close()
			d := NewGoogleModel(map[string]string{"default": srv.URL}, URLSuffix{})
			name, _, api := googleTestConfig()
			api.ModelInfo = &Model{Tools: &ModelTools{Support: true}}
			if _, err := NewEinoChatModel(NewChatModel(d, &name, api), nil).WithTools([]*schema.ToolInfo{{Name: "search"}}); err != nil {
				t.Fatal(err)
			}
			cfg := geminiBoundConfig()
			choice := "required"
			cfg.ToolChoice = &choice
			msgs := []Message{{Role: "system", Content: "system"}, {Role: "user", Content: []any{map[string]any{"type": "text", "text": "hello"}, map[string]any{"type": "image_url", "image_url": map[string]any{"url": "data:image/png;base64,iVBORw0KGgo="}}}}}
			var calls []map[string]any
			var usage *TokenUsage
			if stream {
				var text strings.Builder
				err := d.ChatStreamlyWithSender(t.Context(), name, msgs, api, cfg, nil, func(a, r *string) error {
					if a != nil {
						text.WriteString(*a)
					}
					return nil
				})
				if err != nil || cfg.ToolCallsResult == nil || text.String() != "[DONE]" {
					t.Fatalf("stream: %v %s", err, text.String())
				}
				calls = *cfg.ToolCallsResult
				usage = cfg.UsageResult
			} else {
				res, err := d.ChatWithMessages(t.Context(), name, msgs, api, cfg, nil)
				if err != nil {
					t.Fatal(err)
				}
				calls = res.ToolCalls
				usage = res.Usage
			}
			parsed, err := toolCallsFromInternal(calls)
			if err != nil || len(parsed) != 2 || parsed[0].ID != "gemini-call-0" || parsed[1].ID != "gemini-call-1" || usage == nil || usage.TotalTokens != 7 {
				t.Fatal("lost parallel calls or usage", err, usage)
			}
			msgs = append(msgs, Message{Role: "assistant", ToolCalls: toolCallsToInternal(parsed)}, Message{Role: "tool", ToolCallID: parsed[0].ID, Content: `{"result":"one"}`}, Message{Role: "tool", ToolCallID: parsed[1].ID, Content: "two"})
			res, err := d.ChatWithMessages(t.Context(), name, msgs, api, geminiBoundConfig(), nil)
			if err != nil || res.Answer == nil || *res.Answer != "done" {
				t.Fatal("failed continuation", err)
			}
		})
	}
}

func TestGoogleRejectsUnmatchedCallsAndIncompleteTools(t *testing.T) {
	name, _, api := googleTestConfig()
	if _, _, err := googleHistory([]Message{{Role: "tool", ToolCallID: "missing", Content: "result"}}, geminiBoundConfig()); err == nil {
		t.Fatal("unmatched result became a user prompt")
	}
	for _, reason := range []string{"", "SAFETY", "STOP"} {
		t.Run(reason, func(t *testing.T) {
			srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				fmt.Fprintf(w, "data: {\"candidates\":[{\"content\":{\"parts\":[{\"functionCall\":{\"id\":\"matched\",\"name\":\"search\"}}]},\"finishReason\":%q}]}\n\n", reason)
			}))
			defer srv.Close()
			d := NewGoogleModel(map[string]string{"default": srv.URL}, URLSuffix{})
			cfg := geminiBoundConfig()
			var wrote bool
			err := d.ChatStreamlyWithSender(t.Context(), name, []Message{{Role: "user", Content: "go"}}, api, cfg, nil, func(a, r *string) error { wrote = true; return io.ErrClosedPipe })
			if err == nil || wrote != (reason == "STOP") || cfg.ToolCallsResult != nil || cfg.UsageResult != nil {
				t.Fatalf("invalid stream state: %v, %v", err, wrote)
			}
		})
	}
}

func TestGoogleBoundToolModesAndIDs(t *testing.T) {
	cfg := geminiBoundConfig()
	for choice, mode := range map[string]genai.FunctionCallingConfigMode{"auto": "AUTO", "required": "ANY", "any": "ANY", "none": "NONE"} {
		cfg.ToolChoice = &choice
		config, err := googleGenerationConfig(cfg)
		if err != nil {
			t.Fatal(err)
		}
		if err := googleTools(cfg, config); err != nil || config.ToolConfig.FunctionCallingConfig.Mode != mode {
			t.Fatal("mode", choice, err)
		}
		fn := &genai.FunctionCall{ID: "original", Name: "search"}
		response := &genai.GenerateContentResponse{Candidates: []*genai.Candidate{{Content: &genai.Content{Parts: []*genai.Part{{FunctionCall: fn}}}}}}
		calls, err := googleCalls(response, config, nil)
		if mode == "NONE" {
			if err == nil {
				t.Fatal("function accepted for disabled tool choice")
			}
			continue
		}
		if err != nil || len(calls) != 1 || calls[0]["id"] != "original" {
			t.Fatal("ID lost", err)
		}
		fn.Name = "unknown"
		if _, err := googleCalls(response, config, nil); err == nil {
			t.Fatal("unknown function accepted")
		}
	}
}
