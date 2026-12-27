//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package canvas

import (
	"context"
	"strings"

	"github.com/cloudwego/eino/compose"
)

// branchableControlNames is the case-insensitive set of component
// names that produce a runtime `_next` field and therefore qualify
// for MultiBranch wiring. Switch emits _next as a single cpn_id
// string; Categorize emits it as a list (see the package comment
// above for the current status). The set is small on purpose: adding
// a new entry requires the component body to emit outputs["_next"]
// in a shape wireMultiBranches can consume.
var branchableControlNames = map[string]bool{
	"switch":     true,
	"categorize": true,
}

// isBranchableControl reports whether the component name is one of
// the runtime-control components that should get a MultiBranch edge
// from BuildWorkflow. The lookup is case-insensitive to match the
// rest of the package's name handling (see canvas.go:92).
func isBranchableControl(name string) bool {
	return branchableControlNames[strings.ToLower(name)]
}

func hasAgentExceptionBranch(comp CanvasComponent) bool {
	return strings.EqualFold(comp.Obj.ComponentName, "Agent") && comp.Obj.Params["exception_method"] == "goto"
}

func branchesAt(comp CanvasComponent) bool {
	return isBranchableControl(comp.Obj.ComponentName) || hasAgentExceptionBranch(comp)
}

// AgentException targets are configured as a list in the editor. Validation
// rejects empty entries, duplicates, and missing reciprocal upstream edges.
func agentExceptionTargets(comp CanvasComponent) []string {
	if !hasAgentExceptionBranch(comp) {
		return nil
	}
	switch raw := comp.Obj.Params["exception_goto"].(type) {
	case []string:
		return raw
	case []any:
		ids := make([]string, len(raw))
		for i, item := range raw {
			ids[i], _ = item.(string)
		}
		return ids
	default:
		return nil
	}
}

func agentBranchCondition(targets []string, children map[string]bool) compose.GraphMultiBranchCondition[map[string]any] {
	failures := make(map[string]bool, len(targets))
	for _, id := range targets {
		failures[id] = true
	}
	return func(_ context.Context, output map[string]any) (map[string]bool, error) {
		failure, _ := output["_ERROR"].(string)
		chosen := make(map[string]bool)
		for child := range children {
			if failures[child] == (failure != "") {
				chosen[child] = true
			}
		}
		return chosen, nil
	}
}

// wireMultiBranches registers an eino MultiBranch on every
// branchable parent that has at least one declared downstream
// child. Pass-2 already wired AddInput edges from parent to each
// child; the branch adds the control-only gating so only the
// chosen child fires at runtime.
//
// The function is a no-op for:
//   - parents with no downstreams
//   - parents inside loop subgraphs (their children live in the
//     loop's sub-workflow; the outer graph can't see them)
//   - Loop cpns themselves (their children are inside the loop
//     body; same reason)
//
// Returns the list of registered (parent cpn_id → end-nodes set)
// pairs so tests can assert which branches were installed.
func wireMultiBranches(
	wf *compose.Workflow[map[string]any, map[string]any],
	c *Canvas,
	loopMembers map[string]bool,
) []branchRegistration {
	if wf == nil || c == nil {
		return nil
	}
	var out []branchRegistration
	for cpnID, comp := range c.Components {
		// Skip loop body members — they live in a sub-workflow
		// whose branches must be wired separately by the loop
		// expansion code, not here.
		if loopMembers[cpnID] {
			continue
		}
		if !branchesAt(comp) {
			continue
		}
		// Filter downstreams: keep only nodes that exist in the
		// outer graph (i.e. not loop members). A Switch whose
		// children are all inside a loop body has no
		// outer-graph routing to install.
		endNodes := make(map[string]bool, len(comp.Downstream))
		for _, child := range comp.Downstream {
			if loopMembers[child] {
				continue
			}
			if _, ok := c.Components[child]; !ok {
				continue
			}
			endNodes[child] = true
		}
		if len(endNodes) == 0 {
			// There is no valid outer-graph child to route to.
			continue
		}
		endNodesList := make([]string, 0, len(endNodes))
		for n := range endNodes {
			endNodesList = append(endNodesList, n)
		}
		var cond compose.GraphMultiBranchCondition[map[string]any]
		if hasAgentExceptionBranch(comp) {
			cond = agentBranchCondition(agentExceptionTargets(comp), endNodes)
		} else {
			cond = makeSwitchBranchCondition(endNodes, branchTargetDependencies(c, cpnID, endNodes))
		}
		wf.AddBranch(cpnID, compose.NewGraphMultiBranch(cond, endNodes))
		out = append(out, branchRegistration{
			Parent:   cpnID,
			EndNodes: endNodesList,
		})
	}
	return out
}

