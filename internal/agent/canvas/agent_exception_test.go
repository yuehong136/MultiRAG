package canvas

import (
	"context"
	"strings"
	"testing"

	"gorm.io/gorm"
	"multirag/internal/agent/runtime"
)

type agentOutput map[string]any

func (a agentOutput) Invoke(context.Context, *gorm.DB, map[string]any) (map[string]any, error) {
	return map[string]any(a), nil
}

// The editor serializes AgentException into exception_goto and the target's
// upstream, excluding it from the normal downstream list.
func TestAgentExceptionEdges(t *testing.T) {
	for _, failed := range []bool{true, false} {
		state := NewCanvasState("run", "task")
		ctx := WithState(t.Context(), state)
		ctx = WithComponentFactory(ctx, func(name string, params map[string]any) (runtime.Component, error) {
			if name == "Agent" && failed {
				return agentOutput{"_ERROR": "**ERROR**: [GraphRunError] exceeds max steps"}, nil
			}
			return agentOutput{"content": params["text"]}, nil
		})
		c := &Canvas{Components: map[string]CanvasComponent{
			"agent":   {Obj: CanvasComponentObj{ComponentName: "Agent", Params: map[string]any{"exception_method": "goto", "exception_goto": []any{"failure"}}}, Downstream: []string{"normal"}},
			"normal":  {Obj: CanvasComponentObj{ComponentName: "Message", Params: map[string]any{"text": "normal"}}, Upstream: []string{"agent"}},
			"failure": {Obj: CanvasComponentObj{ComponentName: "Message", Params: map[string]any{"text": "failure"}}, Upstream: []string{"agent"}},
		}}
		compiled, err := Compile(ctx, c)
		if err != nil {
			t.Fatal(err)
		}
		if _, err = compiled.Workflow.Invoke(ctx, map[string]any{}); err != nil {
			t.Fatal(err)
		}
		chosen, other := "normal", "failure"
		if failed {
			chosen, other = other, chosen
		}
		if value, err := state.GetVar(chosen + "@content"); err != nil || value != chosen {
			t.Fatalf("expected %s, got %v (%v)", chosen, value, err)
		}
		if value, _ := state.GetVar(other + "@content"); value != nil {
			t.Fatalf("unselected branch %s fired", other)
		}
		if len(c.Components["agent"].Downstream) != 1 {
			t.Fatal("modified input graph")
		}
	}
}

func TestAgentExceptionBoundaries(t *testing.T) {
	for _, tc := range []struct {
		method, fallback string
		handled          bool
	}{{"", "", false}, {"comment", "", false}, {"comment", "literal {sys.query}", true}} {
		ctx := WithComponentFactory(t.Context(), func(string, map[string]any) (runtime.Component, error) {
			return agentOutput{"_ERROR": "private details"}, nil
		})
		body, err := buildNodeBody(ctx, "agent", "Agent", map[string]any{"exception_method": tc.method, "exception_default_value": tc.fallback})
		if err != nil {
			t.Fatal(err)
		}
		out, err := body(ctx, nil)
		if tc.handled {
			if err != nil || out["content"] != tc.fallback || out["_ERROR"] != nil {
				t.Fatal("default reply did not replace the error", err)
			}
		} else if err == nil || out != nil || strings.Contains(err.Error(), "private details") {
			t.Fatal("unhandled error did not stop the workflow safely", err)
		}
	}
	for _, tc := range []struct {
		targets  []any
		upstream bool
	}{
		{nil, false}, {[]any{"missing"}, false}, {[]any{"failure"}, false}, {[]any{"failure", "failure"}, true}, {[]any{1}, true}, {[]any{"agent"}, false},
	} {
		graph := &Canvas{Components: map[string]CanvasComponent{
			"agent":   {Obj: CanvasComponentObj{ComponentName: "Agent", Params: map[string]any{"exception_method": "goto", "exception_goto": tc.targets}}},
			"failure": {Obj: CanvasComponentObj{ComponentName: "Message"}},
		}}
		if tc.upstream {
			msg := graph.Components["failure"]
			msg.Upstream = []string{"agent"}
			graph.Components["failure"] = msg
		}
		if _, err := validateCanvasAdjacency(graph); err == nil {
			t.Errorf("accepted invalid exception targets %+v", tc)
		}
	}
}
