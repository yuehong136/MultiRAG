package canvas

import (
	"context"
	"encoding/json"
	"fmt"
	"testing"
	"time"

	"github.com/cloudwego/eino/compose"
	"multirag/internal/agent/runtime"
)

func TestCollectGroupedMembers_UsesParentMetadata(t *testing.T) {
	c := &Canvas{
		Components: map[string]CanvasComponent{
			"Parallel:IterateList":    {Obj: CanvasComponentObj{ComponentName: "Parallel"}},
			"IterationItem:IterStart": {Obj: CanvasComponentObj{ComponentName: "IterationItem"}},
			"StringTransform:FmtItem": {Obj: CanvasComponentObj{ComponentName: "StringTransform"}},
			"Message:IterDone":        {Obj: CanvasComponentObj{ComponentName: "Message"}},
		},
		NodeParents: map[string]string{
			"IterationItem:IterStart": "Parallel:IterateList",
			"StringTransform:FmtItem": "Parallel:IterateList",
		},
	}

	got := collectGroupedMembers(c, "Parallel:IterateList")
	if !got["IterationItem:IterStart"] {
		t.Fatalf("IterationItem child missing from grouped members: %v", got)
	}
	if !got["StringTransform:FmtItem"] {
		t.Fatalf("FmtItem child missing from grouped members: %v", got)
	}
	if got["Message:IterDone"] {
		t.Fatalf("outer follower should not be part of grouped members: %v", got)
	}
}

func TestBuildParallelExpansion_PrefersGroupedMembersOverDescendants(t *testing.T) {
	c := &Canvas{
		Components: map[string]CanvasComponent{
			"Parallel:IterateList": {
				Obj: CanvasComponentObj{
					ComponentName: "Parallel",
					Params: map[string]any{
						"items_ref": "sys.items",
						"outputs": map[string]any{
							"lines": map[string]any{
								"ref": "StringTransform:FmtItem@result",
							},
						},
					},
				},
				Downstream: []string{"Message:IterDone"},
			},
			"IterationItem:IterStart": {
				Obj:        CanvasComponentObj{ComponentName: "IterationItem", Params: map[string]any{}},
				Downstream: []string{"StringTransform:FmtItem"},
				Upstream:   []string{"Parallel:IterateList"},
			},
			"StringTransform:FmtItem": {
				Obj: CanvasComponentObj{
					ComponentName: "StringTransform",
					Params: map[string]any{
						"method":     "merge",
						"script":     "{item}",
						"delimiters": []any{"|"},
					},
				},
				Upstream: []string{"IterationItem:IterStart"},
			},
			"Message:IterDone": {
				Obj:      CanvasComponentObj{ComponentName: "Message", Params: map[string]any{"content": []any{"done"}}},
				Upstream: []string{"Parallel:IterateList"},
			},
		},
		NodeParents: map[string]string{
			"IterationItem:IterStart": "Parallel:IterateList",
			"StringTransform:FmtItem": "Parallel:IterateList",
		},
	}

	exp, err := buildParallelExpansion(context.Background(), c, "Parallel:IterateList")
	if err != nil {
		t.Fatalf("buildParallelExpansion: %v", err)
	}
	if !exp.Members["IterationItem:IterStart"] || !exp.Members["StringTransform:FmtItem"] {
		t.Fatalf("expected grouped children in expansion members, got %v", exp.Members)
	}
	if exp.Members["Message:IterDone"] {
		t.Fatalf("outer follower should stay outside the parallel subgraph, got %v", exp.Members)
	}
	if exp.ItemsRef != "sys.items" {
		t.Fatalf("ItemsRef = %q, want sys.items", exp.ItemsRef)
	}
	if exp.OutputRefs["lines"] != "StringTransform:FmtItem@result" {
		t.Fatalf("lines output ref = %q, want StringTransform:FmtItem@result", exp.OutputRefs["lines"])
	}
}

