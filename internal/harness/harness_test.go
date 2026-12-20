package harness

import (
	"context"
	"errors"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"multirag/internal/harness/core"
	"multirag/internal/harness/core/schema"
	graphErrors "multirag/internal/harness/graph/errors"
	"multirag/internal/harness/graph/types"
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

// TestGraph_DAG_SlowBranchMerge verifies AllPredecessor mode: merge waits for
// slow branch. Uses the registered Pregel engine
// and channel-based state (pregel-compatible pattern).
func TestGraph_DAG_SlowBranchMerge(t *testing.T) {
	var orderMu sync.Mutex
	var order []string
	slowStarted := make(chan struct{})
	fastDone := make(chan struct{})
	releaseSlow := make(chan struct{})
	release := sync.OnceFunc(func() { close(releaseSlow) })
	defer release()
	mergeRan := make(chan struct{}, 1)
	record := func(name string) {
		orderMu.Lock()
		order = append(order, name)
		orderMu.Unlock()
	}

	sg := NewStateGraph(map[string]any{})

	// Start → dispatch → {fast, slow} → merge
	sg.AddNode("dispatch", func(ctx context.Context, state any) (any, error) {
		record("dispatch")
		return map[string]any{"messages": []string{"dispatch done"}}, nil
	})
	sg.AddNode("fast", func(ctx context.Context, state any) (any, error) {
		record("fast")
		close(fastDone)
		return map[string]any{"messages": []string{"fast done"}}, nil
	})
	sg.AddNode("slow", func(ctx context.Context, state any) (any, error) {
		close(slowStarted)
		<-releaseSlow
		record("slow")
		return map[string]any{"messages": []string{"slow done"}}, nil
	})
	sg.AddNode("merge", func(ctx context.Context, state any) (any, error) {
		select {
		case mergeRan <- struct{}{}:
		default:
		}
		record("merge")
		return map[string]any{"messages": []string{"merge done"}}, nil
	})

	sg.AddEdge(Start, "dispatch")
	sg.AddEdge("dispatch", "fast")
	sg.AddEdge("dispatch", "slow")
	sg.AddEdge("fast", "merge")
	sg.AddEdge("slow", "merge")
	sg.AddEdge("merge", End)

	compiled, err := sg.Compile(
		WithNodeTriggerMode(types.NodeTriggerAllPredecessor),
		WithRecursionLimit(10),
	)
	if err != nil {
		t.Fatal(err)
	}

	done := make(chan error, 1)
	go func() {
		_, err := compiled.Invoke(context.Background(), map[string]any{})
		done <- err
	}()

	select {
	case <-slowStarted:
	case <-time.After(time.Second):
		t.Fatal("slow branch never started")
	}

	select {
	case <-fastDone:
	case <-time.After(time.Second):
		t.Fatal("fast branch never completed")
	}

	select {
	case <-mergeRan:
		t.Fatal("BUG: merge ran before slow branch completed")
	case <-time.After(50 * time.Millisecond):
	}

	release()

	select {
	case err = <-done:
	case <-time.After(time.Second):
		t.Fatal("compiled graph did not finish after slow branch release")
	}

	if err != nil {
		t.Fatal(err)
	}

	if len(order) != 4 {
		t.Errorf("expected 4 nodes (dispatch+fast+slow+merge), got %d: %v", len(order), order)
	}
	slowIdx, mergeIdx := -1, -1
	for i, name := range order {
		switch name {
		case "slow":
			slowIdx = i
		case "merge":
			mergeIdx = i
		}
	}
	if slowIdx < 0 || mergeIdx <= slowIdx {
		t.Errorf("BUG: merge before slow branch. merge=%d, slow=%d", mergeIdx, slowIdx)
	} else {
		t.Log("DAG slow-branch merge: merge correctly waited for slow branch")
	}
}
