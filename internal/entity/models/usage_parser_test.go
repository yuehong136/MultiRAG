package models

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"

	"multirag/internal/common"
)

func TestOpenAIUsageFormats(t *testing.T) {
	for _, tc := range []struct {
		raw     string
		want    *TokenUsage
		invalid bool
	}{
		{`null`, nil, false}, {`{}`, nil, false}, {`{"details":{}}`, nil, false},
		{`{"prompt_tokens":0,"input_tokens":88,"completion_tokens":0,"output_tokens":99}`, &TokenUsage{}, false},
		{`{"input_tokens":7,"output_tokens":5}`, &TokenUsage{PromptTokens: 7, CompletionTokens: 5, TotalTokens: 12}, false},
		{`{"prompt_tokens":7,"output_tokens":5,"total_tokens":16}`, &TokenUsage{PromptTokens: 7, CompletionTokens: 5, TotalTokens: 16}, false},
		{`{"input_tokens":7,"total_tokens":0}`, &TokenUsage{PromptTokens: 7, TotalTokens: 7}, false},
		{`{"completion_tokens":-1}`, nil, true},
		{`{"input_tokens":0.5}`, nil, true},
		{`{"output_tokens":9223372036854775808}`, nil, true},
	} {
		for _, parse := range []func(json.RawMessage) (*TokenUsage, error){OpenAIParserConfig.ResponseParser, OpenAIParserConfig.StreamParser} {
			got, err := parse(json.RawMessage(tc.raw))
			if (err != nil) != tc.invalid || (got == nil) != (tc.want == nil) || got != nil && *got != *tc.want {
				t.Errorf("usage %s returned %+v, %v", tc.raw, got, err)
			}
		}
	}
}

func TestBaseModelJSONPostCredentialsAndCancellation(t *testing.T) {
	for _, tc := range []struct {
		api  *APIConfig
		auth string
	}{
		{nil, ""}, {&APIConfig{}, ""}, {&APIConfig{APIKey: stringPtr("  ")}, ""}, {&APIConfig{APIKey: stringPtr(" key ")}, "Bearer key"},
	} {
		srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			var body map[string]bool
			wantHeaders := 0
			if tc.auth != "" {
				wantHeaders = 1
			}
			if r.Method != http.MethodPost || r.URL.Path != "/v1/chat" || r.Header.Get("Content-Type") != "application/json" || r.Header.Get("Authorization") != tc.auth ||
				len(r.Header.Values("Authorization")) != wantHeaders || json.NewDecoder(r.Body).Decode(&body) != nil || !body["ok"] {
				t.Error("unexpected model request")
			}
			fmt.Fprint(w, "response")
		}))
		driver := BaseModel{httpClient: srv.Client()}
		if err := driver.doStreamRequest(t.Context(), srv.URL+"/v1/chat", tc.api, map[string]any{"ok": true}, func(reader io.Reader) error {
			data, err := io.ReadAll(reader)
			if string(data) != "response" {
				t.Errorf("body = %q", data)
			}
			return err
		}); err != nil {
			t.Fatal(err)
		}
		ctx, cancel := context.WithCancel(t.Context())
		cancel()
		if _, err := driver.doRequest(ctx, srv.URL, tc.api, nil); !errors.Is(err, context.Canceled) {
			t.Fatalf("canceled request: %v", err)
		}
	}
}

func TestDeepSeekUsageSnapshotsAndRequestID(t *testing.T) {
	srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Stream  bool `json:"stream"`
			Options struct {
				Include bool `json:"include_usage"`
			} `json:"stream_options"`
		}
		if json.NewDecoder(r.Body).Decode(&body) != nil || body.Stream != body.Options.Include || r.Header.Get("Authorization") != "Bearer test-key" {
			t.Error("invalid request options")
		}
		if !body.Stream {
			fmt.Fprint(w, `{"id":"req-1","choices":[{"message":{"content":"answer","reasoning_content":"\nreason"}}],"usage":{"input_tokens":7,"output_tokens":5}}`)
			return
		}
		fmt.Fprint(w, "data: "+`{"id":"req-2","choices":[{"delta":{"content":"answer"},"finish_reason":"stop"}],"usage":{"total_tokens":2}}`+"\n\n")
		fmt.Fprint(w, "data: "+`{"choices":[],"usage":{"input_tokens":7,"output_tokens":5}}`+"\n\ndata: [DONE]\n\n")
	}))
	driver := newDeepSeekForTest(srv.URL)
	api := &APIConfig{APIKey: stringPtr("test-key")}
	messages := []Message{{Role: "user", Content: "hello"}}
	var usage common.ModelUsage
	check := func(id string) {
		t.Helper()
		if !usage.Reported || usage.InputTokens != 7 || usage.OutputTokens != 5 || usage.TotalTokens != 12 || usage.RequestID != id {
			t.Fatalf("usage=%+v", usage)
		}
	}
	resp, err := driver.ChatWithMessages(t.Context(), "deepseek-chat", messages, api, nil, &usage)
	if err != nil || resp.ReasoningContent == nil || *resp.ReasoningContent != "reason" || *resp.Answer != "answer" {
		t.Fatalf("response=%v, err=%v", resp, err)
	}
	check("req-1")
	if err := driver.ChatStreamlyWithSender(t.Context(), "deepseek-chat", messages, api, nil, &usage, func(*string, *string) error { return nil }); err != nil {
		t.Fatal(err)
	}
	check("req-2")
	failure := errors.New("sender stopped")
	err = driver.ChatStreamlyWithSender(t.Context(), "deepseek-chat", messages, api, nil, &usage, func(content, reason *string) error {
		if content != nil && strings.Contains(*content, "DONE") {
			return failure
		}
		return nil
	})
	if !errors.Is(err, failure) || usage.Reported || usage.RequestID != "" {
		t.Fatalf("sender error=%v usage=%+v", err, usage)
	}
}
