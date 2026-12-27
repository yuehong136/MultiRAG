package canvas

import (
	"context"
	"sync/atomic"
	"testing"
	"time"

	"multirag/internal/agent/runtime"
)

func TestRun_ParallelDAGSiblingsJoin(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	started := make(chan string, 2)
	finished := make(chan struct{})
	var joins atomic.Int32
	factory := runtime.DefaultFactory()
	runtime.SetDefaultFactory(nil)
	runtime.SetDefaultFactory(func(name string, params map[string]any) (runtime.Component, error) {
		switch name {
		case "ReceiptSibling":
			label := params["label"].(string)
			return componentFunc(func(ctx context.Context, _ map[string]any) (map[string]any, error) {
				started <- label
				select {
				case <-finished:
					return map[string]any{"value": label}, nil
				case <-ctx.Done():
					return nil, ctx.Err()
				}
			}), nil
		case "Message":
			message, err := factory(name, params)
			if err != nil {
				return nil, err
			}
			return componentFunc(func(ctx context.Context, input map[string]any) (map[string]any, error) {
				joins.Add(1)
				return message.Invoke(ctx, nil, input)
			}), nil
		default:
			return factory(name, params)
		}
	})
	t.Cleanup(func() { runtime.SetDefaultFactory(nil); runtime.SetDefaultFactory(factory) })

	graph := &Canvas{Components: map[string]CanvasComponent{
		"begin": {Obj: CanvasComponentObj{ComponentName: "Begin"}, Downstream: []string{"left", "right"}},
		"left":  {Obj: CanvasComponentObj{ComponentName: "ReceiptSibling", Params: map[string]any{"label": "L"}}, Upstream: []string{"begin"}, Downstream: []string{"join"}},
		"right": {Obj: CanvasComponentObj{ComponentName: "ReceiptSibling", Params: map[string]any{"label": "R"}}, Upstream: []string{"begin"}, Downstream: []string{"join"}},
		"join":  {Obj: CanvasComponentObj{ComponentName: "Message", Params: map[string]any{"text": "{{left@value}} + {{right@value}}"}}, Upstream: []string{"left", "right"}},
	}}
	compiled, err := Compile(ctx, graph, WithCheckPointStore(&memoryCheckpoints{entries: map[string][]byte{}}))
	if err != nil {
		t.Fatal(err)
	}
	state := NewCanvasState("parallel-dag", "task")
	done := make(chan RunResult, 1)
	go func() { done <- Run(WithState(ctx, state), compiled, graph, state, "parallel-dag", map[string]any{}) }()
	seen := map[string]bool{}
	for range 2 {
		select {
		case label := <-started:
			seen[label] = true
		case result := <-done:
			t.Fatalf("run ended before both siblings entered the barrier: %v", result)
		case <-ctx.Done():
			<-done
			t.Fatalf("only these siblings reached the barrier: %v", seen)
		}
	}
	joinedEarly := joins.Load()
	close(finished)
	result := <-done
	if !seen["L"] || !seen["R"] || joinedEarly != 0 || joins.Load() != 1 ||
		result.Status != "succeeded" || len(result.Messages) != 1 || result.Messages[0]["content"] != "L + R" {
		t.Fatalf("siblings=%v joins_before_release=%d total_joins=%d result=%v", seen, joinedEarly, joins.Load(), result)
	}
	t.Log("both siblings entered before either was released; Message joined exactly once with both outputs")
}
