package core

import (
	"context"
	"errors"
	"sync/atomic"
	"testing"
	"time"

	"multirag/internal/harness/core/schema"
)

// Exercise the public flow wrapper too. Its cancel handle belongs to the
// workflow, while a child can already have acknowledged the request.
func TestWorkflowCancellationBoundaries(t *testing.T) {
	for _, mode := range []struct {
		name  string
		mode  workflowMode
		state any
	}{
		{"sequential", workflowModeSequential, &workflowState{}},
		{"loop", workflowModeLoop, &workflowLoopState{}},
		{"parallel", workflowModeParallel, &workflowParallelState{}},
	} {
		for _, entry := range []string{"Run", "Resume"} {
			for _, when := range []string{"before", "last", "handled", "done", "interrupt"} {
				t.Run(mode.name+"/"+entry+"/"+when, func(t *testing.T) {
					input := &AgentInput{Messages: []Message{schema.UserMessage("start")}}
					ctx := t.Context()
					opt, cancel := WithCancel()
					cc := getCommonOptions(nil, opt).cancelCtx
					var calls atomic.Int32
					request := func() {
						if _, ok := cancel(WithCancelMode(CancelAfterToolCalls)); !ok {
							t.Error("cancel request rejected")
						}
					}
					child := func(ctx context.Context, operation string, opts []RunOption) *AsyncIterator[*AgentEvent] {
						calls.Add(1)
						if operation != entry || getCancelContext(ctx) != cc || getCommonOptions(nil, opts...).cancelCtx != nil {
							t.Errorf("child %s: wrong operation or cancel ownership", operation)
						}
						it, gen := NewAsyncIteratorPair[*AgentEvent]()
						defer gen.Close()
						request()
						switch when {
						case "handled":
							err, ok := cc.createAndMarkHandled()
							if !ok {
								t.Error("child could not acknowledge cancellation")
							}
							gen.Send(&AgentEvent{Err: err})
						case "done":
							cc.markDone()
						case "interrupt":
							gen.Send(StatefulInterrupt(ctx, "pending input", "state"))
						}
						return it
					}
					agent := &dtTestAgent{
						name: "leaf",
						runFn: func(ctx context.Context, _ *AgentInput, opts ...RunOption) *AsyncIterator[*AgentEvent] {
							return child(ctx, "Run", opts)
						},
						resumeFn: func(ctx context.Context, info *ResumeInfo, opts ...RunOption) *AsyncIterator[*AgentEvent] {
							if info.InterruptInfo == nil || info.Data != "pending input" {
								t.Error("lost leaf resume information")
							}
							return child(ctx, "Resume", opts)
						},
					}
					wf, err := newWf(ctx, "workflow", "", []Agent{agent}, mode.mode, 1)
					if err != nil {
						t.Fatal(err)
					}
					if when == "before" {
						request()
					}
					var it *AsyncIterator[*AgentEvent]
					if entry == "Run" {
						it = wf.Run(ctx, input, opt)
					} else if when == "before" {
						it = wf.Resume(ctx, &ResumeInfo{WasInterrupted: true, InterruptState: mode.state}, opt)
					} else {
						leaf := &InterruptInfo{Data: "pending input"}
						data := &WorkflowInterruptInfo{OrigInput: input, SequentialInfo: leaf, ParallelInfo: map[int]*InterruptInfo{0: leaf}}
						it = wf.Resume(ctx, &ResumeInfo{WasInterrupted: true, InterruptState: mode.state, InterruptInfo: &InterruptInfo{Data: data}}, opt)
					}
					ev, ok := it.Next()
					var ce *CancelError
					if !ok || !errors.As(ev.Err, &ce) || ce.Info == nil || ce.Info.Mode != CancelAfterToolCalls || ce.interruptSignal != nil || ev.Action != nil {
						t.Fatalf("want terminal cancellation without checkpoint, got %+v", ev)
					}
					if extra, ok := it.Next(); ok {
						t.Fatalf("event after cancellation: %+v", extra)
					}
					if got := calls.Load(); (when == "before" && got != 0) || (when != "before" && got != 1) {
						t.Fatalf("unexpected child invocations: %d", got)
					}
					handle, again := cancel()
					var want error
					if when == "done" {
						want = ErrExecutionEnded
					}
					if again || !errors.Is(handle.Wait(), want) {
						t.Errorf("cancel handle did not resolve to %v", want)
					}
				})
			}
		}
	}
}

// Both branches have entered before cancellation. Only one can mark it
// handled, and their parent must deliver exactly one terminal error.
func TestWorkflowParallelCancelJoinedOnce(t *testing.T) {
	ctx, stop := context.WithTimeout(t.Context(), 5*time.Second)
	defer stop()
	opt, cancel := WithCancel()
	var started, handled atomic.Int32
	ready := make(chan struct{})
	run := func(ctx context.Context, _ *AgentInput, _ ...RunOption) *AsyncIterator[*AgentEvent] {
		if started.Add(1) == 2 {
			cancel()
			close(ready)
		}
		select {
		case <-ready:
		case <-ctx.Done():
			return errorIterMsg(ctx.Err())
		}
		err, first := getCancelContext(ctx).createAndMarkHandled()
		if first {
			handled.Add(1)
		}
		it, gen := NewAsyncIteratorPair[*AgentEvent]()
		gen.Send(&AgentEvent{Err: err})
		gen.Close()
		return it
	}
	wf, err := NewParallel(ctx, &ParallelConfig{Name: "fanout", SubAgents: []Agent{
		&dtTestAgent{name: "left", runFn: run},
		&dtTestAgent{name: "right", runFn: run},
	}})
	if err != nil {
		t.Fatal(err)
	}
	it := wf.Run(ctx, &AgentInput{Messages: []Message{schema.UserMessage("start")}}, opt)
	ev, ok := it.Next()
	var ce *CancelError
	if !ok || !errors.As(ev.Err, &ce) || ev.Action != nil || handled.Load() != 1 {
		t.Fatalf("expected one acknowledged cancellation, got %+v (handled %d)", ev, handled.Load())
	}
	if extra, ok := it.Next(); ok {
		t.Fatalf("unexpected second terminal event: %+v", extra)
	}
}
