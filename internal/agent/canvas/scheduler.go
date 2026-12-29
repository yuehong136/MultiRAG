// Package canvas builds deterministic DAGs and bounded explicit Loop nodes.
package canvas

import (
	"context"
	"fmt"
	"sort"
	"strings"
	"time"

	"multirag/internal/agent/runtime"
	"multirag/internal/agent/workflowx"

	"github.com/cloudwego/eino/compose"
)

const terminalMergeNodeID = "__canvas_terminal_merge__"

func isLegacyNoOp(name string) bool {
	return legacyNoOpNames[strings.ToLower(name)]
}

func statePre(ctx context.Context, in map[string]any, state *CanvasState) (map[string]any, error) {
	if in == nil {
		in = map[string]any{}
	}
	if state != nil {
		if ctxState, _, _ := runtime.GetStateFromContext[*runtime.CanvasState](ctx); ctxState != nil && ctxState != state {
			if err := ctxState.RestoreCheckpoint(state); err != nil {
				return nil, fmt.Errorf("canvas: restore checkpoint state: %w", err)
			}
			if err := state.RestoreFrom(ctxState); err != nil {
				return nil, err
			}
		}
	}
	snapshot := map[string]map[string]any{}
	if state != nil {
		snapshot = state.Snapshot()
	}
	out := make(map[string]any, len(in)+1)
	for k, v := range in {
		out[k] = v
	}
	out["state"] = snapshot
	return out, nil
}

func statePost(ctx context.Context, out map[string]any, state *CanvasState) (map[string]any, error) {
	cpnID, _ := out["__cpn_id__"].(string)
	if cpnID == "" {
		return out, nil
	}
	ctxState, _, _ := runtime.GetStateFromContext[*runtime.CanvasState](ctx)
	for k, v := range out {
		if k == "__cpn_id__" || k == "state" || k == "__legacy_noop__" {
			continue
		}
		if state != nil {
			state.SetVar(cpnID, k, v)
		}
		if ctxState != nil {
			ctxState.SetVar(cpnID, k, v)
		}
	}
	if state != nil && ctxState != nil && state != ctxState {
		if err := state.RestoreFrom(ctxState); err != nil {
			return nil, err
		}
	}
	return out, nil
}

