package component

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"

	"github.com/cloudwego/eino/components/model"
	"gorm.io/gorm"

	"multirag/internal/agent/runtime"
	"multirag/internal/entity/models"
)

func TestBeOutputPreservesValue(t *testing.T) {
	for _, v := range []any{"answer", nil, 42} {
		if got, ok := BeOutput(v)["content"]; !ok || got != v {
			t.Errorf("content=%v present=%v; want %v", got, ok, v)
		}
	}
}

func TestLLMUploadAndReasoningProviderRequest(t *testing.T) {
	type payload struct {
		Messages []models.Message
		Options  map[string]bool `json:"chat_template_kwargs"`
	}
	calls := make(chan payload, 8)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body payload
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
			http.Error(w, "bad request", 400)
			return
		}
		calls <- body
		fmt.Fprint(w, `{"choices":[{"message":{"content":"answer"}}]}`)
	}))
	defer server.Close()
	driver, err := models.NewModelFactory().CreateModelDriver("vllm", map[string]string{"default": server.URL}, models.URLSuffix{Chat: "chat/completions"})
	if err != nil {
		t.Fatal(err)
	}
	name, key := "fixture", "test"
	provider := models.NewEinoChatModel(models.NewChatModel(driver, &name, &models.APIConfig{APIKey: &key}), nil)
	state := runtime.NewCanvasState("run", "task")
	image := "data:image/png;base64,QUJD"
	files := []any{"first {sys.query}", image, nil, map[string]any{"id": "ignore"}, "second", image}
	state.SetSys("query", "review")
	state.SetSys("files", files)
	ctx := WithModelResolver(runtime.WithState(t.Context(), state), func(_ context.Context, _ *gorm.DB, id string) (model.ToolCallingChatModel, error) {
		if id != name {
			return nil, errors.New("unknown model")
		}
		return provider, nil
	})
	for _, tc := range []struct {
		node, mode, template string
		want                 map[string]bool
	}{
		{"LLM", "enabled", "{sys.query}", map[string]bool{"enable_thinking": true}},
		{"LLM", "disabled", "{sys.query}: {{sys.files}}", map[string]bool{"enable_thinking": false}},
		{"LLM", "unknown", "{sys.query}", nil},
		{"Agent", "disabled", "{sys.query}", map[string]bool{"enable_thinking": false}},
	} {
		t.Run(tc.node+tc.mode, func(t *testing.T) {
			params := map[string]any{"model_id": name, "user_prompt": tc.template, "thinking": tc.mode, "cite": false}
			if tc.node == "LLM" {
				params["visual_files"] = []string{image}
			}
			node, err := New(tc.node, params)
			if err != nil {
				t.Fatal(err)
			}
			result, err := node.Invoke(ctx, nil, nil)
			if err != nil || result["content"] != "answer" {
				t.Fatalf("result=%v error=%v", result, err)
			}
			if len(calls) != 1 {
				t.Fatalf("got %d provider calls", len(calls))
			}
			body := <-calls
			if !reflect.DeepEqual(body.Options, tc.want) || len(body.Messages) != 1 {
				t.Fatalf("invalid request %+v", body)
			}
			parts, err := models.ContentParts(body.Messages[0].Content)
			if err != nil || len(parts) != 2 {
				t.Fatalf("parts=%v err=%v", parts, err)
			}
			text, _ := parts[0]["text"].(string)
			if !strings.HasPrefix(text, "review") || strings.Count(text, "first {sys.query}") != 1 || strings.Count(text, "second") != 1 || strings.Contains(text, "base64,") || strings.Contains(text, "ignore") {
				t.Fatalf("prompt %q", text)
			}
			if strings.Contains(tc.template, "sys.files") != strings.HasPrefix(text, "review: [first") {
				t.Fatalf("explicit placement lost: %q", text)
			}
			if parts[1]["image_url"].(map[string]any)["url"] != image || !reflect.DeepEqual(state.GetSys("files"), files) {
				t.Fatal("image lost or shared uploads changed")
			}
		})
	}
	for _, bad := range []string{"https://example.invalid/test", "data:image/png;base64,%%%%"} {
		_, err := provider.Generate(ctx, toEinoMessages(buildMessagesWithImages("", "", []string{bad})))
		if err == nil || len(calls) > 0 {
			t.Fatal("invalid image reached the provider")
		}
	}
}

func TestLLMStructuredRetryRetainsThinking(t *testing.T) {
	attempts := 0
	ctx := WithChatInvoker(t.Context(), invocationFunc(func(_ context.Context, req ChatInvokeRequest) (*ChatInvokeResponse, error) {
		attempts++
		if req.Thinking != "disabled" {
			return nil, fmt.Errorf("lost reasoning mode on attempt %d", attempts)
		}
		if attempts == 1 {
			return &ChatInvokeResponse{Content: "invalid"}, nil
		}
		return &ChatInvokeResponse{Content: "<think>private</think>\n```json\n" + `{"answer":true}` + "\n```"}, nil
	}))
	node := NewLLMComponent(LLMParam{ModelID: "fixture", UserPrompt: "review", OutputStructure: map[string]any{"answer": "boolean"}})
	if out, err := node.Invoke(ctx, nil, map[string]any{"thinking": "disabled"}); err != nil || attempts != 2 || out["content"] != `{"answer":true}` {
		t.Fatalf("attempts=%d err=%v", attempts, err)
	}
}
