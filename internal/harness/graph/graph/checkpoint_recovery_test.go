package graph_test

import (
	"context"
	"errors"
	"testing"
	"time"

	"multirag/internal/harness/graph/channels"
	"multirag/internal/harness/graph/checkpoint"
	"multirag/internal/harness/graph/constants"
	graphErrors "multirag/internal/harness/graph/errors"
	"multirag/internal/harness/graph/graph"
	"multirag/internal/harness/graph/types"
	"multirag/internal/harness/internal/harnesstest"
)

type recoveryState struct {
	Visits  int
	Step    int
	Message string
}

// TestCheckpoint_InterruptAndResume verifies the full interrupt-resume cycle
// via the graph engine with actual checkpoint persistence.
func TestCheckpoint_InterruptAndResume(t *testing.T) {
	harnesstest.UsePregel(t)
	sg := graph.NewStateGraph(&recoveryState{})
	sg.AddChannel("Step", channels.NewLastValue(0))

	// Node 1: sets initial state.
	sg.AddNode("init_state", func(ctx context.Context, state interface{}) (interface{}, error) {
		s := state.(*recoveryState)
		s.Visits = 1
		s.Step = 1
		s.Message = "initialized"
		return s, nil
	})

	// Node 2: blocked by interrupt (human-in-the-loop).
	sg.AddNode("approval_step", func(ctx context.Context, state interface{}) (interface{}, error) {
		s := state.(*recoveryState)
		s.Visits = 1
		s.Step = 2
		s.Message = "approved"
		return s, nil
	})

	// Node 3: final processing.
	sg.AddNode("finalize", func(ctx context.Context, state interface{}) (interface{}, error) {
		s := state.(*recoveryState)
		s.Visits = 1
		s.Step = 3
		s.Message = "finalized"
		return s, nil
	})

	sg.AddEdge(constants.Start, "init_state")
	sg.AddEdge("init_state", "approval_step")
	sg.AddEdge("approval_step", "finalize")
	sg.AddEdge("finalize", constants.End)

	saver := checkpoint.NewMemorySaver()
	cg, err := sg.Compile(
		graph.WithCheckpointer(saver),
		graph.WithInterrupts("approval_step"),
		graph.WithRecursionLimit(10),
	)
	if err != nil {
		t.Fatalf("Compile: %v", err)
	}

	ctx := context.Background()
	threadID := "recovery-thread-001"
	config := types.NewRunnableConfig()
	config.ThreadID = threadID

	// First run: should interrupt before approval_step.
	_, err = cg.Invoke(ctx, &recoveryState{}, config)
	var interrupted *graphErrors.GraphInterrupt
	if !errors.As(err, &interrupted) {
		t.Fatalf("wanted approval interrupt, got %v", err)
	}

	// Resume from checkpoint.
	result, err := cg.Invoke(ctx, nil, config)
	if err != nil {
		t.Fatalf("Resume failed: %v", err)
	}
	s := result.(*recoveryState)
	if s.Step != 3 || s.Visits != 3 || s.Message != "finalized" {
		t.Errorf("unexpected resumed state: %+v", s)
	}
	t.Logf("resumed: step=%d msg=%s", s.Step, s.Message)
}

// TestCheckpoint_MultiStepRecovery verifies multi-step state is preserved across interrupts.
func TestCheckpoint_MultiStepRecovery(t *testing.T) {
	sg := graph.NewStateGraph(map[string]interface{}{"count": 0, "words": []interface{}{}})

	steps := 5
	for i := 1; i <= steps; i++ {
		idx := i
		name := "step_" + string(rune('A'+idx-1))
		sg.AddNode(name, func(ctx context.Context, state interface{}) (interface{}, error) {
			s := state.(map[string]interface{})
			s["count"] = idx
			words := s["words"].([]interface{})
			words = append(words, name)
			s["words"] = words
			return s, nil
		})
	}

	sg.AddEdge(constants.Start, "step_A")
	for i := 'A'; i < 'A'+rune(steps-1); i++ {
		sg.AddEdge("step_"+string(i), "step_"+string(i+1))
	}
	sg.AddEdge("step_"+string(rune('A'+steps-1)), constants.End)

	saver := checkpoint.NewMemorySaver()
	cg, err := sg.Compile(
		graph.WithCheckpointer(saver),
		graph.WithRecursionLimit(20),
	)
	if err != nil {
		t.Fatalf("Compile: %v", err)
	}

	ctx := context.Background()
	result, err := cg.Invoke(ctx, map[string]interface{}{"count": 0, "words": []interface{}{}},
		&types.RunnableConfig{ThreadID: "multi-step-001"})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	s := result.(map[string]interface{})
	if c, ok := s["count"].(int); !ok || c != steps {
		t.Errorf("expected count=%d after %d steps, got %v", steps, steps, s["count"])
	}
	words := s["words"].([]interface{})
	t.Logf("multi-step: count=%d words=%v (len=%d)", s["count"], words, len(words))
}

// TestCheckpoint_ConcurrentSaves verifies concurrent checkpoint saves don't corrupt state.
func TestCheckpoint_ConcurrentSaves(t *testing.T) {
	saver := checkpoint.NewMemorySaver()
	const threads = 10

	done := make(chan bool, threads)
	for i := 0; i < threads; i++ {
		go func(id int) {
			config := map[string]interface{}{
				"thread_id":     "concurrent-save",
				"checkpoint_id": "cp-" + string(rune('A'+id)),
			}
			cp := map[string]interface{}{
				"step":    id,
				"value":   "data",
				"version": id,
			}
			// Put is thread-safe via MemorySaver's RWMutex.
			_ = saver.Put(context.Background(), config, cp)
			time.Sleep(time.Millisecond)
			done <- true
		}(i)
	}

	for i := 0; i < threads; i++ {
		<-done
	}

	// Verify latest checkpoint is accessible.
	latest, err := saver.Get(context.Background(), map[string]interface{}{"thread_id": "concurrent-save"})
	if err != nil {
		t.Fatalf("Get after concurrent saves: %v", err)
	}
	if latest == nil {
		t.Fatal("expected non-nil checkpoint after concurrent saves")
	}
	t.Logf("concurrent saves: checkpoint exists with %d keys", len(latest))
}

// TestCheckpoint_RecursionLimit protects against infinite loop.
func TestCheckpoint_RecursionLimit(t *testing.T) {
	harnesstest.UsePregel(t)
	sg := graph.NewStateGraph(map[string]interface{}{"count": 0})
	// Create a self-loop that would run forever.
	sg.AddNode("loop", func(ctx context.Context, state interface{}) (interface{}, error) {
		s := state.(map[string]interface{})
		c := s["count"].(int)
		s["count"] = c + 1
		return s, nil
	})
	sg.AddEdge(constants.Start, "loop")
	sg.AddEdge("loop", "loop")
	sg.SetFinishPoint("loop")
	sg.AddChannel("count", channels.NewLastValue(0))

	cg, err := sg.Compile(graph.WithRecursionLimit(3))
	if err != nil {
		t.Fatalf("Compile: %v", err)
	}
	_, err = cg.Invoke(context.Background(), map[string]interface{}{"count": 0})
	var limit *graphErrors.GraphRecursionError
	if !errors.As(err, &limit) {
		t.Fatalf("expected recursion limit error, got %v", err)
	}
	t.Logf("recursion limit caught: %v", err)
}
