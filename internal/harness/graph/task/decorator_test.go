package task

import (
	"context"
	"errors"
	"slices"
	"testing"
	"time"

	"multirag/internal/harness/graph/constants"
	"multirag/internal/harness/graph/graph"
	"multirag/internal/harness/graph/pregel"
	"multirag/internal/harness/graph/types"
)

func TestTaskDecorator(t *testing.T) {
	ctx := context.Background()

	// Test basic task decorator
	fn := func(ctx context.Context, input interface{}) (interface{}, error) {
		return input.(int) + 1, nil
	}

	decorated := Task(fn, WithName("test-task"))
	result, err := decorated(ctx, 5)
	if err != nil {
		t.Errorf("unexpected error: %v", err)
	}
	if result != 6 {
		t.Errorf("expected 6, got %v", result)
	}
}

func TestTaskDecoratorWithRetry(t *testing.T) {
	ctx := context.Background()

	callCount := 0
	fn := func(ctx context.Context, input interface{}) (interface{}, error) {
		callCount++
		if callCount < 3 {
			return nil, errors.New("temporary error")
		}
		return "success", nil
	}

	policy := &types.RetryPolicy{
		MaxAttempts:     3,
		InitialInterval: 1 * time.Millisecond,
		BackoffFactor:   1.0,
		MaxInterval:     10 * time.Millisecond,
		Jitter:          false,
		RetryOn:         func(err error) bool { return true },
	}

	decorated := Task(fn, WithRetryPolicy(policy))
	result, err := decorated(ctx, nil)
	if err != nil {
		t.Errorf("unexpected error: %v", err)
	}
	if result != "success" {
		t.Errorf("expected 'success', got %v", result)
	}
	if callCount != 3 {
		t.Errorf("expected 3 calls, got %d", callCount)
	}
}

func TestTaskDecoratorWithRetryExhausted(t *testing.T) {
	ctx := context.Background()

	callCount := 0
	fn := func(ctx context.Context, input interface{}) (interface{}, error) {
		callCount++
		return nil, errors.New("persistent error")
	}

	policy := &types.RetryPolicy{
		MaxAttempts:     2,
		InitialInterval: 1 * time.Millisecond,
		BackoffFactor:   1.0,
		MaxInterval:     10 * time.Millisecond,
		Jitter:          false,
		RetryOn:         func(err error) bool { return true },
	}

	decorated := Task(fn, WithRetryPolicy(policy))
	_, err := decorated(ctx, nil)
	if err == nil {
		t.Error("expected error after retry exhausted")
	}
	if callCount != 2 {
		t.Errorf("expected 2 calls, got %d", callCount)
	}
}

func TestTaskDecoratorWithNonRetryableError(t *testing.T) {
	ctx := context.Background()

	callCount := 0
	fn := func(ctx context.Context, input interface{}) (interface{}, error) {
		callCount++
		return nil, errors.New("non-retryable error")
	}

	policy := &types.RetryPolicy{
		MaxAttempts:     3,
		InitialInterval: 1 * time.Millisecond,
		BackoffFactor:   1.0,
		MaxInterval:     10 * time.Millisecond,
		Jitter:          false,
		RetryOn:         func(err error) bool { return false }, // Never retry
	}

	decorated := Task(fn, WithRetryPolicy(policy))
	_, err := decorated(ctx, nil)
	if err == nil {
		t.Error("expected error")
	}
	if callCount != 1 {
		t.Errorf("expected 1 call (no retries), got %d", callCount)
	}
}

func TestNamed(t *testing.T) {
	ctx := context.Background()

	fn := func(ctx context.Context, input interface{}) (interface{}, error) {
		return input, nil
	}

	decorated := Named("my-task", fn)
	result, err := decorated(ctx, "test")
	if err != nil {
		t.Errorf("unexpected error: %v", err)
	}
	if result != "test" {
		t.Errorf("expected 'test', got %v", result)
	}
}

func TestRetryable(t *testing.T) {
	ctx := context.Background()

	callCount := 0
	fn := func(ctx context.Context, input interface{}) (interface{}, error) {
		callCount++
		if callCount < 2 {
			return nil, errors.New("temporary error")
		}
		return "success", nil
	}

	decorated := Retryable(fn, 3, 1.0)
	result, err := decorated(ctx, nil)
	if err != nil {
		t.Errorf("unexpected error: %v", err)
	}
	if result != "success" {
		t.Errorf("expected 'success', got %v", result)
	}
}

func TestWithTimeout(t *testing.T) {
	ctx := context.Background()

	fn := func(ctx context.Context, input interface{}) (interface{}, error) {
		select {
		case <-time.After(500 * time.Millisecond):
			return "done", nil
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}

	timeoutFn := WithTimeout(fn, 50*time.Millisecond)
	_, err := timeoutFn(ctx, nil)
	if err == nil {
		t.Error("expected timeout error")
	}
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Errorf("expected DeadlineExceeded, got %v", err)
	}
}

func TestWithTimeoutSuccess(t *testing.T) {
	ctx := context.Background()

	fn := func(ctx context.Context, input interface{}) (interface{}, error) {
		return "done", nil
	}

	timeoutFn := WithTimeout(fn, 100*time.Millisecond)
	result, err := timeoutFn(ctx, nil)
	if err != nil {
		t.Errorf("unexpected error: %v", err)
	}
	if result != "done" {
		t.Errorf("expected 'done', got %v", result)
	}
}

