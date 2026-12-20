package graph_test

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"sync"
	"sync/atomic"
	"testing"

	"multirag/internal/harness/graph/checkpoint"
	"multirag/internal/harness/graph/constants"
	graphErrors "multirag/internal/harness/graph/errors"
	"multirag/internal/harness/graph/graph"
	"multirag/internal/harness/graph/interrupt"
	_ "multirag/internal/harness/graph/pregel"
	"multirag/internal/harness/graph/types"
)

func compileMacro(t *testing.T, node types.NodeFunc, saver checkpoint.BaseCheckpointer) types.CompiledGraph {
	t.Helper()
	g := graph.NewStateGraph(map[string]any{"items": nil, "value": ""})
	g.AddNode("macro", node)
	g.AddEdge(constants.Start, "macro")
	g.AddEdge("macro", constants.End)
	cg, err := g.Compile(graph.WithCheckpointer(saver))
	if err != nil {
		t.Fatal(err)
	}
	return cg
}

func TestParallelRepeatedPause(t *testing.T) {
	for _, persistChild := range []bool{false, true} {
		t.Run(fmt.Sprint(persistChild), func(t *testing.T) {
			var mu sync.Mutex
			counts := make(map[string]int)
			child := graph.NewStateGraph(map[string]any{"item": "", "number": nil})
			for _, step := range []string{"start", "one", "two", "done"} {
				child.AddNode(step, func(_ context.Context, input any) (any, error) {
					item := input.(map[string]any)["item"].(string)
					mu.Lock()
					counts[item+step]++
					mu.Unlock()
					return input, nil
				})
			}
			child.AddEdge(constants.Start, "start")
			child.AddConditionalEdges("start", func(_ context.Context, v any) (any, error) {
				return v.(map[string]any)["item"], nil
			}, map[string]string{"a": "done", "b": "one", "c": "one"})
			child.AddConditionalEdges("one", func(_ context.Context, v any) (any, error) {
				return v.(map[string]any)["item"], nil
			}, map[string]string{"b": "done", "c": "two"})
			child.AddEdge("two", "done")
			child.AddEdge("done", constants.End)
			opts := []any{graph.WithInterrupts("one", "two")}
			saver := checkpoint.NewMemorySaver()
			if persistChild {
				opts = append(opts, graph.WithCheckpointer(saver))
			}
			sub, err := child.Compile(opts...)
			if err != nil {
				t.Fatal(err)
			}
			fn, err := graph.NewParallelNodeFunc("fan", sub, graph.WithParallelMaxConcurrency(2))
			if err != nil {
				t.Fatal(err)
			}
			parent := compileMacro(t, fn, saver)
			cfg := &types.RunnableConfig{ThreadID: "tenant:parallel"}
			var items []any
			for _, item := range []string{"a", "b", "c"} {
				items = append(items, map[string]any{"item": item, "number": json.Number("9007199254740993")})
			}
			var input any = map[string]any{"items": items}
			for round := 1; round <= 2; round++ {
				if _, err := parent.Invoke(t.Context(), input, cfg); !interrupt.IsInterrupt(err) {
					t.Fatalf("round %d: %v", round, err)
				}
				input = nil
				cp, err := saver.Get(t.Context(), map[string]any{constants.ConfigKeyThreadID: cfg.ThreadID})
				if err != nil || cp["__sub_state__"] == nil {
					t.Fatalf("missing persisted state: %v %v", cp, err)
				}
			}
			out, err := parent.Invoke(t.Context(), nil, cfg)
			if err != nil {
				t.Fatal(err)
			}
			results, ok := out.([]any)
			if !ok || len(results) != 3 {
				t.Fatalf("ordered results: %#v", out)
			}
			for i, item := range []string{"a", "b", "c"} {
				result := results[i].(map[string]any)
				if result["item"] != item || fmt.Sprint(result["number"]) != "9007199254740993" {
					t.Fatalf("result %d: %#v", i, result)
				}
			}
			mu.Lock()
			defer mu.Unlock()
			if len(counts) != 9 {
				t.Fatalf("steps: %v", counts)
			}
			for k, n := range counts {
				if n != 1 {
					t.Fatalf("replayed %s: %v", k, counts)
				}
			}
		})
	}
}