func BuildWorkflow(ctx context.Context, c *Canvas) (*compose.Workflow[map[string]any, map[string]any], error) {
	if c == nil {
		return nil, fmt.Errorf("canvas: nil canvas")
	}
	if len(c.Components) == 0 {
		return nil, fmt.Errorf("canvas: no components")
	}

	validated, err := validateCanvasAdjacency(c)
	if err != nil {
		return nil, err
	}
	// Every consumer below, including cycle and Loop expansion, uses the
	// same reciprocal graph. A missing side of an edge is not shorthand.
	c = validated

	genState := func(ctx context.Context) *CanvasState {
		if state, _, _ := runtime.GetStateFromContext[*runtime.CanvasState](ctx); state != nil {
			state.EnsureSysDate()
			return state
		}
		state := NewCanvasState("", "")
		state.SetHistory(c.History)
		state.SetMemory(c.Memory)
		for key, value := range c.Globals {
			if name, ok := strings.CutPrefix(key, "env."); ok {
				state.SetEnv(name, value)
			} else if key == "sys.history" || key == "sys.conversation_turns" {
				state.SetSys(strings.TrimPrefix(key, "sys."), value)
			} else if !strings.HasPrefix(key, "sys.") {
				state.SetGlobal(key, value)
			}
		}
		return state
	}

	wf := compose.NewWorkflow[map[string]any, map[string]any](
		compose.WithGenLocalState(genState),
	)

	if hasCycle(c) {
		return nil, fmt.Errorf("canvas: cyclic DSL is not supported; use an explicit Loop or UserFillUp node")
	}

	macroMembers := make(map[string]bool)
	macroNodes := make(map[string]*compose.WorkflowNode)
	for id := range c.Components {
		seen := map[string]bool{id: true}
		for parent := c.NodeParents[id]; parent != ""; parent = c.NodeParents[parent] {
			if seen[parent] {
				return nil, fmt.Errorf("canvas: cyclic node grouping at %q", parent)
			}
			seen[parent] = true
			if isMacro(c.Components[parent].Obj.ComponentName) {
				macroMembers[id] = true
			}
		}
	}
	for id, comp := range c.Components {
		if macroMembers[id] || !isMacro(comp.Obj.ComponentName) {
			continue
		}
		node, members, err := addMacroNode(ctx, wf, c, id)
		if err != nil {
			return nil, err
		}
		macroNodes[id] = node
		for child := range members {
			macroMembers[child] = true
		}
	}
	type pendingEdge struct {
		cpn string
		up  string
	}
	pending := make([]pendingEdge, 0, 4*len(c.Components))
	nodes := make(map[string]*compose.WorkflowNode, len(c.Components))
	for cpnID := range c.Components {
		// Macro cpns are already registered in the pre-pass. We
		// still need to record their upstream edges so Pass 2 can wire
		// `upstream -> macro`.
		if _, isMacro := macroNodes[cpnID]; isMacro {
			for _, up := range c.Components[cpnID].Upstream {
				pending = append(pending, pendingEdge{cpn: cpnID, up: up})
			}
			continue
		}
		if macroMembers[cpnID] {
			continue
		}
		name := c.Components[cpnID].Obj.ComponentName
		if name == "" {
			return nil, fmt.Errorf("canvas: component %q has empty component_name", cpnID)
		}
		body, err := buildNodeBody(ctx, cpnID, name, c.Components[cpnID].Obj.Params)
		if err != nil {
			return nil, err
		}
		lambda := compose.InvokableLambda[map[string]any, map[string]any](withNodeEvents(cpnID, name, body))
		node := wf.AddLambdaNode(cpnID, lambda,
			compose.WithStatePreHandler[map[string]any, *CanvasState](statePre),
			compose.WithStatePostHandler[map[string]any, *CanvasState](statePost),
			compose.WithNodeName(cpnID),
		)
		nodes[cpnID] = node
		for _, up := range c.Components[cpnID].Upstream {
			pending = append(pending, pendingEdge{cpn: cpnID, up: up})
		}
	}

	resolveNode := func(id string) *compose.WorkflowNode {
		if n, ok := nodes[id]; ok {
			return n
		}
		if n, ok := macroNodes[id]; ok {
			return n
		}
		return nil
	}
	first := make(map[string]bool, len(c.Components))
	for _, e := range pending {
		if e.cpn == e.up {
			return nil, fmt.Errorf("canvas: self-edge on %q", e.cpn)
		}
		if resolveNode(e.up) == nil {
			return nil, fmt.Errorf("canvas: component %q has unknown upstream %q", e.cpn, e.up)
		}
		cpnNode := resolveNode(e.cpn)
		if cpnNode == nil {
			return nil, fmt.Errorf("canvas: pending edge references unknown cpn %q", e.cpn)
		}
		branch := branchesAt(c.Components[e.up])
		if !first[e.cpn] {
			if branch {
				cpnNode.AddInputWithOptions(e.up, nil, compose.WithNoDirectDependency())
			} else {
				cpnNode.AddInput(e.up)
			}
			first[e.cpn] = true
		} else if !branch {
			cpnNode.AddDependency(e.up)
		}
	}
	wireMultiBranches(wf, c, macroMembers)
	terminals := make([]string, 0, len(c.Components))
	for cpnID, comp := range c.Components {
		if node, isMacro := macroNodes[cpnID]; isMacro {
			if len(comp.Upstream) == 0 && !first[cpnID] {
				node.AddInput(compose.START)
			}
			hasOuterDownstream := false
			for _, down := range comp.Downstream {
				if macroMembers[down] {
					continue
				}
				hasOuterDownstream = true
				break
			}
			if !hasOuterDownstream {
				terminals = append(terminals, cpnID)
			}
			continue
		}
		if macroMembers[cpnID] {
			continue
		}
		if len(comp.Upstream) == 0 {
			nodes[cpnID].AddInput(compose.START)
		}
		if len(comp.Downstream) == 0 {
			terminals = append(terminals, cpnID)
		}
	}

	if err := wireWorkflowTerminals(wf, terminals, "", ""); err != nil {
		return nil, err
	}

	return wf, nil
}

func isMacro(name string) bool {
	return strings.EqualFold(name, "Loop") || strings.EqualFold(name, "Parallel")
}

