package knowledgecompile

import (
	"context"
	"multirag/internal/ingestion/component/knowledge_compiler/common"
)

type CompilerJob = common.CompilerJob

// SetCompilerConcurrency configures the shared compiler worker pool.
func SetCompilerConcurrency(n int) {
	common.SetCompilerConcurrency(n)
}

// SubmitCompilerJobs shares worker capacity with document compilers.
func SubmitCompilerJobs(ctx context.Context, jobs []CompilerJob) error {
	return common.SubmitCompilerJobs(ctx, jobs)
}

func holdCompilerPool() func() {
	return common.HoldCompilerPool()
}
