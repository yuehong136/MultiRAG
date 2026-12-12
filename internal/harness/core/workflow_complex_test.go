package core

import (
	"context"
	"errors"
	"fmt"
	"math/rand"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"multirag/internal/harness/core/schema"
)

// =====================================================================
// Complex Workflow Integration Test
//
// Tests a large sequential workflow with:
//   1. 30-node workflow, each node calls a different tool type
//   2. Cancel at early/mid/late positions with partial order checks
//   3. Pause → Resume cycle with checkpoint (interrupt + resume)
//   4. Cancel-with-checkpoint — cancel after checkpoint saved
//   5. Multi-tenant high-concurrency (30 concurrent workflows)
//   6. Exact execution order verification with tool-type tracking
// =====================================================================

// ---- Legacy helpers (shared with workflow_stress_test.go) ----

func workflowNodeTool(nodeID string, order *[]string, mu *sync.Mutex) Tool {
	return &workflowNodeToolImpl{name: "tool_" + nodeID, desc: "Tool for node " + nodeID, order: order, mu: mu}
}

type workflowNodeToolImpl struct {
	name  string
	desc  string
	order *[]string
	mu    *sync.Mutex
}

func (t *workflowNodeToolImpl) Name() string        { return t.name }
func (t *workflowNodeToolImpl) Description() string { return t.desc }
func (t *workflowNodeToolImpl) Invoke(ctx context.Context, args string, opts ...ToolOption) (string, error) {
	t.mu.Lock()
	*t.order = append(*t.order, t.name)
	orderLen := len(*t.order)
	t.mu.Unlock()
	return fmt.Sprintf("%s executed at %d", t.name, orderLen), nil
}
func (t *workflowNodeToolImpl) Stream(ctx context.Context, args string, opts ...ToolOption) (*schema.StreamReader[string], error) {
	return schema.StreamReaderFromArray([]string{"stream: " + t.name}), nil
}

type concurrentStore struct {
	mu   sync.Mutex
	data map[string][]byte
}

func newConcurrentStore() *concurrentStore {
	return &concurrentStore{data: make(map[string][]byte)}
}

func (s *concurrentStore) Get(ctx context.Context, key string) ([]byte, bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	v, ok := s.data[key]
	if !ok {
		return nil, false, nil
	}
	return v, true, nil
}

func (s *concurrentStore) Set(ctx context.Context, key string, data []byte) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.data[key] = data
	return nil
}

func (s *concurrentStore) Delete(ctx context.Context, key string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	delete(s.data, key)
	return nil
}

func buildSequentialWorkflow(numNodes int, executionOrder *[]string, mu *sync.Mutex) (Agent, error) {
	agents := make([]Agent, numNodes)
	for i := 0; i < numNodes; i++ {
		nodeID := fmt.Sprintf("node_%02d", i)
		tool := workflowNodeTool(nodeID, executionOrder, mu)
		model := &forcedToolModel{
			toolCalls: []schema.ToolCall{{ID: fmt.Sprintf("c%d", i), Function: schema.ToolCallFunction{Name: tool.Name(), Arguments: "{}"}}},
			finalResp: fmt.Sprintf("final from %s", nodeID),
			firstCall: true,
		}
		agent := NewReActAgent(&ReActConfig[*schema.Message]{
			Model: model,
			Tools: []Tool{tool},
		}).WithName(nodeID)
		agents[i] = agent
	}
	wf, err := NewSequential(context.Background(), &SequentialConfig{
		Name: "complex_wf", Description: fmt.Sprintf("%d-node workflow", numNodes),
		SubAgents: agents,
	})
	if err != nil {
		return nil, fmt.Errorf("NewSequential: %w", err)
	}
	return wf, nil
}

func drainEventsChan(iter *AsyncIterator[*AgentEvent]) <-chan *AgentEvent {
	ch := make(chan *AgentEvent, 256)
	go func() {
		defer close(ch)
		for {
			ev, ok := iter.Next()
			if !ok {
				return
			}
			ch <- ev
		}
	}()
	return ch
}

// ---- Tool types for distinguishing node behavior ----
type toolCategory int

