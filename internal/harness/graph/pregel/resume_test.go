package pregel

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"sync/atomic"
	"testing"

	"multirag/internal/harness/graph/channels"
	"multirag/internal/harness/graph/checkpoint"
	"multirag/internal/harness/graph/constants"
	"multirag/internal/harness/graph/graph"
	"multirag/internal/harness/graph/interrupt"
	"multirag/internal/harness/graph/types"
)

type failingSaver struct {
	*checkpoint.MemorySaver
	err error
}

func (s failingSaver) Get(context.Context, map[string]any) (map[string]any, error) { return nil, s.err }

func TestCheckpointInputOnceAndReadFailure(t *testing.T) {
	g := graph.NewStateGraph(map[string]any{"sum": 0})
	g.AddChannel("sum", channels.NewBinaryOperatorAggregate(0, channels.IntAdd))
	var calls atomic.Int32
	g.AddNode("write", func(ctx context.Context, state any) (any, error) {
		calls.Add(1)
		return map[string]any{"sum": 1}, nil
	})
	g.AddEdge(constants.Start, "write")
	g.AddEdge("write", constants.End)
	bad := errors.New("checkpoint read failed")
	engine := NewEngine(g, WithCheckpointer(failingSaver{checkpoint.NewMemorySaver(), bad}), WithConfig(&types.RunnableConfig{ThreadID: "input-once"}))
	out, err := engine.RunSync(t.Context(), map[string]any{"sum": 5})
	if err != nil || out.(map[string]any)["sum"] != 6 {
		t.Fatalf("input applied incorrectly: %v %v", out, err)
	}
	if _, err := engine.RunSync(t.Context(), nil); !errors.Is(err, bad) || calls.Load() != 1 {
		t.Fatalf("read error=%v executions=%d", err, calls.Load())
	}
}

func TestBeforeAfterAndNextRouting(t *testing.T) {
	g := graph.NewStateGraph(map[string]any{"_next": nil, "a": "", "b": ""})
	var a, b, sw, wrong atomic.Int32
	g.AddNode("switch", func(_ context.Context, _ any) (any, error) {
		sw.Add(1)
		return map[string]any{"_next": []string{"invalid", "a", "b", "a"}}, nil
	})
	for _, name := range []string{"a", "b", "wrong"} {
		g.AddNode(name, func(_ context.Context, _ any) (any, error) {
			map[string]*atomic.Int32{"a": &a, "b": &b, "wrong": &wrong}[name].Add(1)
			return map[string]any{name: "ran"}, nil
		})
		g.AddEdge(name, constants.End)
	}
	g.AddNode("select", func(context.Context, any) (any, error) { return nil, nil })
	g.AddConditionalEdges("select", func(context.Context, any) (any, error) { return "switch", nil }, map[string]string{"switch": "switch", "a": "a", "b": "b", "wrong": "wrong"})
	g.AddEdge(constants.Start, "select")
	g.AddEdge("select", "wrong")
	cg, err := g.Compile(graph.WithCheckpointer(checkpoint.NewMemorySaver()), graph.WithInterruptsAfter("switch"), graph.WithInterrupts("b"))
	if err != nil {
		t.Fatal(err)
	}
	cfg := &types.RunnableConfig{ThreadID: "next", Durability: types.DurabilityAsync}
	if _, err := cg.Invoke(t.Context(), map[string]any{}, cfg); !interrupt.IsInterrupt(err) {
		t.Fatalf("after: %v", err)
	}
	if _, err := cg.Invoke(t.Context(), nil, cfg); !interrupt.IsInterrupt(err) {
		t.Fatalf("before: %v", err)
	}
	if sw.Load() != 1 || a.Load() != 0 || b.Load() != 0 {
		t.Fatal("before approval effects")
	}
	out, err := cg.Invoke(t.Context(), nil, cfg)
	if err != nil || a.Load() != 1 || b.Load() != 1 || sw.Load() != 1 || wrong.Load() != 0 {
		t.Fatalf("resume: %v %v counts %d %d %d %d", out, err, a.Load(), b.Load(), sw.Load(), wrong.Load())
	}
}

func TestEngineRetryPrecedenceAndInterrupt(t *testing.T) {
	for _, tc := range []struct {
		name               string
		nodeAttempts, want int
		pause              bool
	}{{"engine", 0, 2, false}, {"node", 3, 3, false}, {"interrupt", 3, 1, true}} {
		t.Run(tc.name, func(t *testing.T) {
			g := graph.NewStateGraph(map[string]any{})
			var calls atomic.Int32
			bad := errors.New("failed")
			n := g.AddNode("try", func(ctx context.Context, _ any) (any, error) {
				calls.Add(1)
				if tc.pause {
					return interrupt.Interrupt(ctx, "review")
				}
				return nil, bad
			})
			if tc.nodeAttempts > 0 {
				n.RetryPolicy = &types.RetryPolicy{MaxAttempts: tc.nodeAttempts}
			}
			g.AddEdge(constants.Start, "try")
			g.AddEdge("try", constants.End)
			engine := NewEngine(g, WithRetryPolicy(&types.RetryPolicy{MaxAttempts: 2}))
			_, err := engine.RunSync(t.Context(), map[string]any{})
			if int(calls.Load()) != tc.want || tc.pause != interrupt.IsInterrupt(err) || !tc.pause && !errors.Is(err, bad) {
				t.Fatalf("attempts=%d, err=%v", calls.Load(), err)
			}
		})
	}
}

