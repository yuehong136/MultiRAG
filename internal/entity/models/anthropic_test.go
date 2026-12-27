package models

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"multirag/internal/common"
)

func anthropicTestPtr[T any](value T) *T { return &value }

func TestAnthropicNativeMessagesHTTP(t *testing.T) {
	for _, thinking := range []*bool{nil, anthropicTestPtr(false), anthropicTestPtr(true)} {
		t.Run(fmt.Sprint(thinking), func(t *testing.T) {
			fixture := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != "POST" || r.URL.Path != "/office/v1/messages" || r.Header.Get("x-api-key") != "fixture" || r.Header.Get("anthropic-version") != anthropicVersion || r.Header.Get("Authorization") != "" {
					t.Error("native request headers/path", r.URL.Path, r.Header)
				}
				var body map[string]any
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Error(err)
				}
				if body["model"] != "claude-sonnet-4-5-20250929" || body["max_tokens"] != float64(2048) || body["system"] != "rules\n\nmore\nrules" || body["temperature"] != 0.2 || body["top_p"] != nil || !reflect.DeepEqual(body["stop_sequences"], []any{"END"}) {
					t.Error("native config", body)
				}
				messages, _ := body["messages"].([]any)
				if len(messages) != 2 {
					t.Error("history lost", messages)
				} else {
					blocks, _ := messages[1].(map[string]any)["content"].([]any)
					if len(blocks) != 3 {
						t.Error("images lost", blocks)
					} else {
						urlSource := blocks[1].(map[string]any)["source"].(map[string]any)
						dataSource := blocks[2].(map[string]any)["source"].(map[string]any)
						if urlSource["type"] != "url" || urlSource["url"] != "https://example.com/image.png" || dataSource["type"] != "base64" || dataSource["media_type"] != "image/png" || dataSource["data"] != "aGVsbG8=" {
							t.Error("native images", blocks)
						}
					}
				}
				if thinking == nil {
					if body["thinking"] != nil {
						t.Error("omitted thinking became explicit")
					}
				} else {
					value, _ := body["thinking"].(map[string]any)
					if *thinking && (value["type"] != "enabled" || value["budget_tokens"] != float64(1024)) || !*thinking && value["type"] != "disabled" {
						t.Error("thinking lost", value)
					}
				}
				fmt.Fprint(w, `{"content":[{"type":"thinking","thinking":"reason"},{"type":"text","text":"ans"},{"type":"text","text":"wer"}]}`)
			}))
			defer fixture.Close()
			urls := map[string]string{"default": "http://unused.invalid", "office": fixture.URL + "/office/"}
			d := NewAnthropicModel(urls, URLSuffix{Chat: "v1/messages"})
			urls["office"] = "http://mutated.invalid"
			limit, temp, top, stop := 2048, 0.2, 0.8, []string{"END"}
			api := &APIConfig{APIKey: stringPtr(" fixture "), Region: stringPtr("office")}
			messages := []Message{
				{Role: "system", Content: "rules"},
				{Role: "system", Content: []map[string]any{{"type": "text", "text": "more"}, {"type": "text", "text": "rules"}}},
				{Role: "assistant", Content: "old"},
				{Role: "user", Content: []any{map[string]any{"type": "text", "text": "what?"}, map[string]any{"type": "image_url", "image_url": map[string]any{"url": "https://example.com/image.png"}}, map[string]any{"type": "image_url", "image_url": map[string]any{"url": "data:image/png;base64,aGVsbG8="}}}},
			}
			answer, err := d.ChatWithMessages(t.Context(), "claude-sonnet-4-5-20250929", messages, api, &ChatConfig{MaxTokens: &limit, Temperature: &temp, TopP: &top, Stop: &stop, Thinking: thinking}, nil)
			if err != nil || answer == nil || answer.Answer == nil || *answer.Answer != "answer" || answer.ReasoningContent == nil || *answer.ReasoningContent != "reason" || api.Context != nil {
				t.Fatal(answer, err)
			}
		})
	}
}

