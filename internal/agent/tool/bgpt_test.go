package tool

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"
	"testing"
)

func TestBGPTRegistryAndTransport(t *testing.T) {
	instance, err := BuildByName("BGPT", map[string]any{"top_n": 1, "days_back": 42, "api_key": "fixture-secret"})
	if err != nil {
		t.Fatal(err)
	}
	b := instance.(*BGPTTool)
	calls := 0
	b.helper.WithClient(&http.Client{Transport: toolRoundTripFunc(func(req *http.Request) (*http.Response, error) {
		calls++
		var body map[string]any
		if req.Method != "POST" || req.URL.String() != bgptEndpoint || json.NewDecoder(req.Body).Decode(&body) != nil || body["query"] != "test" || body["num_results"] != float64(1) || body["days_back"] != float64(42) || body["api_key"] != "fixture-secret" {
			t.Fatal("unexpected BGPT request")
		}
		response := `{"results":[{"title":"a","authors":["b"],"year":2026,"results_and_conclusions":"c"},{"title":"extra"}]}`
		if calls > 1 {
			response = `{"error":"fixture-secret"}`
		}
		return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(response))}, nil
	})})
	out, err := b.InvokableRun(t.Context(), `{"query":" test "}`)
	if err != nil || !strings.Contains(out, `"year":"2026"`) || !strings.Contains(out, `"results":"c"`) || strings.Contains(out, "extra") {
		t.Fatal(out, err)
	}
	out, err = b.InvokableRun(t.Context(), `{"query":"test"}`)
	if err == nil || strings.Contains(out+err.Error(), "fixture-secret") {
		t.Fatal("provider failure not redacted")
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err = b.InvokableRun(ctx, `{"query":"test"}`); !errors.Is(err, context.Canceled) || calls != 2 {
		t.Fatal(calls, err)
	}
	if _, err = BuildByName("BGPT", map[string]any{"top_n": 0}); err == nil {
		t.Fatal("invalid top_n accepted")
	}
}
