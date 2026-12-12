// Package harnesstest wires the full execution engine into standalone package tests.
package harnesstest

import (
	"testing"

	"multirag/internal/harness/graph/graph"
	_ "multirag/internal/harness/graph/pregel"
)

// UsePregel verifies the production runner was registered during import.
func UsePregel(t *testing.T) {
	t.Helper()
	if graph.PregelRunFunc == nil || graph.PregelStreamFunc == nil {
		t.Fatal("Pregel not registered")
	}
}
