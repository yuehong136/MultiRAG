package models

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"testing"
)

func TestOllamaListModels(t *testing.T) {
	for _, tc := range []struct {
		name    string
		body    string
		status  int
		want    []string
		wantErr bool
	}{
		{name: "mixed", body: `{"models":[{"name":" qwen3:latest ","model":"ignored"},{"model":" phi3:mini "},{"name":" ","model":" fallback "},{},{"name":" ","model":"\t"},null]}`, want: []string{"qwen3:latest", "phi3:mini", "fallback"}},
		{name: "empty", body: `{"models":[]}`, want: []string{}},
		{name: "blank only", body: `{"models":[{},{"name":" "}]}`, want: []string{}},
		{name: "missing models", body: `{}`, wantErr: true},
		{name: "null models", body: `{"models":null}`, wantErr: true},
		{name: "malformed model", body: `{"models":[{"model":42}]}`, wantErr: true},
		{name: "duplicate normalized name", body: `{"models":[{"name":" model "},{"model":"model"}]}`, wantErr: true},
		{name: "provider error", body: `{"models":[],"error":"unavailable"}`, wantErr: true},
		{name: "HTTP error", status: http.StatusInternalServerError, body: "unavailable", wantErr: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				body, err := io.ReadAll(r.Body)
				if err != nil || len(body) != 0 || r.Method != http.MethodGet || r.URL.Path != "/api/tags" {
					t.Errorf("expected empty GET /api/tags, got %s %s body %q, error %v", r.Method, r.URL.Path, body, err)
				}
				if tc.status != 0 {
					w.WriteHeader(tc.status)
				}
				fmt.Fprint(w, tc.body)
			}))
			defer server.Close()
			driver := NewOllamaModel(map[string]string{"default": server.URL + "/"}, URLSuffix{Models: "api/tags"})
			got, err := discoveredModelNames(driver.ListModels(t.Context(), nil))
			if (err != nil) != tc.wantErr || !reflect.DeepEqual(got, tc.want) {
				t.Fatalf("names = %#v, error = %v, want %#v, error = %t", got, err, tc.want, tc.wantErr)
			}
		})
	}
	driver := NewOllamaModel(nil, URLSuffix{Models: "api/tags"})
	if _, err := driver.ListModels(t.Context(), nil); err == nil {
		t.Fatal("missing base URL accepted")
	}
}

