package models

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"

	"multirag/internal/common"
	"multirag/internal/tokenizer"
)

func TestProviderLocalChatResponsesExposeUsage(t *testing.T) {
	for _, p := range []string{"gitee", "jiekouai", "openrouter", "hunyuan", "jina"} {
		t.Run(p, func(t *testing.T) {
			replies := make(chan string, 1)
			srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/chat/completions" {
					t.Error("endpoint", r.URL.Path)
				}
				fmt.Fprint(w, <-replies)
			}))
			defer srv.Close()
			d := usageDriver(t, p, srv.URL)
			api := &APIConfig{APIKey: stringPtr("sample-credential")}
			messages := []Message{{Role: "user", Content: "message"}}
			query := func(raw string, dst *common.ModelUsage) (*ChatResponse, error) {
				replies <- raw
				return d.ChatWithMessages(t.Context(), "model", messages, api, nil, dst)
			}
			good := `{"id":"chat-request","choices":[{"message":{"content":"answer"}}],"usage":{"prompt_tokens":3,"completion_tokens":5,"total_tokens":8}}`
			reply, err := query(good, nil)
			if err != nil || reply == nil || reply.Usage == nil || *reply.Usage != (TokenUsage{PromptTokens: 3, CompletionTokens: 5, TotalTokens: 8}) {
				t.Fatalf("nil receiver lost response %v %v", reply, err)
			}
			var u common.ModelUsage
			for _, raw := range []string{`{"total_tokens":0}`, `null`, `{}`, `{"prompt_tokens":-1}`, `{"prompt_tokens":999999999999999999999}`} {
				u.RequestID = "stale"
				u.TotalTokens = 1
				u.Reported = true
				response, err := query(`{"id":"sample-credential","choices":[{"message":{"content":"answer"}}],"usage":`+raw+"}", &u)
				if strings.Contains(raw, "prompt_tokens") {
					if err == nil || response != nil || u.Reported || u.RequestID != "" || u.TotalTokens != 0 {
						t.Fatalf("malformed usage accepted: %s %v %+v", raw, err, u)
					}
					continue
				}
				real := raw == `{"total_tokens":0}`
				if err != nil || response == nil || response.Usage != nil != real || u.Reported != real || u.RequestID != "" || u.TotalTokens != 0 {
					t.Fatalf("%s %v %+v", raw, err, u)
				}
			}
			if _, err := query(good, &u); err != nil || !u.Reported || u.RequestID != "chat-request" {
				t.Fatal(err, u)
			}
			_, err = query(`{"id":"error","choices":[],"usage":{"total_tokens":8}}`, &u)
			if err == nil || u.RequestID != "" || u.Reported || u.TotalTokens != 0 {
				t.Fatal("charged a failed request", err, u)
			}
		})
	}
}

func TestProviderStreamTerminalUsage(t *testing.T) {
	for _, p := range []string{"gitee", "jiekouai", "openrouter", "hunyuan", "jina"} {
		t.Run(p, func(t *testing.T) {
			srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				io.WriteString(w, "data: "+`{"id":"s1","choices":[{"delta":{"content":"first"}}]}`+"\n\ndata: "+`{"choices":[{"finish_reason":"stop"}]}`+"\n\ndata: "+`{"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":5,"total_tokens":8}}`+"\n\n")
			}))
			defer srv.Close()
			d := usageDriver(t, p, srv.URL)
			u := common.ModelUsage{RequestID: "old", Reported: true}
			conf := &ChatConfig{collectUsage: true}
			for _, abandon := range []bool{false, true} {
				ctx, cancel := context.WithCancel(t.Context())
				var text string
				err := d.ChatStreamlyWithSender(ctx, "model", []Message{{Role: "user", Content: "hello"}}, &APIConfig{APIKey: stringPtr("local-key")}, conf, &u, func(x, _ *string) error {
					if x != nil {
						text += *x
						if abandon && *x == "first" {
							cancel()
						}
					}
					return nil
				})
				cancel()
				if abandon {
					if !errors.Is(err, context.Canceled) || u.RequestID != "" || u.Reported || conf.UsageResult != nil || strings.Contains(text, "[DONE]") {
						t.Fatal(text, err, u)
					}
				} else if err != nil || u.RequestID != "s1" || !u.Reported || u.TotalTokens != 8 || text != "first[DONE]" {
					t.Fatal(text, err, u)
				}
			}
		})
	}
}