func TestAnthropicPreflightAndUnsupported(t *testing.T) {
	d := NewAnthropicModel(map[string]string{"default": "http://unused.invalid"}, URLSuffix{Chat: "v1/messages", Models: "v1/models"})
	var calls int
	d.httpClient.Transport = lmStudioTransportFunc(func(r *http.Request) (*http.Response, error) { calls++; return nil, errors.New("unexpected request") })
	api := &APIConfig{APIKey: stringPtr("fixture")}
	badMessages := [][]Message{
		nil, {{Role: "system", Content: "only"}}, {{Role: "tool", Content: "q"}}, {{Role: "user", Content: nil}}, {{Role: "user", Content: " "}},
		{{Role: "user", Content: []any{42}}}, {{Role: "user", Content: []any{map[string]any{"type": "text", "text": 42}}}},
		{{Role: "user", Content: []any{map[string]any{"type": "video_url"}}}},
	}
	for _, source := range []any{nil, map[string]any{}, map[string]any{"type": "url", "url": "file:///tmp/a.png"}, map[string]any{"type": "url", "url": "https://user:password@example.com/image.png"}, map[string]any{"type": "base64", "media_type": "image/png", "data": "bad"}, map[string]any{"type": "base64", "media_type": "image/png", "data": ""}, map[string]any{"type": "base64", "media_type": "text/plain", "data": "aA=="}} {
		badMessages = append(badMessages, []Message{{Role: "user", Content: []map[string]any{{"type": "image", "source": source}}}})
	}
	for _, messages := range badMessages {
		if answer, err := d.ChatWithMessages(t.Context(), "claude", messages, api, nil, nil); err == nil || answer != nil {
			t.Fatal("bad message succeeded", messages, answer, err)
		}
	}
	good := []Message{{Role: "user", Content: "q"}}
	for _, invalid := range []*APIConfig{nil, {}, {APIKey: stringPtr(" ")}, {APIKey: stringPtr("fixture"), Region: stringPtr("missing")}} {
		if answer, err := d.ChatWithMessages(t.Context(), "claude", good, invalid, nil, nil); err == nil || answer != nil {
			t.Fatal(answer, err)
		}
	}
	for _, config := range []*ChatConfig{{MaxTokens: anthropicTestPtr(0)}, {Thinking: anthropicTestPtr(true), MaxTokens: anthropicTestPtr(1024)}, {Temperature: anthropicTestPtr(math.NaN())}} {
		if answer, err := d.ChatWithMessages(t.Context(), "claude", good, api, config, nil); err == nil || answer != nil {
			t.Fatal(answer, err)
		}
	}
	if _, err := d.ChatWithMessages(t.Context(), " ", good, api, nil, nil); err == nil {
		t.Fatal("empty model")
	}
	if err := d.ChatStreamlyWithSender(t.Context(), "claude", good, api, nil, nil, nil); err == nil {
		t.Fatal("missing stream sender")
	}
	for _, msgs := range badMessages {
		if err := d.ChatStreamlyWithSender(t.Context(), "claude", msgs, api, nil, nil, func(*string, *string) error { return nil }); err == nil {
			t.Fatal("invalid stream input")
		}
	}
	if _, err := d.Embed(t.Context(), stringPtr("claude"), []string{"q"}, api, nil, nil); err == nil {
		t.Fatal("embedding")
	}
	if _, ok := any(d).(TTSDriver); ok {
		t.Fatal("invented TTS")
	}
	if _, ok := any(d).(ASRDriver); ok {
		t.Fatal("invented ASR")
	}
	if calls != 0 {
		t.Fatal("rejected operation reached provider", calls)
	}
}

func TestAnthropicStrictResponsesHTTP(t *testing.T) {
	for _, body := range []string{``, `null`, `{}`, `{"content":[]}`, `{"content":[{"type":"text"}]}`, `{"content":[{"type":"text","text":null}]}`, `{"content":[{"type":"text","text":" "}]}`, `{"content":[{"type":"thinking","thinking":"thought"}]}`, `{"content":[{"type":"text","text":"ok"},{"type":"thinking"}]}`, `{"content":[{"type":"tool_use"}]}`, `{"content":[{"type":"text","text":"ok"}],"error":{"message":"private-body"}}`, `{"content":[{"type":"text","text":"ok"}]} {}`} {
		t.Run(body, func(t *testing.T) {
			fixture := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, body) }))
			defer fixture.Close()
			d := NewAnthropicModel(map[string]string{"default": fixture.URL}, URLSuffix{Chat: "messages"})
			answer, err := d.ChatWithMessages(t.Context(), "claude", []Message{{Role: "user", Content: "q"}}, &APIConfig{APIKey: stringPtr("fixture")}, nil, nil)
			if err == nil || answer != nil || strings.Contains(err.Error(), "private-body") {
				t.Fatal(answer, err)
			}
		})
	}
}