func TestOllamaChatDiscoveryAndStreaming(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/api/tags" {
			if r.Method != "GET" || r.ContentLength > 0 {
				t.Error("invalid discovery")
			}
			fmt.Fprint(w, `{"models":[{"name":"qwen3:latest"}]}`)
			return
		}
		if r.URL.Path != "/api/chat" {
			t.Errorf("wrong endpoint %s", r.URL.Path)
		}
		var body map[string]any
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
		messages := body["messages"].([]any)
		if len(messages) != 3 || messages[1].(map[string]any)["thinking"] != "previous thought" {
			t.Error("history lost")
		}
		last := messages[2].(map[string]any)
		if last["content"] != "first\nsecond" || len(last["images"].([]any)) != 1 || body["think"] != false || body["options"].(map[string]any)["temperature"] != float64(0) {
			t.Errorf("content/options %v", body)
		}
		if body["stream"] == true {
			fmt.Fprintln(w, `{"message":{"content":"answer","thinking":"reason"},"done":false}`)
			fmt.Fprintln(w, `{"done":true}`)
		} else {
			fmt.Fprint(w, `{"message":{"content":"answer","thinking":"reason"},"done":true}`)
		}
	}))
	defer server.Close()
	driver, err := NewModelFactory().CreateModelDriver("Ollama", map[string]string{"default": server.URL}, URLSuffix{Chat: "api/chat", Models: "api/tags"})
	if err != nil {
		t.Fatal(err)
	}
	messages := []Message{{Role: "system", Content: "rules"}, {Role: "assistant", Content: "previous", ReasoningContent: stringPtr("previous thought")}, {Role: "user", Content: []any{map[string]any{"type": "text", "text": "first"}, map[string]any{"type": "text", "text": "second"}, map[string]any{"type": "image_url", "image_url": map[string]any{"url": "data:image/png;base64,aGVsbG8="}}}}}
	off, zero := false, 0.0
	config := &ChatConfig{Thinking: &off, Temperature: &zero}
	answer, err := driver.ChatWithMessages(t.Context(), "qwen3:latest", messages, nil, config, nil)
	if err != nil || *answer.Answer != "answer" || *answer.ReasoningContent != "reason" {
		t.Fatal(answer, err)
	}
	var frames []string
	if err := driver.ChatStreamlyWithSender(t.Context(), "qwen3:latest", messages, nil, config, nil, func(c, r *string) error {
		if r != nil {
			frames = append(frames, *r)
		}
		if c != nil {
			frames = append(frames, *c)
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(frames, []string{"reason", "answer", "[DONE]"}) {
		t.Fatal(frames)
	}
	if names, err := discoveredModelNames(driver.ListModels(t.Context(), nil)); err != nil || !reflect.DeepEqual(names, []string{"qwen3:latest"}) {
		t.Fatal(names, err)
	}
	if err := driver.CheckConnection(t.Context(), nil); err != nil {
		t.Fatal(err)
	}
	name := "m"
	if _, err := embeddingVectorsForTest(driver.Embed(t.Context(), &name, []string{"q"}, nil, nil, nil)); err == nil {
		t.Fatal("unconfigured embedding endpoint succeeded")
	}
	if _, err := NewRerankModel(driver, &name, nil).Rerank(t.Context(), "q", []string{"d"}); err == nil {
		t.Fatal("rerank stub succeeded")
	}
}
func TestOllamaFailureContracts(t *testing.T) {
	for _, payload := range []string{`not-json`, `{"error":"private provider failure"}`, `{"done":true}`, `{"message":{"content":"partial"}}`} {
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, payload) }))
		driver := NewOllamaModel(map[string]string{"default": server.URL}, URLSuffix{Chat: "api/chat", Models: "api/tags"})
		history := []Message{{Role: "user", Content: "q"}}
		done := false
		if _, err := driver.ChatWithMessages(t.Context(), "m", history, nil, nil, nil); err == nil {
			t.Error("bad response accepted")
		}
		err := driver.ChatStreamlyWithSender(t.Context(), "m", history, nil, nil, nil, func(c, r *string) error {
			if c != nil && *c == "[DONE]" {
				done = true
			}
			return nil
		})
		if err == nil || done {
			t.Error("bad stream succeeded", err)
		}
		if _, err := discoveredModelNames(driver.ListModels(t.Context(), nil)); err == nil {
			t.Error("bad models accepted")
		}
		server.Close()
	}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		fmt.Fprint(w, `{"message":{"content":"answer"},"done":true}`)
	}))
	defer server.Close()
	driver := NewOllamaModel(map[string]string{"default": server.URL}, URLSuffix{Chat: "api/chat"})
	history := []Message{{Role: "user", Content: "q"}}
	want := errors.New("sender failed")
	if err := driver.ChatStreamlyWithSender(t.Context(), "m", history, nil, nil, nil, func(*string, *string) error { return want }); !errors.Is(err, want) {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := driver.ChatWithMessages(ctx, "m", history, &APIConfig{Context: ctx}, nil, nil); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if _, err := ollamaBody("m", multimodalFixture(), nil, false); err == nil {
		t.Fatal("remote image silently accepted")
	}
}
func TestMoonshotDefaultTemperature(t *testing.T) {
	for _, stream := range []bool{false, true} {
		for _, config := range []*ChatConfig{nil, {}} {
			body, err := moonshotChatBody("kimi", []Message{{Role: "user", Content: "q"}}, config, stream)
			if err != nil || body["temperature"] != nil {
				t.Fatal(body, err)
			}
		}
	}
	zero := 0.0
	body, err := moonshotChatBody("kimi", []Message{{Role: "user", Content: "q"}}, &ChatConfig{Temperature: &zero}, false)
	if err != nil || body["temperature"] != zero {
		t.Fatal(body, err)
	}
}
