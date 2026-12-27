package models

import (
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"

	"multirag/internal/common"
)

func TestMinimaxSanitizedProviderLimits(t *testing.T) {
	const limit = `{"base_resp":{"status_code":1027,"status_msg":"frequency limit reached private-prompt"},"choices":[{"message":{"content":"false success"}}]}`
	const compatible = `{"error":{"code":"rate_limit_exceeded","message":"private-prompt"}}`
	for _, tc := range []struct {
		name   string
		status int
		body   string
		stream bool
		want   []string
	}{
		{"base", 200, limit, false, []string{"frequency limit reached", "rate limit", "1027"}},
		{"compatible", 200, compatible, false, []string{"rate limit exceeded"}},
		{"http", 429, compatible, false, []string{"HTTP 429", "rate limit exceeded"}},
		{"http base", 400, limit, false, []string{"HTTP 400", "frequency limit reached", "1027"}},
		{"opaque", 503, strings.Repeat("private-prompt", 8192), false, []string{"HTTP 503"}},
		{"sse", 200, "data: " + limit + "\n\ndata: [DONE]\n\n", true, []string{"frequency limit reached", "rate limit", "1027"}},
		{"sse compatible", 200, "data: " + compatible + "\n\ndata: [DONE]\n\n", true, []string{"rate limit exceeded"}},
		{"sse http", 429, compatible, true, []string{"HTTP 429", "rate limit exceeded"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				if tc.stream && tc.status == 200 {
					w.Header().Set("Content-Type", "text/event-stream")
				}
				w.WriteHeader(tc.status)
				_, _ = io.WriteString(w, tc.body)
			}))
			driver := NewMinimaxModel(map[string]string{"default": srv.URL}, URLSuffix{Chat: "chat"})
			for _, tools := range []any{nil, []map[string]any{{"type": "function", "function": map[string]any{"name": "lookup"}}}} {
				api := &APIConfig{APIKey: stringPtr("secret-key")}
				config := &ChatConfig{Tools: tools}
				var usage common.ModelUsage
				var err error
				messages := []Message{{Role: "user", Content: "hi"}}
				if tc.stream {
					err = driver.ChatStreamlyWithSender(t.Context(), "minimax", messages, api, config, &usage, func(*string, *string) error { return fmt.Errorf("unexpected frame") })
				} else {
					var reply *ChatResponse
					reply, err = driver.ChatWithMessages(t.Context(), "minimax", messages, api, config, &usage)
					if reply != nil {
						t.Fatal("error treated as completion")
					}
				}
				if err == nil || usage.Reported || config.UsageResult != nil || strings.Contains(err.Error(), "private-prompt") || strings.Contains(err.Error(), "secret-key") {
					t.Fatal("missing error, unsanitized response or committed usage")
				}
				for _, word := range tc.want {
					if !strings.Contains(err.Error(), word) {
						t.Errorf("expected %q in %q", word, err)
					}
				}
			}
		})
	}
}
