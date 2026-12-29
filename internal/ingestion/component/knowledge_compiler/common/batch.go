package common

import (
	"context"
	"runtime"
	"strconv"
	"sync"

	env "multirag/internal/common"

	"multirag/internal/utility"
)

type CompilerJob = func() error

// One pool is shared by all ingestors and all in-flight submissions. Detach
// the last reference before draining, so a restart cannot inherit a dead pool.
var compilerPool struct {
	sync.Mutex
	workers    *utility.WorkerPool[CompilerJob, struct{}]
	owners     int
	configured int
}

func compilerConcurrency() int {
	if n, err := strconv.Atoi(env.GetEnv("KC_COMPILE_CONCURRENCY")); err == nil && n > 0 {
		return n
	}
	return max(1, runtime.NumCPU())
}

// SetCompilerConcurrency sets the process-wide upper bound. Zero resets the
// override for a new start, including after an earlier explicit configuration.
func SetCompilerConcurrency(n int) {
	compilerPool.Lock()
	defer compilerPool.Unlock()
	compilerPool.configured = n
	if compilerPool.workers != nil {
		if n <= 0 {
			n = compilerConcurrency()
		}
		compilerPool.workers.Resize(n)
	}
}

// HoldCompilerPool keeps the workers alive until release, even between submissions.
func HoldCompilerPool() func() {
	_, release := acquireCompilerPool()
	return release
}

func acquireCompilerPool() (*utility.WorkerPool[CompilerJob, struct{}], func()) {
	compilerPool.Lock()
	defer compilerPool.Unlock()
	if compilerPool.workers == nil {
		n := compilerPool.configured
		if n <= 0 {
			n = compilerConcurrency()
		}
		compilerPool.workers = utility.NewWorkerPool[CompilerJob, struct{}](n, n*4, func(_ context.Context, job CompilerJob) (struct{}, error) {
			return struct{}{}, job()
		})
	}
	compilerPool.owners++
	return compilerPool.workers, sync.OnceFunc(func() {
		compilerPool.Lock()
		compilerPool.owners--
		var retired *utility.WorkerPool[CompilerJob, struct{}]
		if compilerPool.owners == 0 {
			retired = compilerPool.workers
			compilerPool.workers = nil
		}
		compilerPool.Unlock()
		if retired != nil {
			retired.StopWait()
		}
	})
}

// SubmitCompilerJobs runs leaf work only. A job that needs another model
// call executes it directly, never waiting on another worker in this pool.
func SubmitCompilerJobs(ctx context.Context, jobs []CompilerJob) error {
	if err := ctx.Err(); err != nil || len(jobs) == 0 {
		return err
	}
	pool, release := acquireCompilerPool()
	defer release()
	results := make([]utility.WorkerPoolFuture[CompilerJob, struct{}], 0, len(jobs))
	var first error
	for _, job := range jobs {
		f, err := pool.Submit(ctx, job)
		if err != nil {
			first = err
			break
		}
		results = append(results, f)
	}
	// Cancellation stops outstanding callbacks through their original ctx.
	// Drain accepted futures before the caller reuses the output slices.
	drain := context.WithoutCancel(ctx)
	for _, f := range results {
		result, err := f.Wait(drain)
		if first == nil {
			if err != nil {
				first = err
			} else {
				first = result.Err
			}
		}
	}
	if err := context.Cause(ctx); err != nil {
		return err
	}
	return first
}