func addMacroNode(ctx context.Context, wf *compose.Workflow[map[string]any, map[string]any], c *Canvas, id string) (*compose.WorkflowNode, map[string]bool, error) {
	if strings.EqualFold(c.Components[id].Obj.ComponentName, "Loop") {
		exp, err := buildLoopExpansion(ctx, c, id)
		if err != nil {
			return nil, nil, err
		}
		// The macro does not run through the ordinary component wrapper.
		// Bracket the whole invocation, including the stream's lifetime, once.
		opts := []workflowx.LoopOption{
			workflowx.WithLoopStream(workflowx.LoopStreamEveryIteration),
			workflowx.WithLoopLifecycleHooks(
				func(ctx context.Context, input any) {
					if emit, _ := ctx.Value(runMetaKey{}).(func(string, map[string]any)); emit != nil {
						in, _ := input.(map[string]any)
						emitNodeEvent(emit, "node_started", map[string]any{"component_id": id, "component_name": "Loop", "component_type": "Loop", "created_at": time.Now().Unix(), "inputs": nodeInputs(in)})
					}
				},
				func(ctx context.Context, err error) {
					if emit, _ := ctx.Value(runMetaKey{}).(func(string, map[string]any)); emit != nil && !IsInterruptError(err) {
						event := map[string]any{"component_id": id, "component_name": "Loop", "component_type": "Loop", "created_at": time.Now().Unix()}
						if err != nil {
							event["error"] = "Node execution failed."
						}
						emitNodeEvent(emit, "node_finished", event)
					}
				},
			),
		}
		if exp.MaxIters > 0 {
			opts = append(opts, workflowx.WithLoopMaxIterations(exp.MaxIters))
		}
		node, err := workflowx.AddLoopNode(ctx, wf, id, exp.Sub, exp.ShouldQuit, opts...)
		return node, exp.Members, err
	}
	exp, err := buildParallelExpansion(ctx, c, id)
	if err != nil {
		return nil, nil, err
	}
	node := wf.AddGraphNode(id, exp.Graph, compose.WithNodeName(id))
	return node, exp.Members, nil
}

func wireWorkflowTerminals(
	wf *compose.Workflow[map[string]any, map[string]any],
	terminals []string,
	fallback string,
	groupID string,
) error {
	sort.Strings(terminals)
	if len(terminals) == 0 {
		if fallback == "" {
			return fmt.Errorf("canvas: end node not set")
		}
		terminals = []string{fallback}
	}

	addEndInput := func(nodeID string) {
		if groupID == "" {
			wf.End().AddInput(nodeID, compose.ToField(nodeID))
			return
		}
		wf.End().AddInput(nodeID)
	}

	if len(terminals) == 1 {
		addEndInput(terminals[0])
		return nil
	}

	// Sub-workflows wire END without field mappings. These multi-terminal
	// shapes commonly come from mutually exclusive branches (for example a
	// loop body Switch choosing either continue or exit). We therefore
	// create a small field-mapped gather node that forwards whichever
	// branch actually produced output, instead of the outer workflow's
	// dependency-based merge node that would incorrectly wait for every
	// terminal to execute in the same run.
	if groupID != "" {
		gatherNode := wf.AddLambdaNode(
			terminalMergeNodeID,
			compose.InvokableLambda[map[string]any, map[string]any](
				func(_ context.Context, in map[string]any) (map[string]any, error) {
					var first map[string]any
					for _, terminalID := range terminals {
						value, _ := in[terminalID].(map[string]any)
						if value["__exit_loop__"] == groupID {
							return value, nil
						}
						if first == nil {
							first = value
						}
					}
					if first != nil {
						return first, nil
					}
					return in, nil
				},
			),
			compose.WithNodeName(terminalMergeNodeID),
		)
		for _, terminalID := range terminals {
			gatherNode.AddInput(terminalID, compose.ToField(terminalID))
		}
		addEndInput(terminalMergeNodeID)
		return nil
	}

	mergeNode := wf.AddLambdaNode(
		terminalMergeNodeID,
		compose.InvokableLambda[map[string]any, map[string]any](
			func(_ context.Context, in map[string]any) (map[string]any, error) {
				return in, nil
			},
		),
		compose.WithNodeName(terminalMergeNodeID),
	)
	mergeNode.AddInput(terminals[0])
	for _, terminalID := range terminals[1:] {
		mergeNode.AddDependency(terminalID)
	}
	addEndInput(terminalMergeNodeID)
	return nil
}

func snapshotOutputs(src map[string]map[string]any) map[string]map[string]any {
	out := make(map[string]map[string]any, len(src))
	for k, v := range src {
		cp := make(map[string]any, len(v))
		for kk, vv := range v {
			cp[kk] = vv
		}
		out[k] = cp
	}
	return out
}