func TestAnthropicDiscoveryHTTP(t *testing.T) {
	for _, body := range []string{`{"data":[]}`, `{"data":[{"id":"claude"}]}`, `{}`, `{"data":null}`, `{"data":[{"id":""}]}`, `{"data":[{"id":"claude"},{"id":"claude"}]}`, `{"error":{"message":"private-body"}}`, `{"data":[]} {}`} {
		t.Run(body, func(t *testing.T) {
			var calls atomic.Int32
			fixture := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				if r.Method != "GET" || r.URL.Path != "/v1/models" || r.Header.Get("x-api-key") != "fixture" {
					t.Error("discovery request")
				}
				fmt.Fprint(w, body)
			}))
			defer fixture.Close()
			d := NewAnthropicModel(map[string]string{"default": fixture.URL}, URLSuffix{Models: "v1/models"})
			api := &APIConfig{APIKey: stringPtr("fixture")}
			result, err := discoveredModelNames(d.ListModels(t.Context(), api))
			valid := body == `{"data":[]}` || body == `{"data":[{"id":"claude"}]}`
			if valid {
				if err != nil || result == nil {
					t.Fatal(result, err)
				}
			} else if err == nil || result != nil || strings.Contains(err.Error(), "private-body") {
				t.Fatal(result, err)
			}
			if e := d.CheckConnection(t.Context(), api); (e == nil) != valid || calls.Load() != 2 {
				t.Fatal(e, calls.Load())
			}
		})
	}
}

func TestAnthropicHTTPStatusAndCancellation(t *testing.T) {
	for _, status := range []int{401, 403, 429, 500} {
		fixture := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(status); fmt.Fprint(w, "private-body") }))
		d := NewAnthropicModel(map[string]string{"default": fixture.URL}, URLSuffix{Chat: "messages"})
		answer, err := d.ChatWithMessages(t.Context(), "claude", []Message{{Role: "user", Content: "q"}}, &APIConfig{APIKey: stringPtr("fixture")}, nil, nil)
		fixture.Close()
		if err == nil || answer != nil || !strings.Contains(err.Error(), fmt.Sprint(status)) || strings.Contains(err.Error(), "private-body") {
			t.Fatal(answer, err)
		}
	}
	started := make(chan struct{})
	fixture := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body any
		json.NewDecoder(r.Body).Decode(&body)
		close(started)
		<-r.Context().Done()
	}))
	defer fixture.Close()
	d := NewAnthropicModel(map[string]string{"default": fixture.URL}, URLSuffix{Chat: "messages"})
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	result := make(chan error, 1)
	go func() {
		_, err := d.ChatWithMessages(ctx, "claude", []Message{{Role: "user", Content: "q"}}, &APIConfig{APIKey: stringPtr("fixture"), Context: ctx}, nil, nil)
		result <- err
	}()
	select {
	case <-started:
		cancel()
	case <-ctx.Done():
		t.Fatal("request did not start")
	}
	if err := <-result; !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}

