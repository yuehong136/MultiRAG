package agenticrag

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"
)

func TestAgenticDepthAndRouting(t *testing.T) {
	for i, d := range []struct{ n, r, p, s, tools int }{{1, 1, 1, 30, 1}, {3, 3, 1, 60, 1}, {4, 3, 2, 100, 3}, {6, 4, 3, 150, 7}} {
		m, err := ModeFor(i + 1)
		if err != nil || m.Claims != d.n || m.Cycles != d.r || m.Parallel != d.p || m.Timeout != time.Duration(d.s)*time.Second || len(m.Tools) != d.tools {
			t.Fatal(m, err)
		}
	}
	for depth := 1; depth <= 4; depth++ {
		mode, err := ModeFor(depth)
		runner := run{mode: mode}
		method := runner.defaultClaim(route{Hint: "wiki"}).Method
		if err != nil || (depth == 4 && method != Wiki) || (depth < 4 && method != Hybrid) {
			t.Fatalf("wiki routing depth %d: %q %v", depth, method, err)
		}
	}
	for _, n := range []int{-1, 0, 5} {
		if _, err := ModeFor(n); err == nil {
			t.Fatal(n)
		}
	}
	mode, _ := ModeFor(2)
	r := run{mode: mode, Request: Request{Depth: 2, Question: "main", Query: "base", History: []string{"previous"}}}
	for _, bad := range []string{"", "{}{}", `{"requires_decomposition":"1"}`, strings.Repeat("x", 40000), `{"suggests_compilation":"invented"}`} {
		r.Complete = func(_ context.Context, _, data string) (string, error) {
			if !strings.Contains(data, "previous") {
				t.Fatal(data)
			}
			return bad, nil
		}
		kind, err := r.route(t.Context())
		if err != nil || kind != (route{Kind: "factual"}) {
			t.Fatal(kind, err)
		}
	}
	r.Complete = func(_ context.Context, sys, data string) (string, error) {
		if strings.HasPrefix(sys, "Classify") {
			return "<think>private</think>\x60\x60\x60json\n" + `{"question_type":"comparative","requires_decomposition":true,"suggests_compilation":"graph"}` + "\n\x60\x60\x60", nil
		}
		if !strings.Contains(data, "previous") || !strings.Contains(data, "seed") {
			t.Error(data)
		}
		return `{"claims":[null,{"query":false},{"query":"   "},{"query":"` + strings.Repeat("q", 1025) + `"},{"query":"A","tool":"unregistered"},{"query":" a "},{"query":"b","tool":"ontology_navigate"},{"question":"c"},{"query":"d"}]}`, nil
	}
	r.Passages = []Passage{{Text: "seed"}}
	kind, err := r.route(t.Context())
	if err != nil || kind != (route{"comparative", true, "graph"}) {
		t.Fatal(kind, err)
	}
	claims, err := r.plan(t.Context(), kind, nil)
	if err != nil || len(claims) != 3 || claims[0].Query != "A" || claims[1].Method != Hybrid || claims[2].Question != "c" {
		t.Fatal(claims, err)
	}
	denied := errors.New("provider")
	r.Complete = func(context.Context, string, string) (string, error) { return "", denied }
	if _, err = r.route(t.Context()); !errors.Is(err, denied) {
		t.Fatal(err)
	}
	if _, err = r.plan(t.Context(), kind, nil); !errors.Is(err, denied) {
		t.Fatal(err)
	}
}