// branchRegistration is the public record of a MultiBranch that was
// installed. Returned by wireMultiBranches for test introspection;
// the scheduler does not consume it.
type branchRegistration struct {
	Parent   string
	EndNodes []string
}

// makeSwitchBranchCondition returns a GraphMultiBranchCondition that
// drives eino's MultiBranch from the parent's outputs["_next"]
// field. The condition:
//
//  1. Pulls `_next` out of the parent's output map (which the
//     statePost handler has already written to state.Outputs and
//     the lambda has returned).
//  2. When `_next` is a []any (list of cpn_ids — Python's Switch
//     can route to multiple targets simultaneously), whitelisted
//     entries are returned together with their direct branch
//     dependencies so referenced outputs exist before invocation.
//  3. When `_next` is a string (single target — legacy or default
//     path), it is validated against the whitelist and returned as
//     a single-entry map.
//  4. Falls back to an empty map when `_next` is absent, empty, or
//     contains no whitelisted entries. eino treats an empty chosen
//     set as "no successor" — the workflow simply doesn't continue
//     past the parent on this path.
func makeSwitchBranchCondition(endNodes map[string]bool, dependencySets ...map[string]map[string]bool) compose.GraphMultiBranchCondition[map[string]any] {
	var dependencies map[string]map[string]bool
	if len(dependencySets) > 0 {
		dependencies = dependencySets[0]
	}
	return func(_ context.Context, in map[string]any) (map[string]bool, error) {
		raw, ok := in["_next"]
		if !ok {
			return nil, nil
		}
		requested := make(map[string]bool, 1)
		switch v := raw.(type) {
		case string:
			if v != "" && endNodes[v] {
				requested[v] = true
			}
		case []string:
			for _, s := range v {
				if s == "" {
					continue
				}
				if endNodes[s] {
					requested[s] = true
				}
			}
		case []any:
			for _, item := range v {
				s, ok := item.(string)
				if !ok || s == "" {
					continue
				}
				if endNodes[s] {
					requested[s] = true
				}
			}
		}
		chosen := make(map[string]bool, len(requested))
		for target := range requested {
			chosen[target] = true
			for dependency := range dependencies[target] {
				chosen[dependency] = true
			}
		}
		return chosen, nil
	}
}

// branchTargetDependencies records direct-child dependencies so selecting a
// target also activates any producer needed by its declared inputs.
func branchTargetDependencies(c *Canvas, parent string, endNodes map[string]bool) map[string]map[string]bool {
	dependencies := make(map[string]map[string]bool)
	var visit func(string, map[string]bool)
	visit = func(target string, seen map[string]bool) {
		comp, ok := c.Components[target]
		if !ok {
			return
		}
		for _, upstream := range comp.Upstream {
			if upstream == parent || !endNodes[upstream] || seen[upstream] {
				continue
			}
			seen[upstream] = true
			visit(upstream, seen)
		}
	}
	for target := range endNodes {
		seen := make(map[string]bool)
		visit(target, seen)
		if len(seen) > 0 {
			dependencies[target] = seen
		}
	}
	return dependencies
}