func TestLoopInterruptThreadsAndLimit(t *testing.T) {
	ctx := t.Context()
	saver := checkpoint.NewMemorySaver()
	child := graph.NewStateGraph(map[string]any{"value": ""})
	var writes atomic.Int32
	child.AddNode("append", func(ctx context.Context, v any) (any, error) {
		writes.Add(1)
		return map[string]any{"value": v.(map[string]any)["value"].(string) + "!"}, nil
	})
	child.AddEdge(constants.Start, "append")
	child.AddEdge("append", constants.End)
	sub, err := child.Compile(graph.WithCheckpointer(saver), graph.WithInterruptsAfter("append"))
	if err != nil {
		t.Fatal(err)
	}
	condition := func(_ context.Context, i int, prev, next any) (bool, error) {
		if prev.(map[string]any)["value"].(string)+"!" != next.(map[string]any)["value"] {
			return false, fmt.Errorf("wrong iteration %v -> %v", prev, next)
		}
		return i == 2, nil
	}
	fn, err := graph.NewLoopNodeFunc("review", sub, condition, graph.WithLoopMaxIterations(2), graph.WithLoopCheckpointIDPrefix("same"))
	if err != nil {
		t.Fatal(err)
	}
	parent := compileMacro(t, fn, saver)
	for round := 0; round <= 2; round++ {
		for _, id := range []string{"a", "b"} {
			var input any
			if round == 0 {
				input = map[string]any{"value": id}
			}
			out, err := parent.Invoke(ctx, input, &types.RunnableConfig{ThreadID: id})
			if round < 2 {
				if !interrupt.IsInterrupt(err) {
					t.Fatalf("round %d: %v", round, err)
				}
			} else if err != nil || out.(map[string]any)["value"] != id+"!!" {
				t.Fatalf("thread %s: %v %v", id, out, err)
			}
		}
	}
	if writes.Load() != 4 {
		t.Fatalf("expected 4 effects, got %d", writes.Load())
	}
	limit, _ := graph.NewLoopNodeFunc("limit", sub, condition, graph.WithLoopMaxIterations(0))
	if _, err := limit(ctx, nil); !errors.Is(err, graphErrors.ErrLoopMaxIterationsExceeded) || writes.Load() != 4 {
		t.Fatalf("limit: %v", err)
	}
	bad := context.WithValue(ctx, interrupt.SubGraphStateCtxKey, []byte("invalid"))
	if _, err := fn(bad, nil); !errors.Is(err, graphErrors.ErrLoopResumeStateInvalid) {
		t.Fatalf("invalid checkpoint: %v", err)
	}
}

func TestParallelFailureAndCancel(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	var seen []string
	bad := errors.New("stop")
	child := graph.NewStateGraph(map[string]any{"value": ""})
	child.AddNode("write", func(_ context.Context, state any) (any, error) {
		value := state.(map[string]any)["value"].(string)
		seen = append(seen, value)
		if value == "b" {
			return nil, bad
		}
		return state, nil
	}).RetryPolicy = &types.RetryPolicy{MaxAttempts: 1}
	child.AddEdge(constants.Start, "write")
	child.AddEdge("write", constants.End)
	sub, err := child.Compile()
	if err != nil {
		t.Fatal(err)
	}
	fn, err := graph.NewParallelNodeFunc("items", sub)
	if err != nil {
		t.Fatal(err)
	}
	parent := compileMacro(t, fn, checkpoint.NewMemorySaver())
	input := map[string]any{"items": []any{map[string]any{"value": "a"}, map[string]any{"value": "b"}, map[string]any{"value": "c"}}}
	if _, err := parent.Invoke(ctx, input); !errors.Is(err, graphErrors.ErrParallelItemFailed) || !errors.Is(err, bad) {
		t.Fatalf("failure: %v", err)
	}
	cancel()
	if _, err := fn(ctx, input); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancel: %v", err)
	}
	if !slices.Equal(seen, []string{"a", "b"}) {
		t.Fatalf("effects: %v", seen)
	}
}

func TestLoopNoReplayOnConditionError(t *testing.T) {
	child := graph.NewStateGraph(map[string]any{"value": ""})
	var writes int
	child.AddNode("write", func(_ context.Context, state any) (any, error) { writes++; return state, nil })
	child.AddEdge(constants.Start, "write")
	child.AddEdge("write", constants.End)
	sub, err := child.Compile()
	if err != nil {
		t.Fatal(err)
	}
	stop := errors.New("condition failed")
	fn, err := graph.NewLoopNodeFunc("loop", sub, func(context.Context, int, any, any) (bool, error) { return false, stop })
	if err != nil {
		t.Fatal(err)
	}
	parent := compileMacro(t, fn, checkpoint.NewMemorySaver())
	if _, err := parent.Invoke(t.Context(), map[string]any{"value": "start"}); !errors.Is(err, stop) || writes != 1 {
		t.Fatalf("condition: %v writes=%d", err, writes)
	}
}
