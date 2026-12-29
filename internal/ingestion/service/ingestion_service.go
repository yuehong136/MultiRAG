package service

import (
	docsvc "multirag/internal/service/document"

	"context"
	"errors"
	"fmt"
	"runtime"
	"sync"
	"sync/atomic"
	"time"

	"go.uber.org/zap"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity"
	"multirag/internal/ingestion/knowledge_compile"
	taskpkg "multirag/internal/ingestion/task"

	_ "multirag/internal/ingestion/wire"
	"multirag/internal/service"

	"multirag/internal/utility"
)

const defaultHeartbeatInterval = 10 * time.Second

type memoryTasks interface {
	HandleSaveToMemoryTask(context.Context, string) (bool, error)
	ReconcileMemoryTasks(context.Context, int) error
}

type Ingestor struct {
	memory            memoryTasks
	queue             engine.MessageQueue
	heartbeatInterval time.Duration
	started           atomic.Bool
	startOnce         sync.Once
	done              chan struct{}
	tasksMu           sync.Mutex
	currentTasks      map[string]struct{}
	activeWorkers     atomic.Int32
	cancelCheck       func(context.Context, *entity.IngestionTask) (bool, error)

	id                   string
	name                 string
	maxConcurrency       int
	ctx                  context.Context
	cancel               context.CancelFunc
	workers              sync.WaitGroup
	runDocumentTask      func(context.Context, *entity.IngestionTask) error
	taskChan             chan *taskpkg.TaskContext
	ingestionTaskService *service.IngestionTaskService
}

func NewIngestor(name string, maxConcurrency int) *Ingestor {
	ctx, cancel := context.WithCancel(context.Background())
	if maxConcurrency < 1 {
		maxConcurrency = runtime.NumCPU()
	}
	ing := &Ingestor{
		done:              make(chan struct{}),
		currentTasks:      make(map[string]struct{}),
		heartbeatInterval: defaultHeartbeatInterval,

		id:   utility.GenerateUUID(),
		name: name, maxConcurrency: maxConcurrency, ctx: ctx, cancel: cancel,
		taskChan:             make(chan *taskpkg.TaskContext, maxConcurrency),
		ingestionTaskService: service.NewIngestionTaskService(),
	}
	ing.runDocumentTask = ing.defaultRunDocumentTask
	ing.cancelCheck = ing.ingestionTaskService.CancelRequested
	return ing
}

// NewIngestorWithQueue binds an isolated broker and memory store without
// replacing the process-wide engines used by the API.
func NewIngestorWithQueue(name string, concurrency int, queue engine.MessageQueue, memories *service.MemoryService) *Ingestor {
	worker := NewIngestor(name, concurrency)
	worker.queue = queue
	worker.memory = service.NewMemoryMessageService(memories)
	return worker
}

func (e *Ingestor) ID() string { return e.id }

func (e *Ingestor) Start() error {
	if !e.started.CompareAndSwap(false, true) {
		return errors.New("ingestor already started")
	}
	defer close(e.done)
	defer e.cancel()
	if e.ctx.Err() != nil {
		return nil
	}
	queue := e.queue
	if queue == nil {
		queue = engine.GetMessageQueueEngine()
	}
	if queue == nil {
		return fmt.Errorf("message queue is not initialized")
	}
	if err := queue.InitConsumer(common.IngestionTaskSubject); err != nil {
		return err
	}
	compilationQueue, _ := queue.(engine.CompilationQueue)
	join, err := knowledgecompile.Start(e.ctx, dao.DB, compilationQueue, engine.Get())
	if err != nil {
		return err
	}
	var scan sync.WaitGroup
	if e.memory == nil {
		e.memory = service.NewMemoryMessageService(service.NewMemoryService())
	}
	if dao.DB.WithContext(e.ctx).Migrator().HasTable(&entity.MemoryTask{}) {
		scan.Go(e.reconcileMemory)
	}
	defer func() { e.cancel(); scan.Wait(); join() }()
	common.Info(fmt.Sprintf("Ingestor %s consuming %s", e.name, common.IngestionTaskSubject), zap.String("ingestor_id", e.ID()))

	return e.consume(queue)
}