func TestCompiledGraphStreamDelivery(t *testing.T) {
	g := graph.NewStateGraph(map[string]any{"value": 0})
	prev := constants.Start
	for i := range 140 {
		name := fmt.Sprint(i)
		g.AddNode(name, func(context.Context, any) (any, error) { return map[string]any{"value": i}, nil })
		g.AddEdge(prev, name)
		prev = name
	}
	g.AddEdge(prev, constants.End)
	cg, err := g.Compile(graph.WithRecursionLimit(150))
	if err != nil {
		t.Fatal(err)
	}
	out, errs := cg.Stream(t.Context(), map[string]any{}, types.StreamModeDebug)
	var events []StreamEventType
	for raw := range out {
		events = append(events, raw.(*StreamEvent).Type)
	}
	if err := <-errs; err != nil {
		t.Fatal(err)
	}
	want := []StreamEventType{EventTypeCheckpoint, EventTypeTaskStart, EventTypeTaskEnd, EventTypeUpdate, EventTypeValues}
	if len(events) != 702 || !slices.Equal(events[:5], want) || events[len(events)-1] != EventTypeFinal {
		t.Fatalf("stream lost or reordered events: %d %v", len(events), events)
	}
}

func TestWrongCheckpointDoesNotRestart(t *testing.T) {
	saver := checkpoint.NewMemorySaver()
	var calls int
	g := graph.NewStateGraph(map[string]any{"value": ""})
	g.AddNode("write", func(_ context.Context, input any) (any, error) { calls++; return input, nil })
	g.AddEdge(constants.Start, "write")
	g.AddEdge("write", constants.End)
	cg, err := g.Compile(graph.WithCheckpointer(saver))
	if err != nil {
		t.Fatal(err)
	}
	cfg := &types.RunnableConfig{ThreadID: "same"}
	if _, err := cg.Invoke(t.Context(), map[string]any{"value": "first"}, cfg); err != nil {
		t.Fatal(err)
	}
	cfg.Configurable = map[string]any{constants.ConfigKeyCheckpointID: "absent"}
	if _, err := cg.Invoke(t.Context(), nil, cfg); err == nil || calls != 1 {
		t.Fatalf("missing id: %v calls=%d", err, calls)
	}
	if _, err := cg.Invoke(t.Context(), nil, &types.RunnableConfig{ThreadID: "different"}); err == nil || calls != 1 {
		t.Fatalf("wrong thread: %v calls=%d", err, calls)
	}
}

type rejectedWrite struct {
	*checkpoint.MemorySaver
	cause    error
	attempts int
}

func (s *rejectedWrite) Put(ctx context.Context, config, snapshot map[string]any) error {
	s.attempts++
	return s.cause
}

func TestInterruptAfterDoesNotMaskFailure(t *testing.T) {
	for _, failure := range []string{"node", "checkpoint", "cancellation"} {
		t.Run(failure, func(t *testing.T) {
			cause := errors.New(failure)
			saver := &rejectedWrite{MemorySaver: checkpoint.NewMemorySaver(), cause: cause}
			var calls atomic.Int32
			g := graph.NewStateGraph(map[string]any{"effect": false})
			g.AddNode("commit", func(_ context.Context, state any) (any, error) {
				calls.Add(1)
				switch failure {
				case "node":
					return nil, cause
				case "cancellation":
					return nil, context.Canceled
				default:
					return map[string]any{"effect": true}, nil
				}
			}).RetryPolicy = &types.RetryPolicy{MaxAttempts: 1}
			g.AddEdge(constants.Start, "commit")
			g.AddEdge("commit", constants.End)
			cg, err := g.Compile(graph.WithCheckpointer(saver), graph.WithInterruptsAfter("commit"))
			if err != nil {
				t.Fatal(err)
			}
			cfg := &types.RunnableConfig{ThreadID: failure, Durability: types.DurabilityExit}
			_, err = cg.Invoke(t.Context(), map[string]any{"effect": false}, cfg)
			want, puts := cause, 0
			if failure == "cancellation" {
				want = context.Canceled
			}
			if failure == "checkpoint" {
				puts = 1
			}
			if !errors.Is(err, want) || interrupt.IsInterrupt(err) || saver.attempts != puts || calls.Load() != 1 {
				t.Fatalf("err=%v writes=%d calls=%d", err, saver.attempts, calls.Load())
			}
			// An absent checkpoint must not convert a failed operation into a retry.
			if _, err := cg.Invoke(t.Context(), nil, cfg); err == nil || interrupt.IsInterrupt(err) || calls.Load() != 1 {
				t.Fatalf("resume after failure: err=%v calls=%d", err, calls.Load())
			}
		})
	}
}