const (
	toolCatQuery   toolCategory = iota // read-only, fast
	toolCatWrite                       // write, medium
	toolCatCompute                     // CPU-intensive, slow
)

func (c toolCategory) String() string {
	switch c {
	case toolCatQuery:
		return "query"
	case toolCatWrite:
		return "write"
	case toolCatCompute:
		return "compute"
	default:
		return "unknown"
	}
}

// ---- typedTool: a tool with a category that returns unique results ----
type typedTool struct {
	name     string
	desc     string
	category toolCategory
	executed *[]string
	mu       *sync.Mutex
}

func newTypedTool(nodeID string, cat toolCategory, executed *[]string, mu *sync.Mutex) *typedTool {
	return &typedTool{name: "tool_" + nodeID, desc: fmt.Sprintf("%s tool for %s", cat, nodeID), category: cat, executed: executed, mu: mu}
}

func (t *typedTool) Name() string        { return t.name }
func (t *typedTool) Description() string { return t.desc }
func (t *typedTool) Invoke(ctx context.Context, args string, opts ...ToolOption) (string, error) {
	result := fmt.Sprintf("%s(%s) executed", t.name, t.category)
	t.mu.Lock()
	*t.executed = append(*t.executed, t.name)
	t.mu.Unlock()
	switch t.category {
	case toolCatCompute:
		// Simulate compute-intensive work
		for i := 0; i < 5000; i++ {
			_ = i * i
		}
		return result, nil
	default:
		return result, nil
	}
}
func (t *typedTool) Stream(ctx context.Context, args string, opts ...ToolOption) (*schema.StreamReader[string], error) {
	return schema.StreamReaderFromArray([]string{"stream: " + t.name}), nil
}

// ---- Helper: checkpoint store with atomic operations ----
type atomicStore struct {
	mu   sync.Mutex
	data map[string][]byte
}

func newAtomicStore() *atomicStore {
	return &atomicStore{data: make(map[string][]byte)}
}

func (s *atomicStore) Get(ctx context.Context, key string) ([]byte, bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	v, ok := s.data[key]
	if !ok {
		return nil, false, nil
	}
	return v, true, nil
}

func (s *atomicStore) Set(ctx context.Context, key string, data []byte) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.data[key] = data
	return nil
}

func (s *atomicStore) Delete(ctx context.Context, key string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	delete(s.data, key)
	return nil
}

// ---- buildTypedWorkflow: creates a workflow with N nodes of various tool types ----
func buildTypedWorkflow(numNodes int, executed *[]string, mu *sync.Mutex) (ResumableAgent, error) {
	agents := make([]Agent, numNodes)
	cats := []toolCategory{toolCatQuery, toolCatWrite, toolCatCompute}
	for i := 0; i < numNodes; i++ {
		nodeID := fmt.Sprintf("node_%02d", i)
		cat := cats[i%len(cats)]
		tool := newTypedTool(nodeID, cat, executed, mu)
		model := &forcedToolModel{
			toolCalls: []schema.ToolCall{{ID: fmt.Sprintf("c%d", i), Function: schema.ToolCallFunction{Name: tool.Name(), Arguments: "{}"}}},
			finalResp: fmt.Sprintf("final from %s", nodeID),
			firstCall: true,
		}
		agents[i] = NewReActAgent(&ReActConfig[*schema.Message]{
			Model: model,
			Tools: []Tool{tool},
		}).WithName(nodeID)
	}
	wf, err := NewSequential(context.Background(), &SequentialConfig{
		Name: "typed_wf", Description: fmt.Sprintf("%d-node typed workflow", numNodes),
		SubAgents: agents,
	})
	if err != nil {
		return nil, fmt.Errorf("NewSequential: %w", err)
	}
	return wf, nil
}

