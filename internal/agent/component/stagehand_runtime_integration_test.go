//go:build integration

package component

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// Exercise the actual SEA server and Chromium. The only model endpoint is a
// loopback fixture which answers if Chromium's page marker reached the prompt.
func TestStagehandRuntime_LocalExtraction(t *testing.T) {
	if os.Getenv("STAGEHAND_SERVER_BINARY") == "" {
		t.Skip("local Stagehand server binary is required")
	}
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
	ctx := WithBrowserModelResolver(browserTestContext(t), func(context.Context, string) (BrowserModel, error) {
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
	out, err := node.Invoke(ctx, nil)
	if err != nil {
		t.Fatalf("extraction: %v; local model requests %d", err, calls.Load())
	}
	if out["content"] != marker || calls.Load() == 0 {
		t.Fatalf("page readback %v; model calls %d", out, calls.Load())
	}
}