// SQL is authoritative. Waking a due task twice is safe under its lease.
func (e *Ingestor) reconcileMemory() {
	ticker := time.NewTicker(15 * time.Second)
	defer ticker.Stop()
	for e.ctx.Err() == nil {
		if err := e.memory.ReconcileMemoryTasks(e.ctx, 64); err != nil && e.ctx.Err() == nil {
			common.Warn("Memory task reconciliation failed")
		}
		select {
		case <-e.ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func (e *Ingestor) consume(queue engine.MessageQueue) error {
	e.startWorkerPool()
	defer func() {
		close(e.taskChan)
		e.workers.Wait()
	}()
	for e.ctx.Err() == nil {
		tasks, err := queue.GetMessages(e.maxConcurrency)
		if err != nil {
			common.Error("consume ingestion messages", err)
			select {
			case <-time.After(time.Second):
			case <-e.ctx.Done():
				return nil
			}
			continue
		}
		for _, handle := range tasks {
			e.processMessage(handle)
		}
	}
	return nil
}

// Use both IDs. A delayed delivery for an old attempt cannot suppress an
// explicitly retried task with the same persistent ID.
func claimID(task *entity.IngestionTask) string { return task.ID + "\x00" + task.AttemptID }

func (e *Ingestor) processMessage(handle common.TaskHandle) {
	msg := handle.GetMessage()
	resolve := func(terminal bool) {
		var err error
		if terminal {
			err = handle.Ack()
		} else {
			err = handle.Nack()
		}
		if err != nil {
			common.Error(fmt.Sprintf("settle ingestion message %s", msg.TaskID), err)
		}
	}
	if msg.TaskType == common.TaskTypeMemory {
		if e.ctx.Err() != nil || e.memory == nil || msg.TaskID == "" {
			resolve(false)
			return
		}
		key := memoryClaimID(msg.TaskID)
		if !e.claimTask(key) {
			if err := handle.InProgress(); err != nil {
				common.Error("renew duplicate memory delivery", err)
			}
			return
		}
		select {
		case e.taskChan <- &taskpkg.TaskContext{Ctx: e.ctx, TaskHandle: handle}:
		default:
			e.releaseTask(key)
			resolve(false)
		}
		return
	}
	if msg.TaskType != common.TaskTypeIngestionTask {
		resolve(true)
		return
	}
	if e.ctx.Err() != nil {
		resolve(false)
		return
	}
	task, err := e.ingestionTaskService.StartRunning(e.ctx, msg)
	if errors.Is(err, gorm.ErrRecordNotFound) || errors.Is(err, common.ErrTaskNotFound) {
		resolve(true)
		return
	}
	if err != nil {
		common.Error("claim ingestion task", err)
		resolve(false)
		return
	}
	if task == nil || service.IsTerminalIngestionStatus(task.Status) {
		resolve(true)
		return
	}
	if task.Status != common.IngestionTaskRunning {
		resolve(false)
		return
	}
	key := claimID(task)
	if !e.claimTask(key) {
		// This may be the owning worker's delivery after an expired lease.
		// A premature Ack here would also settle that worker's message.
		if err := handle.InProgress(); err != nil {
			common.Error("renew duplicate ingestion delivery", err)
		}
		return
	}
	select {
	case e.taskChan <- taskpkg.NewTaskContextForScheduling(e.ctx, task, handle):
	default:
		e.releaseTask(key)
		resolve(false)
	}
}

func (e *Ingestor) startWorkerPool() {
	e.startOnce.Do(func() {
		for range e.maxConcurrency {
			e.workers.Go(e.workerLoop)
		}
	})
}
func (e *Ingestor) workerLoop() {
	e.activeWorkers.Add(1)
	defer e.activeWorkers.Add(-1)
	for tc := range e.taskChan {
		e.executeTask(tc)
	}
}

func memoryClaimID(id string) string { return "memory\x00" + id }

func (e *Ingestor) executeMemory(tc *taskpkg.TaskContext, id string) {
	defer e.releaseTask(memoryClaimID(id))
	stop := e.startHeartbeat(tc)
	ack := false
	defer func() {
		if recover() != nil {
			ack = false
			common.Warn("Memory task interrupted")
		}
		stop()
		e.ackOrNack(tc, ack)
	}()
	terminal, err := e.memory.HandleSaveToMemoryTask(tc.Ctx, id)
	ack = err == nil && terminal
}

func (e *Ingestor) executeTask(tc *taskpkg.TaskContext) {
	if tc.IngestionTask == nil && tc.TaskHandle != nil && tc.TaskHandle.GetMessage().TaskType == common.TaskTypeMemory {
		e.executeMemory(tc, tc.TaskHandle.GetMessage().TaskID)
		return
	}
	defer e.releaseTask(claimID(tc.IngestionTask))
	if tc.Ctx == nil {
		tc.Ctx = e.ctx
	}
	e.settleMessage(tc, func(ctx context.Context) bool { return e.runTask(ctx, tc) })
}

func (e *Ingestor) runTask(parent context.Context, tc *taskpkg.TaskContext) bool {
	task := tc.IngestionTask
	if e.ctx.Err() != nil {
		return false
	}
	if errors.Is(parent.Err(), context.Canceled) {
		return e.finishTask(tc, common.IngestionTaskStopped, nil)
	}
	if err := parent.Err(); err != nil {
		return e.finishTask(tc, common.IngestionTaskFailed, err)
	}
	ctx, cancel := context.WithCancel(parent)
	defer cancel()
	stopped, err := e.cancelCheck(ctx, task)
	if err != nil {
		common.Error("check task cancellation", err)
		return false
	}
	if stopped {
		return e.finishTask(tc, common.IngestionTaskStopped, nil)
	}
	if err := e.ingestionTaskService.IncrementRunCount(ctx, task); err != nil {
		common.Error("record ingestion run count", err)
		return false
	}
	done := make(chan struct{})
	go func() { defer close(done); e.pollCancel(ctx, task, cancel) }()
	defer func() { cancel(); <-done }()
	err = e.runDocumentTask(ctx, task)
	switch {
	case task.Status == common.IngestionTaskCompleted:
		// The executor committed indexing receipts, counts and status together.
		return true
	case e.ctx.Err() != nil:
		// Shutdown is not a user cancellation. Leave this attempt resumable.
		return false
	case errors.Is(err, context.DeadlineExceeded):
		return e.finishTask(tc, common.IngestionTaskFailed, err)
	case errors.Is(err, context.Canceled) || errors.Is(ctx.Err(), context.Canceled):
		return e.finishTask(tc, common.IngestionTaskStopped, nil)
	case err != nil:
		return e.finishTask(tc, common.IngestionTaskFailed, err)
	default:
		return e.finishTask(tc, common.IngestionTaskCompleted, nil)
	}
}

func (e *Ingestor) pollCancel(ctx context.Context, task *entity.IngestionTask, cancel context.CancelFunc) {
	ticker := time.NewTicker(3 * time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			stopped, err := e.cancelCheck(ctx, task)
			if err != nil {
				if ctx.Err() == nil {
					common.Error("poll ingestion cancellation", err)
				}
				continue
			}
			if stopped {
				cancel()
				return
			}
		}
	}
}

func (e *Ingestor) defaultRunDocumentTask(ctx context.Context, record *entity.IngestionTask) error {
	task, err := taskpkg.LoadFromIngestionTask(ctx, record)
	if err != nil {
		return err
	}
	task.Ctx = ctx
	executor, err := taskpkg.NewPipelineExecutor(task, task.PipelineID, 0, 0)
	if err != nil {
		return err
	}
	return executor.WithProgressSink(newProgressSink(e.ingestionTaskService, record.AttemptID)).Execute(ctx)
}

// Commit a terminal status and its failure record together. A failed commit
// must leave the delivery available for a retry, including during shutdown.
func (e *Ingestor) finishTask(tc *taskpkg.TaskContext, status string, cause error) bool {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		// Keep the same document, dataset, task lock order as the producer.
		// A rejected or stale delivery must never mutate another tenant's row.
		record := tc.IngestionTask
		var doc entity.Document
		var updateDocument bool
		if record.Schema != nil && record.UserID != "" {
			err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=? AND kb_id=? AND run=? AND status=?", record.DocumentID, record.DatasetID, entity.TaskStatusRunning, "1").Take(&doc).Error
			if err == nil {
				_, accessErr := docsvc.AuthorizeDocumentDelete(tx, record.DatasetID, record.UserID, true)
				if accessErr == nil {
					updateDocument = true
				} else if !errors.Is(accessErr, docsvc.ErrDocumentDeleteForbidden) {
					return accessErr
				}
			} else if !errors.Is(err, gorm.ErrRecordNotFound) {
				return err
			}
		}
		var current entity.IngestionTask
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=?", record.ID).Take(&current).Error; err != nil {
			return err
		}
		if current.AttemptID != record.AttemptID {
			return errors.New("superseded ingestion attempt")
		}
		if service.IsTerminalIngestionStatus(current.Status) {
			return nil
		}
		if current.Status == common.IngestionTaskStopping {
			status = common.IngestionTaskStopped
			cause = nil
		}
		if updateDocument && status != common.IngestionTaskCompleted {
			run := entity.TaskStatusFail
			if status == common.IngestionTaskStopped {
				run = entity.TaskStatusCancel
			}
			msg := "Document ingestion " + status
			if status == common.IngestionTaskStopped {
				msg = "Task stopped by user."
			}
			if errors.Is(cause, context.DeadlineExceeded) {
				msg = "Task timed out."
			}
			if doc.ProgressMsg != nil && *doc.ProgressMsg != "" {
				msg = *doc.ProgressMsg + "\n" + msg
			}
			if err := tx.Model(&doc).Updates(map[string]any{"run": run, "progress": -1, "progress_msg": msg}).Error; err != nil {
				return err
			}
		}
		if cause != nil {
			log := &entity.IngestionTaskLog{TaskID: tc.IngestionTask.ID, AttemptID: record.AttemptID, Checkpoint: entity.JSONMap{"error": cause.Error()}}
			if err := tx.Create(log).Error; err != nil {
				return err
			}
		}
		switch status {
		case common.IngestionTaskCompleted:
			return e.ingestionTaskService.MarkCompleted(ctx, tx, &current)
		case common.IngestionTaskStopped:
			return e.ingestionTaskService.MarkStopped(ctx, tx, &current)
		default:
			return e.ingestionTaskService.MarkFailed(ctx, tx, &current)
		}
	})
	if err != nil {
		common.Error("persist ingestion task", err)
	}
	return err == nil
}

