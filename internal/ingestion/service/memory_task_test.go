package service

import (
	"context"
	"errors"
	"testing"
	"time"

	"multirag/internal/common"
)

type memoryTaskProbe struct {
	run func(context.Context, string) (bool, error)
}

func (p memoryTaskProbe) HandleSaveToMemoryTask(ctx context.Context, id string) (bool, error) {
	return p.run(ctx, id)
}
func (p memoryTaskProbe) ReconcileMemoryTasks(context.Context, int) error { return nil }

func TestMemoryDeliveryHeartbeatAndRecovery(t *testing.T) {
	e := NewIngestor("probe", 1)
	defer e.cancel()
	e.heartbeatInterval = time.Millisecond
	for _, outcome := range []string{"saved", "retry", "panic"} {
		first := newFakeHandle("opaque", common.TaskTypeMemory)
		duplicate := newFakeHandle("opaque", common.TaskTypeMemory)
		e.memory = memoryTaskProbe{run: func(ctx context.Context, id string) (bool, error) {
			if id != "opaque" || ctx.Err() != nil {
				t.Fatal("misrouted memory delivery")
			}
			end := time.Now().Add(2 * time.Second)
			for first.inProgress.Load() == 0 && time.Now().Before(end) {
				time.Sleep(time.Millisecond)
			}
			switch outcome {
			case "retry":
				return false, errors.New("durable task store unavailable")
			case "panic":
				panic("private failure")
			}
			return true, nil
		}}
		e.processMessage(first)
		e.processMessage(duplicate)
		if duplicate.acks.Load() != 0 || duplicate.nacks.Load() != 0 || duplicate.inProgress.Load() == 0 || len(e.taskChan) != 1 {
			t.Fatal("duplicate settled the original")
		}
		e.executeTask(<-e.taskChan)
		if first.inProgress.Load() == 0 || first.acks.Load()+first.nacks.Load() != 1 || (first.acks.Load() == 1) != (outcome == "saved") || len(e.currentTasks) != 0 {
			t.Fatal("claim or heartbeat not released", outcome)
		}
	}
	e.cancel()
	late := newFakeHandle("late", common.TaskTypeMemory)
	e.processMessage(late)
	if late.nacks.Load() != 1 || len(e.taskChan) != 0 {
		t.Fatal("stopped worker consumed a task")
	}
}
