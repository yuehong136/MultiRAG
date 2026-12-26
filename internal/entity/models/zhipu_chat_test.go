package models

import (
	"fmt"
	"net/http"
	"reflect"
	"testing"
)

func TestZhipuUsageAndThinkingAreRequestScoped(t *testing.T) {
	for _, tc := range []struct {
		name, raw string
		want      *ChatUsage
		thinking  bool
		fail      bool
	}{
		{"with counts", `{"choices":[{"message":{"content":"answer","reasoning_content":"\nreason"}}],"usage":{"prompt_tokens":7,"completion_tokens":3,"total_tokens":10}}`, &ChatUsage{PromptTokens: 7, CompletionTokens: 3, TotalTokens: 10}, true, false},
		{"no counts", `{"choices":[{"message":{"content":"answer","reasoning_content":"private"}}]}`, nil, false, false},
		{"explicit zeros", `{"choices":[{"message":{"content":"answer"}}],"usage":{"prompt_tokens":0,"completion_tokens":0,"total_tokens":0}}`, &ChatUsage{}, false, false},
		{"sum counts", `{"choices":[{"message":{"content":"answer"}}],"usage":{"prompt_tokens":4,"completion_tokens":1}}`, &ChatUsage{PromptTokens: 4, CompletionTokens: 1, TotalTokens: 5}, false, false},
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
			vReply, vErr := vllm.ChatWithMessages("vllm-test", []Message{{Role: "user", Content: "hello"}}, &APIConfig{}, &ChatConfig{Thinking: &tc.thinking})
			if tc.fail && (vErr == nil || vReply != nil) || !tc.fail && (vErr != nil || vReply == nil || !reflect.DeepEqual(vReply.Usage, tc.want)) {
				t.Fatal("unexpected vllm usage", vReply, vErr)
			}
			driver := NewZhipuAIModel(map[string]string{"default": server.URL}, URLSuffix{Chat: "chat/completions"})
			reply, err := driver.ChatWithMessages("glm-test", []Message{{Role: "user", Content: "hello"}}, &APIConfig{APIKey: stringPtr("fixture")}, &ChatConfig{Thinking: &tc.thinking})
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