// Both items must reach the barrier before either can exit. Recompiling against
// the same checkpoint on every resume exercises the server's fresh-run boundary.
func TestParallelCanvasConcurrentInterrupts(t *testing.T) {
	graph := &Canvas{Components: map[string]CanvasComponent{
		"p":    {Obj: CanvasComponentObj{ComponentName: "Parallel", Params: map[string]any{"items_ref": "env.items", "max_concurrency": json.Number("2"), "outputs": map[string]any{"answers": map[string]any{"ref": "wait@user_input"}, "items": map[string]any{"ref": "seed@v"}}}}, Downstream: []string{"done"}},
		"seed": {Obj: CanvasComponentObj{ComponentName: "ItemBarrier"}, Downstream: []string{"wait"}},
		"wait": {Obj: CanvasComponentObj{ComponentName: "UserFillUp"}, Upstream: []string{"seed"}},
		"done": {Obj: CanvasComponentObj{ComponentName: "Message", Params: map[string]any{"text": "{{p@items.0}} {{p@answers.0}} / {{p@items.1}} {{p@answers.1}}"}}, Upstream: []string{"p"}},
	}, NodeParents: map[string]string{"wait": "p", "seed": "p"}}
	called := make(chan string, 4)
	release := make(chan struct{})
	old := runtime.DefaultFactory()
	runtime.SetDefaultFactory(nil)
	runtime.SetDefaultFactory(func(name string, params map[string]any) (runtime.Component, error) {
		if name != "ItemBarrier" {
			return old(name, params)
		}
		return componentFunc(func(ctx context.Context, in map[string]any) (map[string]any, error) {
			state, _, err := GetStateFromContext[*CanvasState](ctx)
			if err != nil {
				return nil, err
			}
			item, err := state.GetVar("item")
			if err != nil {
				return nil, err
			}
			called <- fmt.Sprint(item)
			select {
			case <-release:
				return map[string]any{"v": item}, nil
			case <-ctx.Done():
				return nil, ctx.Err()
			}
		}), nil
	})
	t.Cleanup(func() { runtime.SetDefaultFactory(nil); runtime.SetDefaultFactory(old) })
	store := &memoryCheckpoints{entries: map[string][]byte{}}
	ctx, cancel := context.WithTimeout(t.Context(), 8*time.Second)
	defer cancel()
	run := func(id string, data string) RunResult {
		state := NewCanvasState("concurrent", "task")
		state.SetEnv("items", []any{"left", "right"})
		invocation := WithState(ctx, state)
		compiled, err := Compile(invocation, graph, WithCheckPointStore(store))
		if err != nil {
			return RunResult{Status: "failed", Data: map[string]any{"compile_error": err.Error()}}
		}
		if id != "" {
			invocation = compose.ResumeWithData(invocation, id, data)
		}
		return Run(invocation, compiled, graph, state, "concurrent", nil)
	}
	done := make(chan RunResult, 1)
	go func() { done <- run("", "") }()
	got := map[string]bool{}
	for range 2 {
		select {
		case item := <-called:
			got[item] = true
		case result := <-done:
			t.Fatalf("before barrier: %v", result)
		case <-ctx.Done():
			t.Fatalf("barrier saw %v", got)
		}
	}
	close(release)
	if !got["left"] || !got["right"] {
		t.Fatal(got)
	}
	result := <-done
	for remaining := 2; remaining > 0; remaining-- {
		if result.Status != "waiting" || len(result.InterruptIDs) != remaining {
			t.Fatalf("pending=%d result=%v", remaining, result)
		}
		spec := result.Data["input_spec"].(map[string]any)
		result = run(result.InterruptIDs[0], fmt.Sprint(spec["item_index"]))
	}
	if len(called) != 0 || result.Status != "succeeded" || len(result.Messages) != 1 || result.Messages[0]["content"] != "left 0 / right 1" {
		t.Fatalf("replayed=%d result=%v", len(called), result)
	}
}

func TestParallelCanvasNestedGroups(t *testing.T) {
	graph := &Canvas{Components: map[string]CanvasComponent{
		"outer": {Obj: CanvasComponentObj{ComponentName: "Parallel", Params: map[string]any{"items_ref": "env.batches", "max_concurrency": 2, "outputs": map[string]any{"rows": map[string]any{"ref": "inner@cells"}}}}, Downstream: []string{"done"}},
		"inner": {Obj: CanvasComponentObj{ComponentName: "Parallel", Params: map[string]any{"items_ref": "item", "max_concurrency": 2, "outputs": map[string]any{"cells": map[string]any{"ref": "leaf@content"}}}}},
		"leaf":  {Obj: CanvasComponentObj{ComponentName: "Message", Params: map[string]any{"text": "{{item}}"}}},
		"done":  {Obj: CanvasComponentObj{ComponentName: "Message", Params: map[string]any{"text": "{{outer@rows.0.1}} / {{outer@rows.1.0}}"}}, Upstream: []string{"outer"}},
	}, NodeParents: map[string]string{"inner": "outer", "leaf": "inner"}}
	state := NewCanvasState("nested", "task")
	state.SetEnv("batches", []any{[]any{"a", "b"}, []any{"c", "d"}})
	ctx := WithState(t.Context(), state)
	compiled, err := Compile(ctx, graph, WithCheckPointStore(&memoryCheckpoints{entries: map[string][]byte{}}))
	if err != nil {
		t.Fatal(err)
	}
	result := Run(ctx, compiled, graph, state, "nested", nil)
	if result.Status != "succeeded" || len(result.Messages) != 1 || result.Messages[0]["content"] != "b / c" {
		t.Fatalf("nested output: %#v", result)
	}
}
