package models

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"multirag/internal/common"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
)

func TestJinaChatHTTP(t *testing.T) {
	var calls atomic.Int32
	fixture := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		var body map[string]any
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
		if r.Method != http.MethodPost || r.URL.Path != "/office/chat/completions" || r.Header.Get("Authorization") != "Bearer key" || r.Header.Get("Content-Type") != "application/json" || body["model"] != "jina-vlm" || body["stream"] != false || body["max_tokens"] != float64(128) || body["temperature"] != 0.2 || body["top_p"] != 0.8 || !reflect.DeepEqual(body["stop"], []any{"END"}) {
			t.Error("Jina request lost config", body, r.URL.Path)
		}
		messages, _ := body["messages"].([]any)
		if len(messages) != 3 || messages[0].(map[string]any)["role"] != "system" || messages[1].(map[string]any)["role"] != "assistant" {
			t.Error("history lost", messages)
		}
		fmt.Fprint(w, `{"choices":[{"message":{"content":"answer"}}]}`)
	}))
	defer fixture.Close()
	urls := map[string]string{"default": "http://unused.invalid", "office": fixture.URL + "/office/"}
	d := NewJinaModel(urls, URLSuffix{Chat: "chat/completions"})
	urls["office"] = "http://mutated.invalid"
	limit, temp, topP, stop := 128, 0.2, 0.8, []string{"END"}
	api := &APIConfig{APIKey: stringPtr(" key "), Region: stringPtr("office")}
	response, err := d.ChatWithMessages(t.Context(), "jina-vlm", []Message{{Role: "system", Content: "rules"}, {Role: "assistant", Content: "old"}, {Role: "user", Content: "q"}}, api, &ChatConfig{MaxTokens: &limit, Temperature: &temp, TopP: &topP, Stop: &stop}, nil)
	if err != nil || response == nil || response.Answer == nil || *response.Answer != "answer" || calls.Load() != 1 || api.Context != nil {
		t.Fatal(response, err, calls.Load())
	}
	if err := d.ChatStreamlyWithSender(t.Context(), "jina-vlm", []Message{{Role: "user", Content: "q"}}, api, nil, nil, nil); err == nil || calls.Load() != 1 {
		t.Fatal("nil sender reached the network")
	}
}

func TestJinaChatFailuresHTTP(t *testing.T) {
	for _, response := range []string{``, `null`, `{}`, `{"choices":[]}`, `{"choices":[{}]}`, `{"choices":[{"message":{"content":null}}]}`, `{"choices":[{"message":{"content":" "}}]}`, `{"choices":[{"message":{"content":42}}]}`, `{"choices":[{"message":{"content":"ok"}}],"error":{"message":"private-body"}}`, `{"choices":[{"message":{"content":"ok"}}]} {}`} {
		t.Run(response, func(t *testing.T) {
			fixture := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, response) }))
			defer fixture.Close()
			d := NewJinaModel(map[string]string{"default": fixture.URL}, URLSuffix{Chat: "chat"})
			answer, err := d.ChatWithMessages(t.Context(), "jina-vlm", []Message{{Role: "user", Content: "q"}}, &APIConfig{APIKey: stringPtr("key")}, nil, nil)
			if err == nil || answer != nil || strings.Contains(err.Error(), "private-body") {
				t.Fatal(answer, err)
			}
		})
	}
	for _, status := range []int{401, 429, 500} {
		t.Run(fmt.Sprint(status), func(t *testing.T) {
			fixture := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(status); fmt.Fprint(w, "private-body") }))
			defer fixture.Close()
			d := NewJinaModel(map[string]string{"default": fixture.URL}, URLSuffix{Chat: "chat"})
			answer, err := d.ChatWithMessages(t.Context(), "jina-vlm", []Message{{Role: "user", Content: "q"}}, &APIConfig{APIKey: stringPtr("key")}, nil, nil)
			if err == nil || answer != nil || !strings.Contains(err.Error(), fmt.Sprint(status)) || strings.Contains(err.Error(), "private-body") {
				t.Fatal(answer, err)
			}
		})
	}
}

