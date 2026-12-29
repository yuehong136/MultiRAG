package canvas

import (
	"context"
	"encoding/json"
	"math"
	"strings"
	"sync"
	"testing"

	"multirag/internal/agent/runtime"
)

func TestNodeEventsNonJSONData(t *testing.T) {
	cycle := map[string]any{}
	cycle["self"] = cycle
	for _, tc := range []struct {
		name                            string
		input, output                   any
		truncatedStart, truncatedFinish bool
	}{
		{"non-finite input", math.NaN(), true, true, true},
		{"non-finite output", 1, math.Inf(-1), false, true},
		{"cycle", nil, cycle, false, true},
		{"opaque", nil, complex(3, 4), false, true},
		{"deferred", nil, func() {}, false, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			id := "LLM:\"one\n"
			var events []string
			ctx := WithRunMeta(t.Context(), func(name string, data map[string]any) {
				events = append(events, name)
				wire, err := runtime.SafeJSONMarshal(data)
				if err != nil || !json.Valid(wire) || data["component_id"] != id || data["component_name"] != "LLM" || data["component_type"] != "LLM" {
					t.Fatalf("lost %s identity: %s %v", name, wire, err)
				}
				truncated := name == "node_started" && tc.truncatedStart || name == "node_finished" && tc.truncatedFinish
				if truncated && (len(data) != 3 || strings.Contains(string(wire), "private")) {
					t.Fatalf("unsafe fallback: %s", wire)
				}
				if !truncated && data["inputs"] == nil {
					t.Fatalf("missing valid input: %s", wire)
				}
				if tc.name == "deferred" && name == "node_finished" && !strings.Contains(string(wire), `"structured":null`) {
					t.Fatal(string(wire))
				}
			})
			out, err := withNodeEvents(id, "LLM", func(_ context.Context, _ map[string]any) (map[string]any, error) {
				return map[string]any{"structured": tc.output, "content": "answer"}, nil
			})(ctx, map[string]any{"limit": tc.input, "query": "private"})
			if err != nil || out["content"] != "answer" || strings.Join(events, ",") != "node_started,node_finished" {
				t.Fatalf("answer or ordering lost: %v %v", events, err)
			}
		})
	}
}

func TestLoopNodeEventIdentityOnNaN(t *testing.T) {
	cc, err := Compile(t.Context(), counterLoopDSL(1, 100, 2))
	if err != nil {
		t.Fatal(err)
	}
	ctx := WithState(t.Context(), NewCanvasState("run", "loop"))
	var mu sync.Mutex
	var calls []string
	ctx = WithRunMeta(ctx, func(name string, data map[string]any) {
		if data["component_id"] != "loop" {
			return
		}
		mu.Lock()
		defer mu.Unlock()
		calls = append(calls, name)
		raw, err := runtime.SafeJSONMarshal(data)
		if err != nil || !json.Valid(raw) || data["component_type"] != "Loop" || data["component_name"] != "Loop" || strings.Contains(string(raw), "private") {
			t.Errorf("unsafe loop event %s: %s %v", name, raw, err)
		}
	})
	// The workflow must still reject non-JSON iteration state. Only the two
	// diagnostic frames are recoverable.
	if _, err := cc.Workflow.Invoke(ctx, map[string]any{"bad": math.NaN(), "query": "private"}); err == nil || !strings.Contains(err.Error(), "unsupported value: NaN") {
		t.Fatalf("expected invalid loop state: %v", err)
	}
	mu.Lock()
	defer mu.Unlock()
	if strings.Join(calls, ",") != "node_started,node_finished" {
		t.Fatal(calls)
	}
}
