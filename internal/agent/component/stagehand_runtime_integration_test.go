//go:build integration

package component

import (
	"multirag/internal/common"

	"context"
	"encoding/json"
	"errors"
	"fmt"
	"gorm.io/gorm"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/browserbase/stagehand-go/v3/option"
)

func requireStagehandServer(t *testing.T) {
	t.Helper()
	if common.GetEnv(common.EnvStagehandServerBinary) != "" {
		return
	}
	if os.Getenv("REQUIRE_SERVICES") == "1" {
		t.Fatal("STAGEHAND_SERVER_BINARY is required")
	}
	t.Skip("set STAGEHAND_SERVER_BINARY to exercise local Chromium")
}

// Exercise the actual SEA server and Chromium. The only model endpoint is a
// loopback fixture which answers if Chromium's page marker reached the prompt.
func TestStagehandRuntime_LocalExtraction(t *testing.T) {
	requireStagehandServer(t)
	const marker = "catalog-entry-2748"
	var calls atomic.Int32
	model := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		data, err := io.ReadAll(r.Body)
		if err != nil || r.Header.Get("Authorization") != "Bearer fixture-key" {
			http.Error(w, "invalid model request", 400)
			return
		}
		if !strings.Contains(string(data), marker) {
			t.Errorf("page marker missing from %s model request (%d bytes)", r.URL.Path, len(data))
			http.Error(w, "no page", 400)
			return
		}
		calls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path != "/v1/responses" {
			t.Errorf("unexpected model path %s", r.URL.Path)
			http.NotFound(w, r)
			return
		}
		var body struct {
			Text struct {
				Format struct {
					Schema map[string]any `json:"schema"`
				} `json:"format"`
			} `json:"text"`
		}
		if err := json.Unmarshal(data, &body); err != nil {
			http.Error(w, "invalid request", 400)
			return
		}
		props, _ := body.Text.Format.Schema["properties"].(map[string]any)
		reply := fmt.Sprintf(`{"value":%q}`, marker)
		if _, ok := props["completed"]; ok {
			reply = `{"progress":"read one catalog entry","completed":true}`
		}
		if len(props) == 0 {
			t.Errorf("missing extraction schema")
			http.Error(w, "no schema", 400)
			return
		}
		json.NewEncoder(w).Encode(map[string]any{"id": "resp_fixture", "object": "response", "created_at": 1, "model": "gpt-4o", "status": "completed", "output": []any{map[string]any{"id": "msg_fixture", "type": "message", "role": "assistant", "status": "completed", "content": []any{map[string]any{"type": "output_text", "text": reply, "annotations": []any{}}}}}, "usage": map[string]int{"input_tokens": 10, "output_tokens": 4, "total_tokens": 14}})
	}))
	defer model.Close()
	page := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { fmt.Fprint(w, marker) }))
	defer page.Close()
	rt := newStagehandRuntime(time.Minute, 1, time.Minute)
	defer rt.Close()
	old := getDefaultStagehandInvoker()
	SetDefaultStagehandInvoker(rt)
	defer SetDefaultStagehandInvoker(old)
	ctx := WithBrowserModelResolver(browserTestContext(t), func(context.Context, *gorm.DB, string) (BrowserModel, error) {
		return BrowserModel{TenantID: "fixture-tenant", ModelName: "gpt-4o", APIKey: "fixture-key", BaseURL: model.URL + "/v1"}, nil
	})
	ctx = context.WithValue(ctx, httpExecutorKey{}, httpExecutor(func(ctx context.Context, method, target, body, typ string, headers map[string]string) (*http.Response, error) {
		if target != page.URL {
			return nil, fmt.Errorf("unexpected page")
		}
		req, err := http.NewRequestWithContext(ctx, method, target, nil)
		if err != nil {
			return nil, err
		}
		return page.Client().Do(req)
	}))
	node, err := New("Browser", map[string]any{"llm_id": "42", "prompts": "Return the catalog entry on the page.", "url": page.URL})
	if err != nil {
		t.Fatal(err)
	}
	out, err := node.Invoke(ctx, nil, nil)
	if err != nil {
		t.Fatalf("extraction: %v; local model requests %d", err, calls.Load())
	}
	if out["content"] != marker || calls.Load() == 0 {
		t.Fatalf("page readback %v; model calls %d", out, calls.Load())
	}
}

