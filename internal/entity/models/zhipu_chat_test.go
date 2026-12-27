package models

import (
	"errors"
	"fmt"
	"io"
	"net/http"
	"reflect"
	"testing"

	"github.com/cloudwego/eino/schema"
	"multirag/internal/tokenizer"
)

func TestZhipuUsageAndThinkingAreRequestScoped(t *testing.T) {
	for _, tc := range []struct {
		name, raw string
		want      *TokenUsage
		thinking  bool
		fail      bool
	}{
		{"with counts", `{"choices":[{"message":{"content":"answer","reasoning_content":"\nreason"}}],"usage":{"prompt_tokens":7,"completion_tokens":3,"total_tokens":10}}`, &TokenUsage{PromptTokens: 7, CompletionTokens: 3, TotalTokens: 10}, true, false},
		{"no counts", `{"choices":[{"message":{"content":"answer","reasoning_content":"private"}}]}`, nil, false, false},
		{"explicit zeros", `{"choices":[{"message":{"content":"answer"}}],"usage":{"prompt_tokens":0,"completion_tokens":0,"total_tokens":0}}`, &TokenUsage{}, false, false},
		{"sum counts", `{"choices":[{"message":{"content":"answer"}}],"usage":{"prompt_tokens":4,"completion_tokens":1}}`, &TokenUsage{PromptTokens: 4, CompletionTokens: 1, TotalTokens: 5}, false, false},
		{"no choices", `{"choices":[]}`, nil, false, true},
		{"negative", `{"choices":[{"message":{"content":"answer"}}],"usage":{"prompt_tokens":-1}}`, nil, false, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/chat/completions" {
					t.Errorf("unexpected endpoint: %s", r.URL.Path)
				}
				fmt.Fprint(w, tc.raw)
			}))
			defer server.Close()
			vllm := NewVLLMModel(map[string]string{"default": server.URL}, URLSuffix{Chat: "chat/completions"})
			vReply, vErr := vllm.ChatWithMessages(t.Context(), "vllm-test", []Message{{Role: "user", Content: "hello"}}, &APIConfig{}, &ChatConfig{Thinking: &tc.thinking}, nil)
			if tc.fail && (vErr == nil || vReply != nil) || !tc.fail && (vErr != nil || vReply == nil || !reflect.DeepEqual(vReply.Usage, tc.want)) {
				t.Fatal("unexpected vllm usage", vReply, vErr)
			}
			driver := NewZhipuAIModel(map[string]string{"default": server.URL}, URLSuffix{Chat: "chat/completions"})
			reply, err := driver.ChatWithMessages(t.Context(), "glm-test", []Message{{Role: "user", Content: "hello"}}, &APIConfig{APIKey: stringPtr("fixture")}, &ChatConfig{Thinking: &tc.thinking}, nil)
			if tc.fail {
				if err == nil || reply != nil {
					t.Fatal("malformed provider reply accepted", reply)
				}
				return
			}
			if err != nil || reply.Answer == nil || *reply.Answer != "answer" || !reflect.DeepEqual(reply.Usage, tc.want) {
				t.Fatal("unexpected response", reply, err)
			}
			if tc.thinking && (reply.ReasoningContent == nil || *reply.ReasoningContent != "reason") || !tc.thinking && reply.ReasoningContent != nil {
				t.Fatal("unexpected reasoning")
			}
		})
	}
}

func TestZhipuAndVLLMStreamUsage(t *testing.T) {
	for _, tc := range []struct {
		name, extra     string
		want            *TokenUsage
		fail, interrupt bool
	}{
		{"absent", "", nil, false, false},
		{"explicit zero", `,"usage":{"total_tokens":0}`, &TokenUsage{}, false, false},
		{"sum counts", `,"usage":{"prompt_tokens":7,"completion_tokens":3}`, &TokenUsage{PromptTokens: 7, CompletionTokens: 3, TotalTokens: 10}, false, false},
		{"negative", `,"usage":{"prompt_tokens":-1}`, nil, true, false},
		{"invalid", `,"usage":{"total_tokens":"bad"}`, nil, true, false},
		{"interrupted", `,"usage":{"total_tokens":4}`, nil, true, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				fmt.Fprintf(w, "data: {\"choices\":[{\"delta\":{\"content\":\"answer\"},\"finish_reason\":\"stop\"}]%s}\n\ndata: [DONE]\n\n", tc.extra)
			}))
			defer server.Close()
			endpoint := map[string]string{"default": server.URL}
			suffix := URLSuffix{Chat: "chat/completions"}
			for _, driver := range []ModelDriver{NewZhipuAIModel(endpoint, suffix), NewVLLMModel(endpoint, suffix)} {
				config := &ChatConfig{UsageResult: &TokenUsage{TotalTokens: 99}}
				var result []string
				err := driver.ChatStreamlyWithSender(t.Context(), "chat-test", []Message{{Role: "user", Content: "hello"}}, &APIConfig{APIKey: stringPtr("fixture")}, config, nil, func(content, reasoning *string) error {
					if content == nil || reasoning != nil {
						return fmt.Errorf("unexpected delta")
					}
					result = append(result, *content)
					if tc.interrupt && *content == "[DONE]" {
						return io.ErrClosedPipe
					}
					return nil
				})
				if (err != nil) != tc.fail || tc.interrupt && !errors.Is(err, io.ErrClosedPipe) || !reflect.DeepEqual(config.UsageResult, tc.want) || !tc.fail && !reflect.DeepEqual(result, []string{"answer", "[DONE]"}) {
					t.Errorf("%s: output=%v usage=%+v err=%v", driver.Name(), result, config.UsageResult, err)
				}
			}
		})
	}
}

func TestEinoAdapterCountsStreamUsageOnce(t *testing.T) {
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, `data: {"choices":[{"delta":{"content":"text with [DONE] inside"}}],"usage":{"prompt_tokens":7,"completion_tokens":1,"total_tokens":8}}

data: {"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":3,"total_tokens":10}}

data: [DONE]

`)
	}))
	defer server.Close()
	endpoint := map[string]string{"default": server.URL}
	suffix := URLSuffix{Chat: "chat/completions"}
	for _, driver := range []ModelDriver{NewZhipuAIModel(endpoint, suffix), NewVLLMModel(endpoint, suffix)} {
		t.Run(driver.Name(), func(t *testing.T) {
			ctx := tokenizer.WithRunUsage(t.Context())
			adapter := NewEinoChatModel(NewChatModel(driver, stringPtr("chat-test"), &APIConfig{APIKey: stringPtr("fixture")}), nil)
			reader, err := adapter.Stream(ctx, []*schema.Message{{Role: schema.User, Content: "hello"}})
			if err != nil {
				t.Fatal(err)
			}
			defer reader.Close()
			if msg, err := reader.Recv(); err != nil || msg == nil || msg.Content != "text with [DONE] inside" {
				t.Fatalf("first delta: %+v err=%v", msg, err)
			}
			if msg, err := reader.Recv(); !errors.Is(err, io.EOF) {
				t.Fatalf("extra delta: %+v err=%v", msg, err)
			}
			if p, c, n, calls := tokenizer.GetRunUsage(ctx).Snapshot(); p != 7 || c != 3 || n != 10 || calls != 1 {
				t.Fatalf("usage = %d+%d=%d across %d calls", p, c, n, calls)
			}
		})
	}
}