// validateCanvasAdjacency rejects contradictory edge declarations before any
// component factory can allocate resources. Upstream order selects the primary
// data input; Downstream is derived from those validated edges so graph wiring,
// terminal detection, branch checks, and Loop membership share one topology.
func validateCanvasAdjacency(c *Canvas) (*Canvas, error) {
	ids := make([]string, 0, len(c.Components))
	for id := range c.Components {
		ids = append(ids, id)
	}
	sort.Strings(ids)
	upstreamSets := make(map[string]map[string]bool, len(ids))
	downstreamSets := make(map[string]map[string]bool, len(ids))
	for _, id := range ids {
		comp := c.Components[id]
		// The registry trims names. Reject that implicit alias at the Canvas
		// boundary so guards, native dispatch and factories see the same name.
		if comp.Obj.ComponentName == "" || comp.Obj.ComponentName != strings.TrimSpace(comp.Obj.ComponentName) {
			return nil, fmt.Errorf("canvas: component %q has empty component_name or surrounding whitespace", id)
		}
		upstreamSets[id] = make(map[string]bool, len(comp.Upstream))
		downstreamSets[id] = make(map[string]bool, len(comp.Downstream))
		for _, up := range comp.Upstream {
			if up == id {
				return nil, fmt.Errorf("canvas: self-edge on %q", id)
			}
			if _, ok := c.Components[up]; !ok {
				return nil, fmt.Errorf("canvas: component %q has unknown upstream %q", id, up)
			}
			if upstreamSets[id][up] {
				return nil, fmt.Errorf("canvas: duplicate upstream edge %q -> %q", up, id)
			}
			upstreamSets[id][up] = true
		}
		downstream := comp.Downstream
		if hasAgentExceptionBranch(comp) {
			targets := agentExceptionTargets(comp)
			if len(targets) == 0 {
				return nil, fmt.Errorf("canvas: Agent %q needs an exception target", id)
			}
			for _, target := range targets {
				if target == "" || c.NodeParents[target] != c.NodeParents[id] {
					return nil, fmt.Errorf("canvas: Agent %q has an invalid exception target", id)
				}
			}
			// Web serializes the error edges outside the ordinary downstream
			// array. Validate both with the same reciprocal and cycle checks.
			downstream = append(append([]string(nil), downstream...), targets...)
		}
		for _, down := range downstream {
			if down == id {
				return nil, fmt.Errorf("canvas: self-edge on %q", id)
			}
			if _, ok := c.Components[down]; !ok {
				return nil, fmt.Errorf("canvas: component %q has unknown downstream %q", id, down)
			}
			if downstreamSets[id][down] {
				return nil, fmt.Errorf("canvas: duplicate downstream edge %q -> %q", id, down)
			}
			downstreamSets[id][down] = true
		}
	}
	for _, id := range ids {
		comp := c.Components[id]
		for _, up := range comp.Upstream {
			if parent := c.NodeParents[id]; parent == up && isMacro(c.Components[up].Obj.ComponentName) && (strings.EqualFold(comp.Obj.ComponentName, "LoopItem") || strings.EqualFold(comp.Obj.ComponentName, "IterationItem")) {
				continue
			}
			if !downstreamSets[up][id] {
				return nil, fmt.Errorf("canvas: edge %q -> %q is not reciprocal (missing downstream)", up, id)
			}
		}
		for down := range downstreamSets[id] {
			if !upstreamSets[down][id] {
				return nil, fmt.Errorf("canvas: edge %q -> %q is not reciprocal (missing upstream)", id, down)
			}
		}
	}
	validated := *c
	validated.Components = make(map[string]CanvasComponent, len(ids))
	for _, id := range ids {
		comp := c.Components[id]
		comp.Upstream = append([]string(nil), comp.Upstream...)
		comp.Downstream = nil
		validated.Components[id] = comp
	}
	for _, id := range ids {
		for _, up := range validated.Components[id].Upstream {
			parent := validated.Components[up]
			parent.Downstream = append(parent.Downstream, id)
			validated.Components[up] = parent
		}
	}
	return &validated, nil
}

func hasCycle(c *Canvas) bool {
	// Self-edge check — cheap, do it first.
	for cpnID, comp := range c.Components {
		for _, down := range comp.Downstream {
			if down == cpnID {
				return true
			}
		}
	}

	// Iterative DFS with three-colour marking: 0 = unvisited, 1 =
	// in current DFS stack, 2 = fully visited. A back-edge (an edge
	// to a node already in the current stack) means a cycle.
	const (
		unvisited = 0
		onStack   = 1
		done      = 2
	)
	state := make(map[string]int, len(c.Components))
	for start := range c.Components {
		if state[start] != unvisited {
			continue
		}
		// Stack entries: (cpn_id, index into Downstream).
		stack := []struct {
			cpn string
			i   int
		}{{cpn: start, i: 0}}
		state[start] = onStack
		for len(stack) > 0 {
			top := &stack[len(stack)-1]
			comp := c.Components[top.cpn]
			if top.i >= len(comp.Downstream) {
				state[top.cpn] = done
				stack = stack[:len(stack)-1]
				continue
			}
			down := comp.Downstream[top.i]
			top.i++
			if down == top.cpn {
				// Self-edge inside a Downstream list — already
				// filtered out by the early check, but kept here
				// as a defence-in-depth.
				return true
			}
			switch state[down] {
			case unvisited:
				state[down] = onStack
				stack = append(stack, struct {
					cpn string
					i   int
				}{cpn: down, i: 0})
			case onStack:
				return true
			case done:
				// Cross / forward edge into a fully-visited
				// component — cannot create a new cycle.
			}
		}
	}
	return false
}
