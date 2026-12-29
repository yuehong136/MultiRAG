package common

import (
	"runtime"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestCompilerPoolAcrossRuns(t *testing.T) {
	t.Setenv("KC_COMPILE_CONCURRENCY", "2")
	t.Cleanup(func() { SetCompilerConcurrency(0) })
	for _, value := range []string{"0", "-1", "bad", ""} {
		t.Setenv("KC_COMPILE_CONCURRENCY", value)
		if compilerConcurrency() != max(1, runtime.NumCPU()) {
			t.Fatalf("bad default for %q", value)
		}
	}
	t.Setenv("KC_COMPILE_CONCURRENCY", "2")
	SetCompilerConcurrency(1)
	p, closeOne := acquireCompilerPool()
	other, closeOther := acquireCompilerPool()
	if p != other {
		t.Fatal("separate pools")
	}
	closeOne()
	closeOne()
	var active, peak, finished atomic.Int32
	gate := make(chan struct{})
	started := make(chan struct{}, 12)
	job := func() error {
		n := active.Add(1)
		for previous := peak.Load(); previous < n; previous = peak.Load() {
			if peak.CompareAndSwap(previous, n) {
				break
			}
		}
		started <- struct{}{}
		<-gate
		active.Add(-1)
		finished.Add(1)
		return nil
	}
	group := sync.WaitGroup{}
	for range 3 {
		group.Go(func() {
			if err := SubmitCompilerJobs(t.Context(), []CompilerJob{job, job, job, job}); err != nil {
				t.Error(err)
			}
		})
	}
	select {
	case <-started:
	case <-time.After(3 * time.Second):
		close(gate)
		t.Fatal("no worker")
	}
	select {
	case <-started:
		close(gate)
		t.Fatal("exceeded configured capacity")
	case <-time.After(10 * time.Millisecond):
	}
	close(gate)
	group.Wait()
	if peak.Load() != 1 || finished.Load() != 12 {
		t.Fatal(peak.Load(), finished.Load())
	}
	closeOther()
	if compilerPool.workers != nil || compilerPool.owners != 0 {
		t.Fatal("worker pool retained")
	}
	SetCompilerConcurrency(0)
	next, stop := acquireCompilerPool()
	defer stop()
	if next == p || compilerConcurrency() != 2 {
		t.Fatal("restart retained previous configuration")
	}
	started = make(chan struct{}, 2)
	gate = make(chan struct{})
	run := make(chan error, 1)
	go func() { run <- SubmitCompilerJobs(t.Context(), []CompilerJob{job, job}) }()
	for range 2 {
		select {
		case <-started:
		case <-time.After(3 * time.Second):
			close(gate)
			t.Fatal("env size not used")
		}
	}
	close(gate)
	if err := <-run; err != nil {
		t.Fatal(err)
	}
}