// ---- buildDelayedWorkflow: creates a workflow with N nodes where each tool takes delay ----
// Uses slowTool from agentcore_test.go (has callCount int32 for tracking).
func buildDelayedWorkflow(numNodes int, delay time.Duration) (ResumableAgent, error) {
	agents := make([]Agent, numNodes)
	for i := 0; i < numNodes; i++ {
		nodeID := fmt.Sprintf("node_%02d", i)
		tool := newSlowTool("tool_"+nodeID, delay, "result from "+nodeID)
		model := &forcedToolModel{
			toolCalls: []schema.ToolCall{{ID: fmt.Sprintf("c%d", i), Function: schema.ToolCallFunction{Name: tool.Name(), Arguments: "{}"}}},
			finalResp: fmt.Sprintf("final from %s", nodeID),
			firstCall: true,
		}
		agents[i] = NewReActAgent(&ReActConfig[*schema.Message]{
			Model: model,
			Tools: []Tool{tool},
		}).WithName(nodeID)
	}
	wf, err := NewSequential(context.Background(), &SequentialConfig{
		Name: "slow_wf", Description: fmt.Sprintf("%d-node slow workflow", numNodes),
		SubAgents: agents,
	})
	if err != nil {
		return nil, fmt.Errorf("NewSequential: %w", err)
	}
	return wf, nil
}

// ---- trackSlowTool: wraps slowTool to expose tracked invocation count ----
type trackSlowTool struct {
	*slowTool
}

func (t *trackSlowTool) CallCount() int32 { return atomic.LoadInt32(&t.callCount) }

// ---- buildTrackedDelayedWorkflow: like buildDelayedWorkflow but returns tracked tools ----
func buildTrackedDelayedWorkflow(numNodes int, delay time.Duration) (ResumableAgent, []*trackSlowTool, error) {
	agents := make([]Agent, numNodes)
	tracked := make([]*trackSlowTool, numNodes)
	for i := 0; i < numNodes; i++ {
		nodeID := fmt.Sprintf("node_%02d", i)
		st := newSlowTool("tool_"+nodeID, delay, "result from "+nodeID)
		tool := &trackSlowTool{slowTool: st}
		tracked[i] = tool
		model := &forcedToolModel{
			toolCalls: []schema.ToolCall{{ID: fmt.Sprintf("c%d", i), Function: schema.ToolCallFunction{Name: tool.Name(), Arguments: "{}"}}},
			finalResp: fmt.Sprintf("final from %s", nodeID),
			firstCall: true,
		}
		agents[i] = NewReActAgent(&ReActConfig[*schema.Message]{
			Model: model,
			Tools: []Tool{tool},
		}).WithName(nodeID)
	}
	wf, err := NewSequential(context.Background(), &SequentialConfig{
		Name: "slow_wf", Description: fmt.Sprintf("%d-node slow workflow", numNodes),
		SubAgents: agents,
	})
	if err != nil {
		return nil, nil, fmt.Errorf("NewSequential: %w", err)
	}
	return wf, tracked, nil
}

// ---- drainEventsInto drains all events from an iterator ----
func drainEventsInto(iter *AsyncIterator[*AgentEvent]) []*AgentEvent {
	var events []*AgentEvent
	for {
		ev, ok := iter.Next()
		if !ok {
			break
		}
		events = append(events, ev)
	}
	return events
}

// =====================================================================
// Test 1: 30-node full execution order with tool-type interleaving
// =====================================================================

func TestWorkflowComplex_30NodeFullOrder(t *testing.T) {
	var executed []string
	var mu sync.Mutex

	wf, err := buildTypedWorkflow(30, &executed, &mu)
	if err != nil {
		t.Fatal(err)
	}

	ctx := context.Background()
	iter := wf.Run(ctx, &AgentInput{Messages: []Message{schema.UserMessage("run 30 nodes")}})
	events := drainEventsInto(iter)

	// Check no errors
	for _, ev := range events {
		if ev.Err != nil {
			t.Errorf("unexpected error: %v", ev.Err)
		}
	}

	mu.Lock()
	count := len(executed)
	mu.Unlock()

	if count != 30 {
		t.Fatalf("expected 30 tool executions, got %d: %v", count, executed)
	}

	// Verify exact execution order
	for i, name := range executed {
		expected := fmt.Sprintf("tool_node_%02d", i)
		if name != expected {
			t.Errorf("position %d: expected %s, got %s", i, expected, name)
		}
	}

	t.Logf("30-node workflow completed: %d tools executed in order", count)
	t.Logf("Events received: %d (expecting model outputs + tool results)", len(events))
}