func (e *Ingestor) ackOrNack(taskCtx *taskpkg.TaskContext, ack bool) error {
	if taskCtx == nil || taskCtx.TaskHandle == nil {
		return nil
	}
	var err error
	if ack {
		err = taskCtx.TaskHandle.Ack()
	} else {
		err = taskCtx.TaskHandle.Nack()
	}
	if err != nil {
		common.Error(fmt.Sprintf("Task %s ack/nack error", taskCtx.TaskHandle.GetMessage().TaskID), err)
	}
	return err
}

func (e *Ingestor) settleMessage(tc *taskpkg.TaskContext, body func(context.Context) bool) (terminal bool) {
	stop := e.startHeartbeat(tc)
	defer func() {
		if recover() != nil {
			// Do not persist arbitrary panic payloads. The terminal transaction
			// also refuses to overwrite a concurrent stop or a newer attempt.
			failure := errors.New("ingestion worker panicked")
			common.Error("run ingestion task", failure)
			e.finishTask(tc, common.IngestionTaskFailed, failure)
		}
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		settled, err := e.ingestionTaskService.DeliverySettled(ctx, tc.IngestionTask)
		if err != nil {
			common.Error("read committed ingestion status", err)
		}
		terminal = err == nil && settled
		stop()
		e.ackOrNack(tc, terminal)
	}()
	return body(tc.Ctx)
}

