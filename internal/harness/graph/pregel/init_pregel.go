package pregel

import (
	"context"
	"maps"
	"slices"

	"multirag/internal/harness/graph/checkpoint"
	"multirag/internal/harness/graph/types"
)

// Loading Pregel activates the same runner for core agents and the root
// harness package, including standalone workflow and ReAct builds.
func init() {
	types.SetPregelRunFunc(runCompiledGraph)
	types.PregelStreamFunc = func(ctx context.Context, cg types.CompiledGraph, input any, config *types.RunnableConfig, mode types.StreamMode) (<-chan any, <-chan error) {
		return compiledEngine(cg, config).Run(ctx, input, mode)
	}
}

func compiledEngine(cg types.CompiledGraph, config *types.RunnableConfig) *Engine {
	cp, _ := cg.GetCheckpointer().(checkpoint.BaseCheckpointer)
	return NewEngine(cg.GetGraph(), WithCheckpointer(cp),
		WithInterrupts(slices.Collect(maps.Keys(cg.GetInterrupts()))...),
		WithInterruptsAfter(slices.Collect(maps.Keys(cg.GetInterruptsAfter()))...),
		WithRecursionLimit(cg.GetRecursionLimit()), WithDebug(cg.IsDebug()), WithConfig(config))
}

func runCompiledGraph(ctx context.Context, cg types.CompiledGraph, input any, config *types.RunnableConfig, _ types.StreamMode) (any, error) {
	return compiledEngine(cg, config).RunSync(ctx, input)
}