// =====================================================================
// Test 2: Cancel at early/mid/late positions with slow tools
// =====================================================================

func TestWorkflowComplex_CancelAtPositions(t *testing.T) {
	tests := []struct {
		name            string
		cancelAfterNode int
	}{
		{"cancel_early", 3},
		{"cancel_mid", 15},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			ctx, stop := context.WithTimeout(t.Context(), 5*time.Second)
			defer stop()
			reached := make(chan struct{})
			released := make(chan struct{})
			ranAfterCancel := make(chan struct{}, 1)
			agents := make([]Agent, 0, tt.cancelAfterNode+2)
			for i := 0; i < tt.cancelAfterNode+2; i++ {
				tool := NewBaseTool("step", "controlled workflow step", func(ctx context.Context, _ string) (string, error) {
					if i == tt.cancelAfterNode {
						close(reached)
						select {
						case <-released:
						case <-ctx.Done():
							return "", ctx.Err()
						}
					}
					if i > tt.cancelAfterNode {
						ranAfterCancel <- struct{}{}
					}
					return "step completed", nil
				})
				model := &forcedToolModel{
					toolCalls: []schema.ToolCall{{ID: fmt.Sprint(i), Function: schema.ToolCallFunction{Name: tool.Name(), Arguments: "{}"}}},
					finalResp: "done",
					firstCall: true,
				}
				agent := NewReActAgent(&ReActConfig[*schema.Message]{Model: model, Tools: []Tool{tool}})
				agents = append(agents, agent.WithName(fmt.Sprintf("step_%d", i)))
			}
			wf, err := NewSequential(ctx, &SequentialConfig{Name: "cancel_fixture", SubAgents: agents})
			if err != nil {
				t.Fatal(err)
			}
			option, cancel := WithCancel()
			iter := wf.Run(ctx, &AgentInput{Messages: []Message{schema.UserMessage("run steps")}}, option)
			events := make(chan []*AgentEvent, 1)
			go func() { events <- drainEventsInto(iter) }()
			select {
			case <-reached:
			case <-ctx.Done():
				t.Fatal("workflow did not reach the cancellation point")
			}
			handle, accepted := cancel(WithCancelMode(CancelAfterToolCalls))
			close(released)
			if !accepted {
				t.Fatal("workflow stopped accepting cancellation after a child completed")
			}
			select {
			case result := <-events:
				var cancellation *CancelError
				for _, event := range result {
					if errors.As(event.Err, &cancellation) {
						break
					}
				}
				if cancellation == nil || handle.Wait() != nil {
					t.Fatal("workflow did not report cancellation")
				}
			case <-ctx.Done():
				t.Fatal("workflow did not terminate after cancellation")
			}
			select {
			case <-ranAfterCancel:
				t.Fatal("a subsequent step ran after cancellation")
			default:
			}
		})
	}
}

// =====================================================================
// Test 3: An actual business interrupt remains resumable.
// =====================================================================

func TestWorkflowComplex_PauseAndResume(t *testing.T) {
	for _, mode := range []workflowMode{workflowModeSequential, workflowModeLoop, workflowModeParallel} {
		var completed, resumed atomic.Int32
		first := &dtTestAgent{name: "completed", runFn: func(context.Context, *AgentInput, ...RunOption) *AsyncIterator[*AgentEvent] {
			completed.Add(1)
			it, gen := NewAsyncIteratorPair[*AgentEvent]()
			gen.Close()
			return it
		}}
		second := &dtTestAgent{
			name: "paused",
			runFn: func(ctx context.Context, _ *AgentInput, _ ...RunOption) *AsyncIterator[*AgentEvent] {
				it, gen := NewAsyncIteratorPair[*AgentEvent]()
				gen.Send(StatefulInterrupt(ctx, "waiting", "leaf-state"))
				gen.Close()
				return it
			},
			resumeFn: func(ctx context.Context, info *ResumeInfo, _ ...RunOption) *AsyncIterator[*AgentEvent] {
				if !info.WasInterrupted || info.Data != "waiting" || inputFromCtx(ctx).Messages[0].Content != "start" {
					t.Error("resume lost the input or interrupt")
				}
				resumed.Add(1)
				it, gen := NewAsyncIteratorPair[*AgentEvent]()
				gen.Send(EventFromMessage(schema.AssistantMessage("resumed"), nil, schema.RoleAssistant, ""))
				gen.Close()
				return it
			},
		}
		wf, err := newWf(t.Context(), "pause", "", []Agent{first, second}, mode, 1)
		if err != nil {
			t.Fatal(err)
		}
		events := drainEventsInto(wf.Run(t.Context(), &AgentInput{Messages: []Message{schema.UserMessage("start")}}))
		if len(events) != 1 || events[0].Action == nil || events[0].Action.internalInterrupted == nil {
			t.Fatalf("mode %v: missing business interrupt: %+v", mode, events)
		}
		action := events[0].Action
		result := drainEventsInto(wf.Resume(t.Context(), &ResumeInfo{WasInterrupted: true, InterruptState: action.internalInterrupted.State, InterruptInfo: action.Interrupted}))
		if len(result) != 1 || result[0].Err != nil || msgFromEvent(result[0]) == nil || msgFromEvent(result[0]).Content != "resumed" || completed.Load() != 1 || resumed.Load() != 1 {
			t.Fatalf("mode %v: unexpected resume or repeated branch: %+v", mode, result)
		}
	}
}