func (e *Ingestor) startHeartbeat(taskCtx *taskpkg.TaskContext) func() {
	if taskCtx.TaskHandle == nil || e.heartbeatInterval <= 0 {
		return func() {}
	}
	var wg sync.WaitGroup
	wg.Add(1)
	done := make(chan struct{})
	go func() {
		defer wg.Done()
		ticker := time.NewTicker(e.heartbeatInterval)
		defer ticker.Stop()
		for {
			select {
			case <-ticker.C:
				if err := taskCtx.TaskHandle.InProgress(); err != nil {
					common.Error(fmt.Sprintf("heartbeat task %s", taskCtx.TaskHandle.GetMessage().TaskID), err)
				}
			case <-done:
				return
			case <-taskCtx.Ctx.Done():
				return
			}
		}
	}()
	return func() {
		close(done)
		wg.Wait()
	}
}

func (e *Ingestor) claimTask(taskID string) bool {
	e.tasksMu.Lock()
	defer e.tasksMu.Unlock()
	if _, ok := e.currentTasks[taskID]; ok {
		return false
	}
	e.currentTasks[taskID] = struct{}{}
	return true
}

// releaseTask removes the claim so a future redelivery (after process restart)
// can re-claim the task.
func (e *Ingestor) releaseTask(taskID string) {
	e.tasksMu.Lock()
	delete(e.currentTasks, taskID)
	e.tasksMu.Unlock()
}

// Stop cancels active runs and waits until queued deliveries have been
// returned to the broker, subject to the caller's shutdown budget.
func (e *Ingestor) Stop(ctx context.Context) error {
	e.cancel()
	if !e.started.Load() {
		return nil
	}
	select {
	case <-e.done:
		return nil
	case <-ctx.Done():
		e.tasksMu.Lock()
		defer e.tasksMu.Unlock()
		return fmt.Errorf("stop with %d ingestion tasks in flight: %w", len(e.currentTasks), ctx.Err())
	}
}
