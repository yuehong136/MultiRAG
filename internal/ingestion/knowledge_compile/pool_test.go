package knowledgecompile

import (
	"context"
	"errors"
	"runtime"
	"sync/atomic"
	"testing"
	"time"
)

func TestCompilerPoolCancellationDrainsAcceptedJobs(t *testing.T) {
	SetCompilerConcurrency(1)
	defer SetCompilerConcurrency(0)
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	done := make(chan struct{})
	wait := make(chan error, 1)
	var count atomic.Int32
	jobs := make([]CompilerJob, 40)
	for i := range jobs {
		jobs[i] = func() error {
			count.Add(1)
			<-ctx.Done()
			close(done)
			return ctx.Err()
		}
	}
	go func() { wait <- SubmitCompilerJobs(ctx, jobs) }()
	for deadline := time.Now().Add(2 * time.Second); count.Load() == 0; {
		if time.Now().After(deadline) {
			t.Fatal("job did not start")
		}
		runtime.Gosched()
	}
	cancel()
	if err := <-wait; !errors.Is(err, context.Canceled) || count.Load() != 1 {
		t.Fatal(err, count.Load())
	}
	select {
	case <-done:
	default:
		t.Fatal("returned before completion")
	}
	expected := errors.New("provider unavailable")
	if err := SubmitCompilerJobs(t.Context(), []CompilerJob{func() error { return expected }}); !errors.Is(err, expected) {
		t.Fatal(err)
	}
}