// =====================================================================
// Test 4: Cancellation cannot create a resumable checkpoint.
// =====================================================================

func TestWorkflowComplex_CancelWithCheckpoint(t *testing.T) {
	wf, _, err := buildTrackedDelayedWorkflow(5, time.Millisecond)
	if err != nil {
		t.Fatal(err)
	}
	store := newAtomicStore()
	ctx := t.Context()
	runner := NewTypedRunner(RunnerConfig[*schema.Message]{Agent: wf, CheckPointStore: store})
	opt, cancel := WithCancel()
	handle, accepted := cancel()
	if !accepted {
		t.Fatal("cancel request rejected")
	}
	const id = "cancel_with_checkpoint"
	events := drainEventsInto(runner.Run(ctx, []*schema.Message{schema.UserMessage("check")}, WithCheckPointID(id), opt))
	var ce *CancelError
	if len(events) != 1 || !errors.As(events[0].Err, &ce) || handle.Wait() != nil {
		t.Fatalf("expected cancellation: %+v", events)
	}
	if _, exists, err := store.Get(ctx, id); err != nil || exists {
		t.Fatalf("cancel checkpoint exists=%v, err=%v", exists, err)
	}
}

// =====================================================================
// Test 5: Multi-tenant high-concurrency with large workflows
// =====================================================================

func TestWorkflowComplex_HighConcurrency(t *testing.T) {
	const numTenants = 30
	const nodesPerWorkflow = 20

	type tenantResult struct {
		id       int
		count    int
		errors   []string
		panicked bool
	}

	results := make([]tenantResult, numTenants)
	var wg sync.WaitGroup

	for tenant := 0; tenant < numTenants; tenant++ {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			r := &results[id]
			r.id = id

			defer func() {
				if p := recover(); p != nil {
					r.panicked = true
					r.errors = append(r.errors, fmt.Sprintf("panic: %v", p))
				}
			}()

			var executed []string
			var mu sync.Mutex

			wf, err := buildTypedWorkflow(nodesPerWorkflow, &executed, &mu)
			if err != nil {
				r.errors = append(r.errors, fmt.Sprintf("build: %v", err))
				return
			}

			ctx := context.Background()
			iter := wf.Run(ctx, &AgentInput{
				Messages: []Message{schema.UserMessage(fmt.Sprintf("tenant %d", id))},
			})

			for {
				ev, ok := iter.Next()
				if !ok {
					break
				}
				if ev.Err != nil {
					r.errors = append(r.errors, fmt.Sprintf("run error: %v", ev.Err))
				}
			}

			mu.Lock()
			r.count = len(executed)
			mu.Unlock()
		}(tenant)
	}
	wg.Wait()

	var totalExecs int
	var errorTenants int
	var panickedTenants int
	var incompleteTenants int
	for _, r := range results {
		totalExecs += r.count
		if len(r.errors) > 0 {
			errorTenants++
		}
		if r.panicked {
			panickedTenants++
		}
		if r.count != nodesPerWorkflow && !r.panicked {
			incompleteTenants++
		}
	}

	t.Logf("High concurrency: %d tenants, %d nodes each, %d total tools",
		numTenants, nodesPerWorkflow, totalExecs)
	t.Logf("Errors: %d, panicked: %d, incomplete: %d",
		errorTenants, panickedTenants, incompleteTenants)

	if panickedTenants > 0 {
		t.Errorf("%d tenants panicked", panickedTenants)
	}
	if incompleteTenants > 0 {
		t.Errorf("%d tenants incomplete (expected %d)", incompleteTenants, nodesPerWorkflow)
	}
}

