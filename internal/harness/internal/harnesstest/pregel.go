// Package harnesstest wires the full execution engine into standalone package tests.
package harnesstest

import (
	"testing"

	_ "multirag/internal/harness/graph/pregel"
	"multirag/internal/harness/graph/types"
)

// UsePregel verifies the production runner was registered during import.
func UsePregel(t *testing.T) {
	t.Helper()
	if types.PregelRunFunc == nil || types.PregelStreamFunc == nil {
		t.Fatal("Pregel not registered")
	}
}
