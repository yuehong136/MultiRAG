// Package harnesstest wires the full execution engine into standalone package tests.
package harnesstest

import (
	"testing"

	"multirag/internal/harness/graph/graph"
	"multirag/internal/harness/graph/pregel"
)

// UsePregel installs the harness runner for one non-parallel test.
func UsePregel(t *testing.T) {
	t.Helper()
	previous := graph.PregelRunFunc
	graph.SetPregelRunFunc(pregel.RunCompiledGraph)
	t.Cleanup(func() { graph.SetPregelRunFunc(previous) })
}