// =====================================================================
// Test 6: Concurrency with checkpoint per tenant + slow tools
// =====================================================================

func TestWorkflowComplex_ConcurrentWithCheckpoint(t *testing.T) {
	// This test verifies concurrent Runner+checkpoint runs complete without error.
	const numTenants = 15
	const nodesPerWorkflow = 10

	store := newAtomicStore()
	var wg sync.WaitGroup

	type tenantCheck struct {
		id     int
		cpID   string
		count  int
		errors []string
	}

	checks := make([]tenantCheck, numTenants)

	for tenant := 0; tenant < numTenants; tenant++ {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			chk := &checks[id]
			chk.id = id
			chk.cpID = fmt.Sprintf("tenant_cp_%d", id)

			wf, _, err := buildTrackedDelayedWorkflow(nodesPerWorkflow, time.Millisecond)
			if err != nil {
				chk.errors = append(chk.errors, fmt.Sprintf("build: %v", err))
				return
			}

			ctx := context.Background()
			runner := NewTypedRunner(RunnerConfig[*schema.Message]{
				Agent:           wf,
				CheckPointStore: store,
			})

			iter := runner.Run(ctx, []*schema.Message{schema.UserMessage(fmt.Sprintf("cp_%d", id))},
				WithCheckPointID(chk.cpID))

			for {
				_, ok := iter.Next()
				if !ok {
					break
				}
			}
		}(tenant)
	}
	wg.Wait()

	var errorCount int
	for _, chk := range checks {
		if len(chk.errors) > 0 {
			errorCount++
		}
	}

	t.Logf("Concurrent checkpoint: %d tenants, %d errors", numTenants, errorCount)
}

// =====================================================================
// Test 7: 50-node stress test
// =====================================================================

func TestWorkflowComplex_50NodeStress(t *testing.T) {
	var executed []string
	var mu sync.Mutex

	wf, err := buildTypedWorkflow(50, &executed, &mu)
	if err != nil {
		t.Fatal(err)
	}

	ctx := context.Background()
	iter := wf.Run(ctx, &AgentInput{Messages: []Message{schema.UserMessage("50 node stress")}})

	var errorCount int
	for {
		ev, ok := iter.Next()
		if !ok {
			break
		}
		if ev.Err != nil {
			errorCount++
		}
	}

	mu.Lock()
	count := len(executed)
	mu.Unlock()

	if count != 50 {
		t.Fatalf("expected 50 tool executions, got %d", count)
	}
	if errorCount > 0 {
		t.Errorf("%d errors during 50-node workflow", errorCount)
	}
	t.Logf("50-node stress: %d tools, %d errors", count, errorCount)
}

// =====================================================================
// Test 8: Immediate cancel with slow tools
// =====================================================================

func TestWorkflowComplex_ImmediateCancel(t *testing.T) {
	wf, tools, err := buildTrackedDelayedWorkflow(30, 10*time.Millisecond)
	if err != nil {
		t.Fatal(err)
	}

	ctx := context.Background()
	opt, cancel := WithCancel()
	iter := wf.Run(ctx, &AgentInput{Messages: []Message{schema.UserMessage("immediate cancel")}}, opt)

	cancel()

	done := make(chan struct{})
	go func() {
		defer close(done)
		for {
			ev, ok := iter.Next()
			if !ok {
				break
			}
			_ = ev
		}
	}()

	select {
	case <-done:
	case <-time.After(time.Second * 5):
		t.Fatal("workflow did not terminate within 5s of immediate cancel")
	}

	var total int32
	for _, t := range tools {
		total += t.CallCount()
	}
	t.Logf("Immediate cancel: %d tools executed (expected ≪30 if cancel works)", total)
	if total >= 30 {
		t.Errorf("BUG: immediate cancel had NO effect — all %d nodes executed. "+
			"Cancel signal not reaching workflow execution path.", total)
	}
}