func TestJinaChatPreflightAndCancellation(t *testing.T) {
	d := NewJinaModel(map[string]string{"default": "http://unused.invalid"}, URLSuffix{Chat: "chat"})
	var calls int
	d.httpClient.Transport = lmStudioTransportFunc(func(r *http.Request) (*http.Response, error) { calls++; return nil, errors.New("unexpected request") })
	for _, api := range []*APIConfig{nil, {}, {APIKey: stringPtr(" ")}, {APIKey: stringPtr("key"), Region: stringPtr("missing")}} {
		if answer, err := d.ChatWithMessages(t.Context(), "jina-vlm", []Message{{Role: "user", Content: "q"}}, api, nil, nil); err == nil || answer != nil {
			t.Fatal(answer, err)
		}
	}
	api := &APIConfig{APIKey: stringPtr("key")}
	if _, err := d.ChatWithMessages(t.Context(), " ", []Message{{Role: "user", Content: "q"}}, api, nil, nil); err == nil {
		t.Fatal("empty name")
	}
	if _, err := d.ChatWithMessages(t.Context(), "jina-vlm", nil, api, nil, nil); err == nil {
		t.Fatal("empty messages")
	}
	if calls != 0 {
		t.Fatal("invalid request reached provider")
	}
	started := make(chan struct{})
	fixture := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body any
		json.NewDecoder(r.Body).Decode(&body)
		close(started)
		<-r.Context().Done()
	}))
	defer fixture.Close()
	d = NewJinaModel(map[string]string{"default": fixture.URL}, URLSuffix{Chat: "chat"})
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	result := make(chan error, 1)
	go func() {
		_, err := d.ChatWithMessages(ctx, "jina-vlm", []Message{{Role: "user", Content: "q"}}, &APIConfig{APIKey: stringPtr("key"), Context: ctx}, nil, nil)
		result <- err
	}()
	<-started
	cancel()
	if err := <-result; !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}

func TestJinaVLMStreams(t *testing.T) {
	for _, native := range []bool{false, true} {
		for _, tools := range []bool{false, true} {
			t.Run(fmt.Sprintf("native=%v/tools=%v", native, tools), func(t *testing.T) {
				peer := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					var payload map[string]any
					if err := json.NewDecoder(r.Body).Decode(&payload); err != nil || payload["enable_thinking"] != true || payload["model"] != "jina-vlm" || payload["stream"] != true || (payload["tools"] != nil) != tools || payload["stream_options"].(map[string]any)["include_usage"] != true || r.Header.Get("Authorization") != "Bearer selected" {
						t.Error("lost Jina request contract")
					}
					for _, s := range []string{
						`{"choices":[{"delta":{"type":"think","content":"第一"}}]}`,
						`{"choices":[{"delta":{"type":"think","content":"步</th"}}]}`,
						`{"choices":[{"delta":{"content":"ink>答"}}]}`,
						`{"choices":[{"delta":{"type":"think","content":"案"}}]}`,
						`{"id":"done","choices":[],"usage":{"prompt_tokens":3,"completion_tokens":4,"total_tokens":7}}`,
					} {
						if native {
							fmt.Fprintln(w, s)
						} else {
							fmt.Fprintf(w, "data: %s\n\n", s)
						}
					}
					if !native {
						fmt.Fprint(w, "data: [DONE]\n\n")
					}
				}))
				driver := NewJinaModel(map[string]string{"default": peer.URL}, URLSuffix{Chat: "chat"})
				cfg := &ChatConfig{Thinking: new(true), collectUsage: true}
				if tools {
					cfg.Tools = []map[string]any{{"type": "function", "function": map[string]any{"name": "lookup"}}}
				}
				var answer, thought strings.Builder
				var usage common.ModelUsage
				err := driver.ChatStreamlyWithSender(t.Context(), "jina-vlm", []Message{{Role: "user", Content: "q"}}, &APIConfig{APIKey: stringPtr("selected")}, cfg, &usage, func(c, r *string) error {
					if c != nil {
						answer.WriteString(*c)
					}
					if r != nil {
						thought.WriteString(*r)
					}
					return nil
				})
				if err != nil || answer.String() != "答案[DONE]" || thought.String() != "第一步" || usage.TotalTokens != 7 || usage.RequestID != "done" || cfg.UsageResult == nil {
					t.Fatal("Jina-VLM stream", err, answer.String(), thought.String(), usage)
				}
			})
		}
	}
}

func TestJinaSystemMessagesStayLocalToHostedRequest(t *testing.T) {
	image := map[string]any{"type": "image_url", "image_url": map[string]any{"url": "https://example.invalid/image.png"}}
	data := []Message{{Role: "system", Content: "alpha"}, {Role: "system", Content: "beta"}, {Role: "user", Content: []any{image}}}
	encoded, _ := json.Marshal(data)
	hosted := prepareJinaMessages("https://api.jina.ai/v1", data)
	if len(hosted) != 1 || hosted[0].Role != "user" || !reflect.DeepEqual(hosted[0].Content, []map[string]any{{"type": "text", "text": "alpha\n\nbeta"}, image}) {
		t.Fatal("lost multimodal prompt", hosted)
	}
	proxy, _ := json.Marshal(prepareJinaMessages("https://api.jina.ai.private.invalid/v1", data))
	if string(encoded) != string(proxy) {
		t.Fatal("mutated private history")
	}
}
