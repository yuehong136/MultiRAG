package service

import (
	"context"
	"errors"
	"testing"
	"time"

	"multirag/internal/common"
	"multirag/internal/engine"
	"multirag/internal/entity"
	"multirag/internal/ingestion/testutil"
)

type retryQueue struct {
	engine.MessageQueue
	attempts int
	worker   *Ingestor
	handle   common.TaskHandle
}

func (q *retryQueue) GetMessages(int) ([]common.TaskHandle, error) {
	q.attempts++
	switch q.attempts {
	case 1:
		return nil, errors.New("transient fetch")
	case 2:
		return []common.TaskHandle{q.handle}, nil
	default:
		q.worker.cancel()
		return nil, nil
	}
}
func TestConsumerRecoversAfterFetchError(t *testing.T) {
	e := NewIngestor("retry", 1)
	h := newFakeHandle("foreign", "unrelated")
	q := &retryQueue{worker: e, handle: h}
	if err := e.consume(q); err != nil {
		t.Fatal(err)
	}
	if q.attempts != 3 || h.acks.Load() != 1 || e.activeWorkers.Load() != 0 {
		t.Fatalf("consumer failed to recover or drain: %+v", q)
	}
}

func TestIngestorDrainsDeliveriesOnShutdown(t *testing.T) {
	db := testutil.SetupTestDB(t)
	defer testutil.ReplaceDBForTest(t, db)()
	_, _, _, taskID := testutil.SeedTestData(t, db, testutil.WithPipelineID("pipeline-1"))
	e := NewIngestor("stop", 1)
	e.started.Store(true)
	e.startWorkerPool()
	e.startWorkerPool()
	started := make(chan struct{})
	release := make(chan struct{})
	e.runDocumentTask = func(context.Context, *entity.IngestionTask) error { close(started); <-release; return context.Canceled }
	h := newFakeHandle(taskID, common.TaskTypeIngestionTask)
	e.processMessage(h)
	select {
	case <-started:
	case <-time.After(3 * time.Second):
		t.Fatal("worker did not start")
	}
	if e.activeWorkers.Load() != 1 {
		t.Fatal("pool started twice")
	}
	deadline, cancel := context.WithTimeout(t.Context(), 20*time.Millisecond)
	defer cancel()
	if err := e.Stop(deadline); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("stuck worker ignored deadline: %v", err)
	}
	close(e.taskChan)
	close(release)
	e.workers.Wait()
	close(e.done)
	if err := e.Stop(t.Context()); err != nil {
		t.Fatal(err)
	}
	var stored entity.IngestionTask
	if err := db.First(&stored, "id=?", taskID).Error; err != nil {
		t.Fatal(err)
	}
	if h.acks.Load() != 0 || h.nacks.Load() != 1 || stored.Status != common.IngestionTaskRunning || len(e.currentTasks) != 0 {
		t.Fatalf("shutdown stranded task: %v, status=%s", h, stored.Status)
	}
}

func TestEmbeddedNatsDispatch(t *testing.T) {
	db := testutil.SetupTestDB(t)
	defer testutil.ReplaceDBForTest(t, db)()
	testutil.SeedTestData(t, db, testutil.WithPipelineID("pipeline-1"), testutil.WithTaskID("dispatch"))
	broker := testutil.SetupNatsEngine(t)
	if err := broker.InitConsumer(common.IngestionTaskSubject); err != nil {
		t.Fatal(err)
	}
	if err := broker.PublishTask(common.IngestionTaskSubject, []byte(`{"task_id":"dispatch","task_type":"ingestion_task"}`)); err != nil {
		t.Fatal(err)
	}
	handles, err := broker.GetMessages(1)
	if err != nil || len(handles) != 1 {
		t.Fatalf("deliveries %d err=%v", len(handles), err)
	}
	if err := handles[0].InProgress(); err != nil {
		t.Fatal(err)
	}
	e := NewIngestor("embedded", 1)
	defer e.cancel()
	e.processMessage(handles[0])
	e.runDocumentTask = func(context.Context, *entity.IngestionTask) error { return context.DeadlineExceeded }
	select {
	case tc := <-e.taskChan:
		e.executeTask(tc)
	default:
		t.Fatal("task not dispatched")
	}
	var task entity.IngestionTask
	if err := db.First(&task, "id=?", "dispatch").Error; err != nil || task.Status != common.IngestionTaskFailed {
		t.Fatalf("timeout status %s err=%v", task.Status, err)
	}
	var logs []entity.IngestionTaskLog
	if err := db.Where("task_id=?", "dispatch").Order("id").Find(&logs).Error; err != nil || len(logs) != 2 || logs[0].Checkpoint["run_count"] != float64(1) || logs[1].Checkpoint["error"] != context.DeadlineExceeded.Error() {
		t.Fatalf("run logs=%v err=%v", logs, err)
	}
}

// Exercise Start itself: invoking startWorkerPool directly cannot detect a
// nested sync.Once that deadlocks the actual service before its first fetch.
func TestIngestorStartAndStopWithJetStream(t *testing.T) {
	db := testutil.SetupTestDB(t)
	defer testutil.ReplaceDBForTest(t, db)()
	testutil.SeedTestData(t, db, testutil.WithPipelineID("pipeline-1"), testutil.WithTaskID("dispatch"))
	broker := testutil.SetupNatsEngine(t)
	if err := broker.PublishTask(common.IngestionTaskSubject, []byte(`{"task_id":"dispatch","task_type":"ingestion_task"}`)); err != nil {
		t.Fatal(err)
	}
	worker := NewIngestor("lifecycle", 1)
	worker.queue = broker
	entered := make(chan string, 1)
	worker.runDocumentTask = func(ctx context.Context, task *entity.IngestionTask) error {
		entered <- task.ID
		<-ctx.Done()
		return ctx.Err()
	}
	done := make(chan error, 1)
	go func() { done <- worker.Start() }()
	defer worker.cancel()
	select {
	case <-time.After(8 * time.Second):
		t.Fatal("ingestor blocked during startup")
	case err := <-done:
		t.Fatal("returned before delivery", err)
	case id := <-entered:
		if id != "dispatch" || worker.activeWorkers.Load() != 1 {
			t.Fatal("unexpected worker", id)
		}
	}
	if err := worker.Start(); err == nil {
		t.Fatal("duplicate Start accepted")
	}
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	if err := worker.Stop(ctx); err != nil {
		t.Fatal(err)
	}
	if err := <-done; err != nil || worker.activeWorkers.Load() != 0 || len(worker.currentTasks) != 0 || len(worker.taskChan) != 0 {
		t.Fatal("worker did not drain", err)
	}
	deliveries, err := broker.GetMessages(1)
	if err != nil || len(deliveries) != 1 || deliveries[0].GetMessage().TaskID != "dispatch" {
		t.Fatal("shutdown lost unfinished task", err)
	}
	if err := deliveries[0].Ack(); err != nil {
		t.Fatal(err)
	}
}
