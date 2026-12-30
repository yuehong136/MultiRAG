package agenticrag

import (
	"context"
	"errors"
	"slices"
	"strings"
	"sync"
	"testing"
)

func samplePassage(kb, q string) Passage {
	return Passage{0, "tenant", kb, "doc", "same", q, map[string]any{"content_with_weight": q}}
}
func TestOrchestrateMissingOnly(t *testing.T) {
	var mu sync.Mutex
	var calls, events []string
	second := make(chan struct{})
	var plans, checks int
	result, err := Research(t.Context(), Request{Depth: 4, Question: "original", Query: "expanded", History: []string{"private"},
		Progress: func(s string) error { events = append(events, s); return nil },
		Web: func(_ context.Context, q string) ([]Passage, error) {
			if q != "original" {
				t.Error(q)
			}
			return nil, nil
		},
		Complete: func(_ context.Context, sys, data string) (string, error) {
			switch {
			case strings.HasPrefix(sys, "Classify"):
				return `{"requires_decomposition":true}`, nil
			case strings.HasPrefix(sys, "Plan"):
				plans++
				if plans == 1 {
					return `{"claims":[{"query":"A"},{"query":"B"}]}`, nil
				}
				if !strings.Contains(data, `"missing":["B"]`) {
					t.Error(data)
				}
				return `{"claims":[{"question":"B","query":"C"}]}`, nil
			default:
				checks++
				if checks == 1 {
					return `{"supported":[0],"evidence":[0]}`, nil
				}
				return `{"supported":[0,1],"evidence":[0,2]}`, nil
			}
		},
		Lookup: func(ctx context.Context, c Claim) ([]Passage, error) {
			mu.Lock()
			calls = append(calls, c.Query)
			mu.Unlock()
			switch c.Query {
			case "expanded":
				return nil, nil
			case "A":
				select {
				case <-second:
				case <-ctx.Done():
					return nil, ctx.Err()
				}
			case "B":
				close(second)
			}
			row := samplePassage(c.Query, c.Query)
			return []Passage{row, row, {}}, nil
		},
	})
	if err != nil || result.Status != Sufficient || result.Rounds != 2 || plans != 2 || checks != 2 || len(calls) != 4 || calls[0] != "expanded" || calls[3] != "C" || len(result.Passages) != 3 || result.Passages[0].Text != "A" || result.Passages[1].Text != "B" || !strings.Contains(events[len(events)-1], "Composing") {
		t.Fatal(result, err, calls, events)
	}
}
func TestResearchCacheAndParallelFailure(t *testing.T) {
	mode, _ := ModeFor(4)
	r := run{mode: mode, cache: map[string][]Passage{}, index: map[sourceKey]int{}}
	bad := errors.New("provider")
	gate := make(chan struct{})
	r.Lookup = func(ctx context.Context, c Claim) ([]Passage, error) {
		if c.Query == "B" {
			<-gate
			return nil, bad
		}
		close(gate)
		<-ctx.Done()
		return nil, ctx.Err()
	}
	if err := r.gather(t.Context(), []Claim{{Query: "A"}, {Query: "B"}}); !errors.Is(err, bad) || len(r.cache) != 0 {
		t.Fatal(err, r.cache)
	}
	var calls []string
	r.Lookup = func(ctx context.Context, c Claim) ([]Passage, error) {
		calls = append(calls, c.Query)
		return []Passage{samplePassage(c.Query, c.Query)}, nil
	}
	for i := 0; i < 2; i++ {
		if err := r.gather(t.Context(), []Claim{{Query: "A"}, {Query: " a "}}); err != nil {
			t.Fatal(err)
		}
	}
	if !slices.Equal(calls, []string{"A"}) || len(r.Passages) != 1 {
		t.Fatal(calls, r.Passages)
	}
}