// The model has exactly two navigation choices, both fixed local fixture
// pages. It can report completion only after Chromium has requested both.
func TestStagehandRuntime_LocalMultiStep(t *testing.T) {
	requireStagehandServer(t)
	var pageHits [2]atomic.Int32
	page := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/catalog":
			pageHits[0].Add(1)
			fmt.Fprint(w, "<h1>Local catalog</h1>")
		case "/receipt":
			pageHits[1].Add(1)
			fmt.Fprint(w, "<h1>Local receipt</h1>")
		default:
			http.NotFound(w, r)
		}
	}))
	defer page.Close()
	const receipt = "Read the local catalog and receipt."
	ctx, stop := context.WithTimeout(t.Context(), 30*time.Second)
	defer stop()
	cancelCtx, cancelTask := context.WithCancel(ctx)
	defer cancelTask()
	cancelEntered := make(chan struct{})
	signalEntered := sync.OnceFunc(func() { close(cancelEntered) })
	const cancelInstruction = "Wait for the fixture cancellation signal."
	var modelCalls atomic.Int32
	model := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Model string
			Input json.RawMessage
			Tools []struct{ Name string }
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil || r.Header.Get("Authorization") != "Bearer fixture-key" || body.Model != "gpt-4o" {
			http.Error(w, "invalid model request", 400)
			return
		}
		if strings.Contains(string(body.Input), cancelInstruction) {
			signalEntered()
			select {
			case <-r.Context().Done():
			case <-cancelCtx.Done():
			}
			http.Error(w, "fixture cancelled", http.StatusBadRequest)
			return
		}
		n := modelCalls.Add(1)
		toolName := "goto"
		var args map[string]any
		switch {
		case n == 1:
			cancelTask()
			args = map[string]any{"url": page.URL + "/catalog"}
		case n == 2 && pageHits[0].Load() == 1:
			args = map[string]any{"url": page.URL + "/receipt"}
		case n == 3 && pageHits[1].Load() == 1:
			toolName = "done"
			args = map[string]any{"reasoning": receipt, "taskComplete": true}
		default:
			t.Errorf("unexpected model step %d, page visits %d/%d", n, pageHits[0].Load(), pageHits[1].Load())
			http.Error(w, "invalid sequence", 400)
			return
		}
		if r.URL.Path != "/v1/responses" {
			t.Errorf("unexpected model path %s", r.URL.Path)
			http.NotFound(w, r)
			return
		}
		found := false
		for _, tool := range body.Tools {
			if tool.Name == toolName {
				found = true
				break
			}
		}
		if !found {
			t.Errorf("step %d missing tool %s", n, toolName)
			http.Error(w, "missing tool", 400)
			return
		}
		encoded, err := json.Marshal(args)
		if err != nil {
			t.Error(err)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		reply := map[string]any{
			"id": fmt.Sprintf("resp_%d", n), "object": "response", "created_at": 1, "model": "gpt-4o", "status": "completed",
			"output": []any{map[string]any{
				"id": fmt.Sprintf("fc_%d", n), "call_id": fmt.Sprintf("call_%d", n), "type": "function_call",
				"name": toolName, "arguments": string(encoded), "status": "completed",
			}},
			"usage": map[string]int{"input_tokens": 10, "output_tokens": 4, "total_tokens": 14},
		}
		if err := json.NewEncoder(w).Encode(reply); err != nil {
			t.Error(err)
		}
	}))
	defer model.Close()
	rt := newStagehandRuntime(time.Minute, 1, time.Minute)
	defer rt.Close()
	var starts atomic.Int32
	var ended sync.Map
	rt.start = func(ctx context.Context, binding BrowserModel) (*stagehandClientEntry, error) {
		starts.Add(1)
		e, err := startStagehandClient(ctx, binding)
		if err != nil {
			return nil, err
		}
		e.sessions.Options = append(e.sessions.Options, option.WithMiddleware(func(r *http.Request, next option.MiddlewareNext) (*http.Response, error) {
			resp, err := next(r)
			if strings.HasSuffix(r.URL.Path, "/end") && err == nil && resp.StatusCode == http.StatusOK {
				if _, duplicate := ended.LoadOrStore(r.URL.Path, true); duplicate {
					t.Error("duplicate session end")
				}
			}
			return resp, err
		}))
		return e, nil
	}
	req := RunTaskRequest{TenantID: "fixture", ModelName: "openai/gpt-4o", APIKey: "fixture-key", BaseURL: model.URL + "/v1", MaxSteps: 2, Instruction: cancelInstruction}
	cancelled := make(chan error, 1)
	go func(req RunTaskRequest) { _, err := rt.RunTask(cancelCtx, req); cancelled <- err }(req)
	select {
	case <-cancelEntered:
	case <-ctx.Done():
		t.Fatal("cancel fixture did not reach the model")
	case err := <-cancelled:
		t.Fatalf("cancel fixture ended before reaching model: %v", err)
	}
	other := req
	other.TenantID = "other"
	if _, err := rt.RunTask(ctx, other); err == nil || !strings.Contains(err.Error(), "capacity") {
		t.Fatalf("occupied client capacity allowed another tenant: %v", err)
	}
	req.Instruction = "Visit the local catalog, then the receipt, and finish."
	out, err := rt.RunTask(ctx, req)
	select {
	case err := <-cancelled:
		if !errors.Is(err, context.Canceled) {
			t.Fatalf("cancelled session: %v", err)
		}
	case <-ctx.Done():
		t.Fatal("cancelled session did not finish")
	}
	ends := 0
	ended.Range(func(_, _ any) bool { ends++; return true })
	if starts.Load() != 1 || ends != 2 {
		t.Fatalf("client starts %d, distinct session ends %d", starts.Load(), ends)
	}
	t.Logf("one shared client, %d distinct sessions ended, cancelled peer returned context.Canceled", ends)
	if err != nil || out != receipt || modelCalls.Load() != 3 || pageHits[0].Load() != 1 || pageHits[1].Load() != 1 {
		t.Fatalf("message=%q err=%v steps=%d page visits=%d/%d", out, err, modelCalls.Load(), pageHits[0].Load(), pageHits[1].Load())
	}
	t.Logf("budget=2, model calls including completion=%d, catalog visits=%d, receipt visits=%d, result=%q", modelCalls.Load(), pageHits[0].Load(), pageHits[1].Load(), out)
}
