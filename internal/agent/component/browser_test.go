package component

import (
	"context"
	"errors"
	"io"
	"net/http"
	"strings"
	"testing"

	"gorm.io/gorm"
	"multirag/internal/agent/runtime"
)

type browserExtractFunc func(context.Context, RunExtractRequest) (string, error)

func (f browserExtractFunc) RunExtract(ctx context.Context, r RunExtractRequest) (string, error) {
	return f(ctx, r)
}
func (browserExtractFunc) RunTask(context.Context, RunTaskRequest) (string, error) {
	return "", errors.New("unexpected multi-step task on Canvas Browser")
}

func browserTestContext(t *testing.T) context.Context {
	state := runtime.NewCanvasState("run", "canvas")
	state.SetSys("query", "title")
	state.SetSys("user_id", "different-actor")
	return WithBrowserModelResolver(runtime.WithState(t.Context(), state), func(_ context.Context, _ *gorm.DB, id string) (BrowserModel, error) {
		if id != "42" {
			return BrowserModel{}, errors.New("model unavailable")
		}
		return BrowserModel{TenantID: "authorized", ModelName: "fixture", APIKey: "fixture-key", BaseURL: "http://fixture.invalid/v1"}, nil
	})
}
func TestBrowser_RegisteredExtraction(t *testing.T) {
	old := getDefaultStagehandInvoker()
	t.Cleanup(func() { SetDefaultStagehandInvoker(old) })
	SetDefaultStagehandInvoker(browserExtractFunc(func(_ context.Context, req RunExtractRequest) (string, error) {
		if req.Instruction != "extract title" || req.TenantID != "authorized" || req.ModelName != "fixture" || req.Schema["type"] != "string" || req.PageText != "fixed page" {
			t.Fatalf("incorrect extract request")
		}
		return `"fixed answer"`, nil
	}))
	node, err := New("Browser", map[string]any{"model_id": "42", "prompt": "extract {sys.query}", "url": "https://page.invalid", "persist_session": true})
	if err != nil {
		t.Fatal(err)
	}
	if node.(interface{ GetInputForm() map[string]any }).GetInputForm()["prompts"].(map[string]any)["type"] != "paragraph" {
		t.Fatal("Browser should accept multiline instructions")
	}
	ctx := context.WithValue(browserTestContext(t), httpExecutorKey{}, httpExecutor(func(context.Context, string, string, string, string, map[string]string) (*http.Response, error) {
		return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader("fixed page"))}, nil
	}))
	ch, err := node.Stream(ctx, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	out := <-ch
	if out["content"] != "fixed answer" || out["status"] != 200 || len(out["downloaded_files"].([]map[string]any)) != 0 {
		t.Fatal(out)
	}
	if _, more := <-ch; more {
		t.Fatal("multiple results")
	}
	debug, err := New("Browser", map[string]any{"model_id": "42", "prompts": "configured"})
	if err != nil {
		t.Fatal(err)
	}
	out, err = debug.Invoke(ctx, nil, map[string]any{"prompts": "extract {sys.query}", "upload_sources": "https://upload.invalid/source.txt"})
	if err != nil || out["url"] != "https://upload.invalid/source.txt" || out["prompt"] != "extract {sys.query}" || out["content"] != "fixed answer" {
		t.Fatal(out, err)
	}
}
func TestBrowser_PermissionAndErrors(t *testing.T) {
	old := getDefaultStagehandInvoker()
	t.Cleanup(func() { SetDefaultStagehandInvoker(old) })
	fail := errors.New("test extract failed")
	SetDefaultStagehandInvoker(browserExtractFunc(func(context.Context, RunExtractRequest) (string, error) { return "", fail }))
	node, err := NewBrowserComponent(map[string]any{"llm_id": "42", "prompts": "read title"})
	if err != nil {
		t.Fatal(err)
	}
	ctx := browserTestContext(t)
	if _, err = node.Invoke(ctx, nil, nil); !errors.Is(err, fail) {
		t.Fatal(err)
	}
	for _, in := range []map[string]any{{"base_url": "untrusted"}, {"url": "http://127.0.0.1/"}, {"upload_sources": "http://127.0.0.1/"}, {"upload_sources": "relative-path"}} {
		if result, err := node.Invoke(ctx, nil, in); err == nil || errors.Is(err, fail) || result != nil {
			t.Fatal(result, err)
		}
	}
	if _, err = node.Invoke(runtime.WithState(t.Context(), runtime.NewCanvasState("run", "canvas")), nil, nil); err == nil {
		t.Fatal("missing resolver accepted")
	}
	for _, bad := range []map[string]any{{}, {"prompts": "x", "api_key": "untrusted"}, {"prompts": "x", "max_steps": -1}, {"prompts": "x", "timeout": -1}} {
		if _, err := NewBrowserComponent(bad); err == nil {
			t.Fatal("invalid params accepted")
		}
	}
}
