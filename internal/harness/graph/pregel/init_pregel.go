package pregel

import (
	"context"
	"maps"
	"slices"

	"multirag/internal/harness/graph/graph"
	"multirag/internal/harness/graph/types"
)

// Loading Pregel activates the same runner for core agents and the root
// harness package, including standalone workflow and ReAct builds.
func init() {
	graph.SetPregelRunFunc(runCompiledGraph)
	graph.PregelStreamFunc = func(ctx context.Context, cg *graph.CompiledGraph, input any, config *types.RunnableConfig, mode types.StreamMode) (<-chan any, <-chan error) {
		return compiledEngine(cg, config).Run(ctx, input, mode)
	}
}

func compiledEngine(cg *graph.CompiledGraph, config *types.RunnableConfig) *Engine {
	return NewEngine(cg.GetGraph(), WithCheckpointer(cg.GetCheckpointer()),
		WithInterrupts(slices.Collect(maps.Keys(cg.GetInterrupts()))...),
		WithInterruptsAfter(slices.Collect(maps.Keys(cg.GetInterruptsAfter()))...),
		WithRecursionLimit(cg.GetRecursionLimit()), WithDebug(cg.IsDebug()), WithConfig(config))
}

func runCompiledGraph(ctx context.Context, cg *graph.CompiledGraph, input any, config *types.RunnableConfig, _ types.StreamMode) (any, error) {
	return compiledEngine(cg, config).RunSync(ctx, input)
}
