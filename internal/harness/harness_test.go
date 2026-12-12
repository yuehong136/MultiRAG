package harness

import (
	"context"
	"errors"
	"sync/atomic"
	"testing"

	"multirag/internal/harness/core"
	"multirag/internal/harness/core/schema"
	graphErrors "multirag/internal/harness/graph/errors"
)

func TestNewStateGraph(t *testing.T) {
	sg := NewStateGraph(map[string]interface{}{})
	if sg == nil {
		t.Fatal("expected non-nil StateGraph")
	}
}

func TestNewMemorySaver(t *testing.T) {
	ms := NewMemorySaver()
	if ms == nil {
		t.Fatal("expected non-nil MemorySaver")
	}
}

func TestCompileSimpleGraph(t *testing.T) {
	sg := NewStateGraph(map[string]interface{}{"value": ""})
	sg.AddNode("echo", func(ctx context.Context, state interface{}) (interface{}, error) {
		return state, nil
	})
	sg.AddEdge(Start, "echo")
	sg.AddEdge("echo", End)

	cg, err := sg.Compile()
	if err != nil {
		t.Fatalf("Compile failed: %v", err)
	}
	if cg == nil {
		t.Fatal("expected non-nil compiled graph")
	}

	// Verify graph structure
	if cg.GetGraph() == nil {
		t.Fatal("expected non-nil underlying graph")
	}
}

func TestCompileWithRecursionLimit(t *testing.T) {
	sg := NewStateGraph(map[string]interface{}{})
	sg.AddNode("n", func(ctx context.Context, state interface{}) (interface{}, error) {
		return state, nil
	})
	sg.AddEdge(Start, "n")
	sg.AddEdge("n", End)

	cg, err := sg.Compile(WithRecursionLimit(5))
	if err != nil {
		t.Fatalf("Compile failed: %v", err)
	}
	if cg == nil {
		t.Fatal("expected non-nil compiled graph")
	}
}

func TestStateGraphNodeOperations(t *testing.T) {
	sg := NewStateGraph(map[string]interface{}{})
	sg.AddNode("agent", func(ctx context.Context, state interface{}) (interface{}, error) {
		return state, nil
	})

	node, ok := sg.GetNode("agent")
	if !ok {
		t.Fatal("expected to find node 'agent'")
	}
	if node.Name != "agent" {
		t.Errorf("expected node name 'agent', got '%s'", node.Name)
	}
}

func TestNewCommand(t *testing.T) {
	cmd := NewCommand()
	if cmd == nil {
		t.Fatal("expected non-nil Command")
	}
}

func TestNewSend(t *testing.T) {
	s := NewSend("target", "arg")
	if s == nil {
		t.Fatal("expected non-nil Send")
	}
	if s.Node != "target" {
		t.Errorf("expected Node='target', got '%s'", s.Node)
	}
}

func TestDefaultRetryPolicy(t *testing.T) {
	rp := DefaultRetryPolicy()
	if rp.MaxAttempts == 0 {
		t.Error("expected non-zero MaxAttempts in default retry policy")
	}
}

type checkpointFixtureModel struct{}

func (checkpointFixtureModel) Generate(_ context.Context, messages []*schema.Message, _ ...core.ModelOption) (*schema.Message, error) {
	for _, message := range messages {
		if message.Role == schema.RoleTool {
			return schema.AssistantMessage(message.Content), nil
		}
	}
	return &schema.Message{
		Role: schema.RoleAssistant,
		ToolCalls: []schema.ToolCall{{ID: "approved-call", Function: schema.ToolCallFunction{
			Name: "approved_tool", Arguments: "{}",
		}}},
	}, nil
}

func (m checkpointFixtureModel) Stream(ctx context.Context, messages []*schema.Message, opts ...core.ModelOption) (*schema.StreamReader[*schema.Message], error) {
	message, err := m.Generate(ctx, messages, opts...)
	if err != nil {
		return nil, err
	}
	return schema.StreamReaderFromArray([]*schema.Message{message}), nil
}

func (checkpointFixtureModel) BindTools([]*schema.ToolInfo) error { return nil }

func TestReActGraphPregelInterruptAndResume(t *testing.T) {
	var calls atomic.Int32
	tool := core.NewBaseTool("approved_tool", "Produce controlled output", func(context.Context, string) (string, error) {
		calls.Add(1)
		return "approved fixture result", nil
	})
	agent := core.NewReActAgent(&core.ReActConfig[*schema.Message]{
		Model: checkpointFixtureModel{}, Tools: []core.Tool{tool}, MaxIterations: 4,
	})
	react, err := core.NewReActGraph(agent, &core.ReActGraphConfig{
		Checkpointer:    NewMemorySaver(),
		InterruptBefore: []string{"execute_tools"},
	}, nil)
	if err != nil {
		t.Fatal(err)
	}
	config := &RunnableConfig{ThreadID: "approval-fixture"}
	_, err = react.Invoke(t.Context(), &core.AgentInput{Messages: []*schema.Message{schema.UserMessage("run fixture")}}, config)
	var interrupt *graphErrors.GraphInterrupt
	if !errors.As(err, &interrupt) {
		t.Fatalf("expected Pregel interrupt, got %v", err)
	}
	if calls.Load() != 0 {
		t.Fatal("tool executed before approval")
	}
	state, err := react.Resume(t.Context(), config)
	if err != nil {
		t.Fatal(err)
	}
	if state == nil || len(state.Messages) == 0 || state.Messages[len(state.Messages)-1].Content != "approved fixture result" {
		t.Fatalf("wrong final state: %+v", state)
	}
	if count := calls.Load(); count != 1 {
		t.Fatalf("tool executed %d times, want 1", count)
	}
}