func TestNativeProviderUsageAtBoundAndDriverLayers(t *testing.T) {
	for _, provider := range []string{"Anthropic", "Bedrock", "Gemini", "NovitaAI"} {
		t.Run(provider, func(t *testing.T) {
			native := `{"responseId":"turn","candidates":[{"finishReason":"STOP","content":{"parts":[{"text":"answer"}]}}],"usageMetadata":{"promptTokenCount":2,"toolUsePromptTokenCount":1,"candidatesTokenCount":4,"thoughtsTokenCount":1,"totalTokenCount":8}}`
			events := append(bedrockValidEvents(), bedrockTestEvent{event: "metadata", payload: `{"usage":{"inputTokens":3,"outputTokens":5,"totalTokens":8}}`}, bedrockTestEvent{event: "metadata", payload: `{"metrics":{"latencyMs":5}}`})
			frames := bedrockTestFrames(t, events)
			srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				switch provider {
				case "Anthropic":
					if r.URL.Path != "/v1/messages" || r.Header.Get("x-api-key") != "fixture" || r.Header.Get("Authorization") != "" || r.Header.Get("anthropic-version") != anthropicVersion {
						t.Error("Anthropic headers or endpoint")
					}
					fmt.Fprint(w, `{"id":"turn","usage":{"input_tokens":3,"output_tokens":5},"content":[{"type":"thinking","thinking":"note"},{"type":"text","text":"answer"}]}`)
				case "Bedrock":
					w.Header().Set("x-amzn-requestid", "turn")
					if strings.HasSuffix(r.URL.Path, "-stream") {
						w.Header().Set("Content-Type", "application/vnd.amazon.eventstream")
						_, _ = w.Write(frames)
						return
					}
					fmt.Fprint(w, `{"output":{"message":{"role":"assistant","content":[{"text":"answer"}]}},"stopReason":"end_turn","usage":{"inputTokens":3,"outputTokens":5}}`)
				case "Gemini":
					if strings.Contains(r.URL.Path, "streamGenerateContent") {
						w.Header().Set("Content-Type", "text/event-stream")
						fmt.Fprintf(w, "data: %s\n\ndata: {\"usageMetadata\":{}}\n\n", native)
						return
					}
					fmt.Fprint(w, native)
				case "NovitaAI":
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprint(w, `data: {"id":"turn","choices":[{"delta":{"content":"answer"}}]}

data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":5,"total_tokens":8}}

data: {"choices":[{"delta":{},"finish_reason":"stop"}]}

data: [DONE]

`)
				}
			}))
			defer srv.Close()
			urls := map[string]string{"default": srv.URL}
			api := &APIConfig{APIKey: stringPtr("fixture")}
			var driver ModelDriver
			switch provider {
			case "Anthropic":
				driver = NewAnthropicModel(urls, URLSuffix{Chat: "v1/messages"})
			case "Bedrock":
				driver = NewBedrockModel(urls, URLSuffix{})
				api = bedrockTestAPI()
			case "Gemini":
				driver = NewGoogleModel(urls, URLSuffix{})
			case "NovitaAI":
				driver = usageDriver(t, "novita", srv.URL)
			}
			name := "model"
			messages := []Message{{Role: "user", Content: "hello"}}
			model := NewChatModel(driver, &name, api)
			for _, stream := range []bool{false, true} {
				if stream && provider == "Anthropic" || !stream && provider == "NovitaAI" {
					continue
				}
				t.Run(fmt.Sprintf("stream_%t", stream), func(t *testing.T) {
					sink := common.ModelUsage{UserID: "owner", TenantID: "tenant", RequestID: "stale", TotalTokens: 99}
					receive := func(text, reason *string) error { return nil }
					if stream {
						if err := driver.ChatStreamlyWithSender(t.Context(), name, messages, api, nil, &sink, receive); err != nil {
							t.Fatal(err)
						}
					} else {
						reply, err := driver.ChatWithMessages(t.Context(), name, messages, api, nil, &sink)
						if err != nil || reply == nil || reply.Usage == nil || reply.Usage.TotalTokens != 8 || reply.Answer == nil || *reply.Answer != "answer" {
							t.Fatal("reply", reply, err)
						}
					}
					if sink.UserID != "owner" || sink.TenantID != "tenant" || sink.Type != "chat" || sink.RequestID != "turn" || !sink.Reported || sink.InputTokens != 3 || sink.OutputTokens != 5 || sink.TotalTokens != 8 {
						t.Fatal("driver usage", sink)
					}
					run := tokenizer.WithRunUsage(t.Context())
					if stream {
						if err := model.ChatStreamlyWithSender(run, messages, nil, nil, receive); err != nil {
							t.Fatal(err)
						}
						rejected := errors.New("receiver closed")
						results := &ChatConfig{collectUsage: true, UsageResult: &TokenUsage{TotalTokens: 11}}
						err := driver.ChatStreamlyWithSender(t.Context(), name, messages, api, results, &sink, func(content, reason *string) error {
							if content != nil && *content == "[DONE]" {
								return rejected
							}
							return nil
						})
						if !errors.Is(err, rejected) || sink.Reported || sink.RequestID != "" || sink.TotalTokens != 0 || results.UsageResult != nil {
							t.Fatal("committed rejected stream", err, sink, results.UsageResult)
						}
					} else if _, err := model.ChatWithMessages(run, messages, nil, nil); err != nil {
						t.Fatal(err)
					}
					if in, out, total, calls := tokenizer.GetRunUsage(run).Snapshot(); in != 3 || out != 5 || total != 8 || calls != 1 {
						t.Fatal("run usage", in, out, total, calls)
					}
				})
			}
		})
	}
}
