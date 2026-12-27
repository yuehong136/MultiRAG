package models

import (
	"fmt"
	"net/http"
	"reflect"
	"testing"

	"multirag/internal/common"
)

func TestSharedChatCompletionUsage(t *testing.T) {
	const answer = `{"choices":[{"message":{"content":"yes","reasoning_content":"why"}}],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}`
	const chunk = "data: " + `{"choices":[{"delta":{"content":"yes","reasoning_content":"why"}}]}` + "\n\n"
	const counts = "data: " + `{"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}` + "\n\n"
	const done = "data: [DONE]\n\n"
	for _, tc := range []struct {
		name, body   string
		stream, fail bool
	}{
		{"json", answer, false, false},
		{"duplicate final counts", chunk + counts + counts + done + done, true, false},
		{"interrupted after counts", chunk + counts + "data: {\"error\":{\"message\":\"closed\"}}\n\n" + done, true, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				if tc.stream {
					w.Header().Set("Content-Type", "text/event-stream")
				}
				fmt.Fprint(w, tc.body)
			}))
			endpoint := map[string]string{"default": srv.URL}
			suffix := URLSuffix{Chat: "chat/completions"}
			for _, driver := range []ModelDriver{NewDeepSeekModel(endpoint, suffix), NewZhipuAIModel(endpoint, suffix)} {
				api := &APIConfig{APIKey: stringPtr("fixture")}
				config := &ChatConfig{collectUsage: true, Thinking: boolPtr(true)}
				var usage common.ModelUsage
				messages := []Message{{Role: "user", Content: "question"}}
				var tokens *TokenUsage
				var err error
				var frames []string
				if tc.stream {
					err = driver.ChatStreamlyWithSender(t.Context(), "chat", messages, api, config, &usage, func(content, reason *string) error {
						if reason != nil {
							frames = append(frames, *reason)
						}
						if content != nil {
							frames = append(frames, *content)
						}
						return nil
					})
					tokens = config.UsageResult
				} else {
					var result *ChatResponse
					result, err = driver.ChatWithMessages(t.Context(), "chat", messages, api, config, &usage)
					if result != nil {
						tokens = result.Usage
						if result.ReasoningContent != nil && result.Answer != nil {
							frames = []string{*result.ReasoningContent, *result.Answer}
						}
					}
				}
				want := []string{"why", "yes"}
				if tc.stream && !tc.fail {
					want = append(want, "[DONE]")
				}
				if (err != nil) != tc.fail || !reflect.DeepEqual(frames, want) {
					t.Errorf("%s frames=%q err=%v", driver.Name(), frames, err)
				}
				if tc.fail {
					if usage.Reported || tokens != nil {
						t.Errorf("%s reported incomplete bill", driver.Name())
					}
				} else if !usage.Reported || usage.InputTokens != 3 || usage.OutputTokens != 2 || usage.TotalTokens != 5 || tokens == nil || tokens.TotalTokens != 5 {
					t.Errorf("%s usage=%+v tokens=%+v", driver.Name(), usage, tokens)
				}
			}
		})
	}
}