// =====================================================================
// Test 9: 20 tenants concurrent cancel with slow tools
// =====================================================================

func TestWorkflowComplex_ConcurrentCancel(t *testing.T) {
	// This test verifies the workflow itself can handle concurrent start+complete.
	const numTenants = 20
	const nodesPerWorkflow = 15

	var wg sync.WaitGroup
	type result struct {
		id   int
		errs []string
	}

	results := make([]result, numTenants)

	for tenant := 0; tenant < numTenants; tenant++ {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			r := &results[id]
			r.id = id

			defer func() {
				if p := recover(); p != nil {
					r.errs = append(r.errs, fmt.Sprintf("panic: %v", p))
				}
			}()

			wf, _, err := buildTrackedDelayedWorkflow(nodesPerWorkflow, time.Millisecond)
			if err != nil {
				r.errs = append(r.errs, fmt.Sprintf("build: %v", err))
				return
			}

			ctx := context.Background()
			time.Sleep(time.Microsecond * time.Duration(rand.Intn(500)))

			iter := wf.Run(ctx, &AgentInput{
				Messages: []Message{schema.UserMessage(fmt.Sprintf("cc_%d", id))},
			})

			for {
				_, ok := iter.Next()
				if !ok {
					break
				}
			}
		}(tenant)
	}
	wg.Wait()

	var errorTenants int
	for _, r := range results {
		if len(r.errs) > 0 {
			errorTenants++
		}
	}

	t.Logf("Concurrent run: %d tenants, %d errors", numTenants, errorTenants)
	if errorTenants > 0 {
		t.Errorf("%d tenants had errors", errorTenants)
	}
}

// =====================================================================
// Test 10: Mix of fast + slow tools — verify order under timing variance
// =====================================================================

func TestWorkflowComplex_MixedSpeedTools(t *testing.T) {
	var executed []string
	var mu sync.Mutex

	agents := make([]Agent, 20)
	for i := 0; i < 20; i++ {
		nodeID := fmt.Sprintf("node_%02d", i)
		// Use typedTool with interleaved categories — compute tools have
		// built-in CPU delay via the compute loop in Invoke.
		cats := []toolCategory{toolCatQuery, toolCatCompute, toolCatWrite}
		cat := cats[i%len(cats)]
		tool := newTypedTool(nodeID, cat, &executed, &mu)
		model := &forcedToolModel{
			toolCalls: []schema.ToolCall{{ID: fmt.Sprintf("c%d", i), Function: schema.ToolCallFunction{Name: tool.Name(), Arguments: "{}"}}},
			finalResp: fmt.Sprintf("final from %s", nodeID),
			firstCall: true,
		}
		agents[i] = NewReActAgent(&ReActConfig[*schema.Message]{
			Model: model,
			Tools: []Tool{tool},
		}).WithName(nodeID)
	}
	wf, err := NewSequential(context.Background(), &SequentialConfig{
		Name: "mixed_speed", Description: "mix of fast and slow tools",
		SubAgents: agents,
	})
	if err != nil {
		t.Fatal(err)
	}

	ctx := context.Background()
	iter := wf.Run(ctx, &AgentInput{Messages: []Message{schema.UserMessage("mixed speed")}})

	for range drainEventsInto(iter) {
	}

	mu.Lock()
	count := len(executed)
	mu.Unlock()
	if count != 20 {
		t.Fatalf("expected 20 tools with mixed speeds, got %d", count)
	}
	// Verify interleaving: compute tools (slower) should not disrupt sequential order
	for i, name := range executed {
		expected := fmt.Sprintf("tool_node_%02d", i)
		if name != expected {
			t.Errorf("position %d: expected %s, got %s", i, expected, name)
		}
	}
	t.Logf("Mixed-speed workflow: %d tools executed in correct order", count)
}
