// Package canvas compiles supported v1 agent graphs into Eino workflows.
// Python remains the production runtime; unsupported Go semantics fail explicitly.
package canvas

import (
	"io"
	"multirag/internal/agent/runtime"
	"multirag/internal/common"
	"reflect"
)

var legacyNoOpNames = map[string]bool{
	"exitloop": true,
}

type CanvasState = runtime.CanvasState

func NewCanvasState(runID, sessionID string) *CanvasState {
	return runtime.NewCanvasState(runID, sessionID)
}

type Canvas struct {
	Version    int                        `json:"version"`
	Components map[string]CanvasComponent `json:"components"`
	Path       []string                   `json:"path"`
	Memory     []map[string]any           `json:"memory,omitempty"`
	History    []map[string]any           `json:"history,omitempty"`
	Retrieval  map[string]any             `json:"retrieval,omitempty"`
	Globals    map[string]any             `json:"globals,omitempty"`
	// NodeParents preserves the front-end graph's grouping metadata
	// (graph.nodes[*].parentId) for runtime-only subgraph expansion.
	// The backend treats the incoming DSL as read-only; this is a
	// decoder-side mirror used only to decide which nodes belong to a
	// Loop / Parallel body during compilation.
	NodeParents map[string]string `json:"-"`
}

type CanvasComponent struct {
	Obj        CanvasComponentObj `json:"obj"`
	Downstream []string           `json:"downstream"`
	Upstream   []string           `json:"upstream"`
}

type CanvasComponentObj struct {
	ComponentName string         `json:"component_name"`
	Params        map[string]any `json:"params"`
}

type Component = runtime.Component

type ComponentFactory = runtime.ComponentFactory

func SetDefaultFactory(f ComponentFactory) {
	runtime.SetDefaultFactory(f)
}

// Close releases component resources injected by the runtime. MCP clients
// created for a single invocation are already closed by utility.CallTool.
func (c *Canvas) Close() {
	if c == nil {
		return
	}
	seen := make(map[any]bool)
	for _, node := range c.Components {
		walkAndClose(node.Obj.Params, seen)
	}
}

func walkAndClose(v any, seen map[any]bool) {
	switch x := v.(type) {
	case map[string]any:
		for _, child := range x {
			walkAndClose(child, seen)
		}
	case []any:
		for _, child := range x {
			walkAndClose(child, seen)
		}
	case io.Closer, interface{ Close() }:
		if reflect.ValueOf(v).Comparable() {
			if seen[v] {
				return
			}
			seen[v] = true
		}
		safeClose(v)
	}
}

func safeClose(v any) {
	defer func() {
		if recover() != nil {
			common.Warn("canvas: resource cleanup panicked")
		}
	}()
	switch x := v.(type) {
	case io.Closer:
		if err := x.Close(); err != nil {
			common.Warn("canvas: resource cleanup failed")
		}
	case interface{ Close() }:
		x.Close()
	}
}
