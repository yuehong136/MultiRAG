package component

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"multirag/internal/agent/runtime"
)

func TestKeenableSearchCanvas(t *testing.T) {
	params := map[string]any{"query": "{sys.query}", "site": "example.org", "mode": "realtime", "use_server_key": true, "top_n": json.Number("1")}
	t.Setenv("KEENABLE_API_KEY", "")
	if _, err := New("KeenableSearch", params); err == nil {
		t.Fatal("requested server key silently missing")
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		if json.NewDecoder(r.Body).Decode(&body) != nil || body["query"] != "搜索" || body["site"] != "example.org" || body["mode"] != "realtime" || body["api_key"] != nil || r.Header.Get("X-API-Key") != "fixture" || r.URL.Path != "/v1/search" {
			t.Error("invalid request")
		}
		_, _ = w.Write([]byte(`{"results":[{"title":"first","url":"https://example.org","snippet":"one\ntwo"},{"title":"second"}]}`))
	}))
	defer srv.Close()
	t.Setenv("KEENABLE_API_URL", srv.URL)
	t.Setenv("KEENABLE_API_KEY", "fixture")
	node, err := New("KeenableSearch", params)
	if err != nil {
		t.Fatal(err)
	}
	state := runtime.NewCanvasState("run", "canvas")
	state.SetSys("query", "搜索")
	out, err := node.Invoke(runtime.WithState(t.Context(), state), map[string]any{"api_key": "override", "top_n": 20})
	if err != nil {
		t.Fatal(err)
	}
	content := out["formalized_content"].(string)
	if !strings.Contains(content, "one two") || strings.Contains(content, "second") || len(out["json"].([]any)) != 1 {
		t.Fatal(out)
	}
}