func TestCompose(t *testing.T) {
	ctx := context.Background()

	fn := func(ctx context.Context, input interface{}) (interface{}, error) {
		return input.(int) + 1, nil
	}

	// Create decorators that double and triple the input
	double := func(f types.NodeFunc) types.NodeFunc {
		return func(ctx context.Context, input interface{}) (interface{}, error) {
			result, err := f(ctx, input)
			if err != nil {
				return nil, err
			}
			return result.(int) * 2, nil
		}
	}

	addTen := func(f types.NodeFunc) types.NodeFunc {
		return func(ctx context.Context, input interface{}) (interface{}, error) {
			result, err := f(ctx, input)
			if err != nil {
				return nil, err
			}
			return result.(int) + 10, nil
		}
	}

	// Compose applies decorators from last to first: double wraps fn, then addTen wraps double.
	// Execution order: base (0+1=1) → double (×2=2) → addTen (+10=12)
	composed := Compose(addTen, double)(fn)
	// (0 + 1) * 2 + 10 = 12
	result, err := composed(ctx, 0)
	if err != nil {
		t.Errorf("unexpected error: %v", err)
	}
	if result != 12 {
		t.Errorf("expected 12, got %v", result)
	}
}

func TestTaskContext(t *testing.T) {
	start := time.Unix(100, 0)
	tc := &TaskContext{
		Name:    "test",
		ID:      "123",
		Input:   "input",
		Output:  "output",
		Attempt: 1,
		Start:   start,
		End:     start.Add(10 * time.Millisecond),
	}

	if got := tc.Duration(); got != 10*time.Millisecond {
		t.Errorf("Duration()=%v, want 10ms", got)
	}
}

func TestEntrypoint(t *testing.T) {
	ctx := context.Background()

	fn := func(ctx context.Context, input interface{}) (interface{}, error) {
		return "initialized", nil
	}

	entry := NewEntrypoint("start", fn, map[string]interface{}{"key": "value"})
	if entry.Name() != "start" {
		t.Errorf("expected 'start', got %s", entry.Name())
	}

	result, err := entry.Execute(ctx, nil)
	if err != nil {
		t.Errorf("unexpected error: %v", err)
	}
	if result != "initialized" {
		t.Errorf("expected 'initialized', got %v", result)
	}
}

// streamGraph compiles to itself and streams whatever its channels hold.
type streamGraph struct {
	types.StateGraph
	run compiledStream
}

func (g streamGraph) Compile(...interface{}) (types.CompiledGraph, error) { return g.run, nil }

type compiledStream struct {
	types.CompiledGraph
	outCh chan interface{}
	errCh chan error
}

func (c compiledStream) Stream(context.Context, interface{}, types.StreamMode, ...*types.RunnableConfig) (<-chan interface{}, <-chan error) {
	return c.outCh, c.errCh
}

func TestEntrypointStreamForwardsEventsThenError(t *testing.T) {
	failure := errors.New("node failed")
	for name, tc := range map[string]struct {
		events []interface{}
		err    error
		want   []interface{}
	}{
		"events":           {events: []interface{}{1, 2, 3}, want: []interface{}{1, 2, 3}},
		"events and error": {events: []interface{}{1, 2, 3}, err: failure, want: []interface{}{1, 2, 3, failure}},
		"error":            {err: failure, want: []interface{}{failure}},
	} {
		t.Run(name, func(t *testing.T) {
			// Both channels are settled before the first read, as after a fast run.
			run := compiledStream{outCh: make(chan interface{}, len(tc.events)), errCh: make(chan error, 1)}
			for _, event := range tc.events {
				run.outCh <- event
			}
			close(run.outCh)
			if tc.err != nil {
				run.errCh <- tc.err
			}
			close(run.errCh)

			ch, err := NewEntrypointWithOptions("start", nil, nil, WithEntrypointGraph(streamGraph{run: run})).
				Stream(t.Context(), nil, nil, types.StreamModeValues)
			if err != nil {
				t.Fatalf("Stream: %v", err)
			}
			var got []interface{}
			for v := range ch {
				got = append(got, v)
			}
			if !slices.Equal(got, tc.want) {
				t.Errorf("got %v, want %v", got, tc.want)
			}
		})
	}
}

func TestEntrypointStreamStopsOnCancel(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	run := compiledStream{outCh: make(chan interface{}), errCh: make(chan error)}
	ch, err := NewEntrypointWithOptions("start", nil, nil, WithEntrypointGraph(streamGraph{run: run})).
		Stream(ctx, nil, nil, types.StreamModeValues)
	if err != nil {
		t.Fatalf("Stream: %v", err)
	}
	cancel()
	select {
	case v, ok := <-ch:
		if ok {
			t.Errorf("got %v after cancel, want a closed channel", v)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("stream stayed open after cancel")
	}
}

func TestEntrypointStreamsWholeRun(t *testing.T) {
	step := func(value string) types.NodeFunc {
		return func(context.Context, interface{}) (interface{}, error) {
			return map[string]interface{}{"value": value}, nil
		}
	}
	sg := graph.NewStateGraph(map[string]interface{}{"value": ""})
	sg.AddNode("n1", step("n1_done"))
	sg.AddNode("n2", step("n2_done"))
	for _, edge := range [][2]string{{constants.Start, "n1"}, {"n1", "n2"}, {"n2", constants.End}} {
		if err := sg.AddEdge(edge[0], edge[1]); err != nil {
			t.Fatalf("AddEdge: %v", err)
		}
	}

	ch, err := NewEntrypointWithOptions("start", nil, nil, WithEntrypointGraph(sg)).
		Stream(t.Context(), map[string]interface{}{"value": ""}, nil, types.StreamModeValues)
	if err != nil {
		t.Fatalf("Stream: %v", err)
	}
	var last interface{}
	events := 0
	for v := range ch {
		last = v
		events++
	}
	if event, ok := last.(*pregel.StreamEvent); !ok || event.Type != pregel.EventTypeFinal {
		t.Errorf("last of %d events is %v, want the final event", events, last)
	}
}
