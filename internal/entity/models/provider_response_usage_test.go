package models

import (
	"context"
	"errors"
	"fmt"
	"io"
	"multirag/internal/common"
	"net/http"
	"strings"
	"testing"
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
				if p != "jina" && strings.Contains(raw, "prompt_tokens") {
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
	for _, p := range []string{"gitee", "jiekouai", "openrouter", "hunyuan"} {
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