func TestAnthropicStreamNativeFrames(t *testing.T) {
	first := make(chan struct{})
	peer := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body["stream"] != true || body["system"] != "system" || body["max_tokens"] != float64(2048) || body["thinking"] == nil || r.URL.Path != "/gateway/v1/messages" || r.Header.Get("Accept") != "text/event-stream" || r.Header.Get("x-api-key") != "fixture" || r.Header.Get("anthropic-version") != anthropicVersion {
			t.Error("invalid native stream", err)
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, `: heartbeat

event: message_start
data: {"type":"message_start","message":{"id":"req-1","usage":{"input_tokens":5}}}

data: {"type":"ping"}

data: {"type":"content_block_delta","delta":{"type":"thinking_delta","thinking":"reason"}}

`)
		w.(http.Flusher).Flush()
		select {
		case <-first:
		case <-r.Context().Done():
			return
		case <-time.After(5 * time.Second):
			t.Error("buffered stream")
			return
		}
		fmt.Fprint(w, `data: {"type":"content_block_delta",
data: "delta":{"type":"text_delta","text":"answer"}}

data: {"type":"message_delta","usage":{"output_tokens":1}}

data: {"type":"message_delta","usage":{"output_tokens":2}}

data: {"type":"message_stop"}

`)
		w.(http.Flusher).Flush()
		select {
		case <-r.Context().Done():
		case <-time.After(5 * time.Second):
			t.Error("did not close after stop")
		}
	}))
	defer peer.Close()
	d := NewAnthropicModel(map[string]string{"default": peer.URL + "/gateway/v1/"}, URLSuffix{Chat: "v1/messages"})
	cfg := &ChatConfig{Thinking: anthropicTestPtr(true), collectUsage: true}
	var usage common.ModelUsage
	var output []string
	err := d.ChatStreamlyWithSender(t.Context(), "claude-3-5-sonnet", []Message{{Role: "system", Content: "system"}, {Role: "user", Content: "q"}}, &APIConfig{APIKey: stringPtr("fixture")}, cfg, &usage, func(text, reason *string) error {
		if reason != nil {
			output = append(output, "reason:"+*reason)
			close(first)
		}
		if text != nil {
			output = append(output, *text)
		}
		if usage.Reported || cfg.UsageResult != nil {
			t.Error("charged before terminal write")
		}
		return nil
	})
	if err != nil || !reflect.DeepEqual(output, []string{"reason:reason", "answer", "[DONE]"}) || usage.RequestID != "req-1" || usage.InputTokens != 5 || usage.OutputTokens != 2 || usage.TotalTokens != 7 || cfg.UsageResult == nil || cfg.UsageResult.TotalTokens != 7 {
		t.Fatal(output, usage, err)
	}
}

func TestAnthropicStreamFailure(t *testing.T) {
	for _, name := range []string{"truncated", "malformed", "bad-type", "provider", "status", "cancel", "write", "done", "timeout", "invalid-usage", "partial-stop"} {
		t.Run(name, func(t *testing.T) {
			peer := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				if name == "status" {
					http.Error(w, "private", 429)
					return
				}
				fmt.Fprint(w, `data: {"type":"message_start","message":{"usage":{"input_tokens":5}}}

data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"first"}}

`)
				switch name {
				case "truncated":
					return
				case "malformed":
					fmt.Fprint(w, "data: {private\n\n")
				case "bad-type":
					fmt.Fprint(w, "data: {\"type\":\"content_block_delta\",\"delta\":{\"type\":\"text_delta\",\"text\":42}}\n\n")
				case "invalid-usage":
					fmt.Fprint(w, "data: {\"type\":\"message_delta\",\"usage\":{\"output_tokens\":-1}}\n\n")
				case "provider":
					fmt.Fprint(w, "data: {\"type\":\"error\",\"error\":{\"message\":\"private\"}}\n\n")
				case "timeout":
					w.(http.Flusher).Flush()
					<-r.Context().Done()
					return
				case "partial-stop":
					fmt.Fprint(w, "data: {\"type\":\"message_stop\"}\n")
					return
				}
				fmt.Fprint(w, "data: {\"type\":\"message_stop\"}\n\n")
			}))
			defer peer.Close()
			d := NewAnthropicModel(map[string]string{"default": peer.URL}, URLSuffix{Chat: "v1/messages"})
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			if name == "timeout" {
				var end context.CancelFunc
				ctx, end = context.WithTimeout(ctx, 200*time.Millisecond)
				defer end()
			}
			cfg := &ChatConfig{UsageResult: &TokenUsage{TotalTokens: 77}}
			u := common.ModelUsage{Reported: true, TotalTokens: 77, RequestID: "stale"}
			rejected := errors.New("receiver failed")
			terminals := 0
			err := d.ChatStreamlyWithSender(ctx, "claude", []Message{{Role: "user", Content: "q"}}, &APIConfig{APIKey: stringPtr("fixture")}, cfg, &u, func(text, _ *string) error {
				if text != nil && *text == "[DONE]" {
					terminals++
					if name == "done" {
						return rejected
					}
				}
				if name == "cancel" {
					cancel()
				}
				if name == "write" {
					return rejected
				}
				return nil
			})
			if err == nil || strings.Contains(err.Error(), "private") || u.Reported || u.RequestID != "" || cfg.UsageResult != nil || terminals > 0 && name != "done" {
				t.Fatal(err, u, terminals)
			}
			if name == "cancel" && !errors.Is(err, context.Canceled) || name == "timeout" && !errors.Is(err, context.DeadlineExceeded) || (name == "write" || name == "done") && !errors.Is(err, rejected) {
				t.Fatal(err)
			}
		})
	}
}
