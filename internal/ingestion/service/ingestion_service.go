package service

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"time"

	"go.uber.org/zap"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity"
	taskpkg "multirag/internal/ingestion/task"

	_ "multirag/internal/ingestion/wire"
	"multirag/internal/service"

	"multirag/internal/utility"
)

type Ingestor struct {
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
		maxConcurrency = 1
	}
	ing := &Ingestor{
		id:   utility.GenerateUUID(),
		name: name, maxConcurrency: maxConcurrency, ctx: ctx, cancel: cancel,
		taskChan:             make(chan *taskpkg.TaskContext, maxConcurrency),
		ingestionTaskService: service.NewIngestionTaskService(),
	}
	ing.runDocumentTask = ing.defaultRunDocumentTask
	return ing
}

func (e *Ingestor) ID() string { return e.id }

func (e *Ingestor) Start() error {
	queue := engine.GetMessageQueueEngine()
	if queue == nil {
		return fmt.Errorf("message queue is not initialized")
	}
	if err := queue.InitConsumer(common.IngestionTaskSubject); err != nil {
		return err
	}
	common.Info(fmt.Sprintf("Ingestor %s consuming %s", e.name, common.IngestionTaskSubject), zap.String("ingestor_id", e.ID()))

	e.startWorkerPool()
	defer e.workers.Wait()
	defer e.cancel()
	for e.ctx.Err() == nil {
		tasks, err := queue.GetMessages(e.maxConcurrency)
		if err != nil {
			return err
		}
		for _, handle := range tasks {
			message := handle.GetMessage()
			if message.TaskType != common.TaskTypeIngestionTask {
				common.Warn(fmt.Sprintf("Unsupported ingestion task type: %s", message.TaskType))
				if err := handle.Ack(); err != nil {
					return err
				}
				continue
			}
			record, err := e.ingestionTaskService.StartRunning(e.ctx, message)
			if errors.Is(err, gorm.ErrRecordNotFound) || errors.Is(err, common.ErrTaskNotFound) {
				if err := handle.Ack(); err != nil {
					return err
				}
				continue
			}
			if err != nil {
				nackErr := handle.Nack()
				if e.ctx.Err() != nil {
					return nackErr
				}
				return errors.Join(fmt.Errorf("claim ingestion task: %w", err), nackErr)
			}
			switch record.Status {
			case common.IngestionTaskCompleted, common.IngestionTaskStopped, common.IngestionTaskFailed:
				if err := handle.Ack(); err != nil {
					return err
				}
			case common.IngestionTaskRunning:
				select {
				case e.taskChan <- taskpkg.NewTaskContextForScheduling(e.ctx, record, handle):
				case <-e.ctx.Done():
					return handle.Nack()
				}
			default:
				return errors.Join(fmt.Errorf("unexpected ingestion task status: %s", record.Status), handle.Nack())
			}
		}
	}
	return nil
}

func (e *Ingestor) startWorkerPool() {
	for range e.maxConcurrency {
		e.workers.Go(e.workerLoop)
	}
}

func (e *Ingestor) workerLoop() {
	for {
		select {
		case <-e.ctx.Done():
			return
		case task := <-e.taskChan:
			e.executeTask(task)
		}
	}
}

func (e *Ingestor) executeTask(taskCtx *taskpkg.TaskContext) {
	ctx, task := taskCtx.Ctx, taskCtx.IngestionTask
	if ctx == nil {
		ctx = e.ctx
	}
	if err := ctx.Err(); err != nil {
		e.finishTask(taskCtx, common.IngestionTaskStopped, nil)
		return
	}
	err := e.runDocumentTask(ctx, task)
	switch {
	case errors.Is(err, context.Canceled), errors.Is(err, context.DeadlineExceeded):
		e.finishTask(taskCtx, common.IngestionTaskStopped, nil)
	case err != nil:
		e.failTask(taskCtx, err)
	case task.Status == common.IngestionTaskCompleted:
		// The executor committed indexing receipts, counts and status together.
		if err := e.ackOrNack(taskCtx, true); err != nil {
			common.Error("acknowledge ingestion task", err)
		}
	default:
		e.finishTask(taskCtx, common.IngestionTaskCompleted, nil)
	}
}

func (e *Ingestor) defaultRunDocumentTask(ctx context.Context, record *entity.IngestionTask) error {
	task, err := taskpkg.LoadFromIngestionTask(record)
	if err != nil {
		return err
	}
	task.Ctx = ctx
	return taskpkg.NewTaskHandler(task).Handle()
}

// failTask acknowledges a permanent error only after persisting it.
func (e *Ingestor) failTask(tc *taskpkg.TaskContext, cause error) {
	e.finishTask(tc, common.IngestionTaskFailed, cause)
}

// Commit a terminal status and its failure record together. A failed commit
// must leave the delivery available for a retry, including during shutdown.
func (e *Ingestor) finishTask(tc *taskpkg.TaskContext, status string, cause error) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		// Keep the same document, dataset, task lock order as the producer.
		// A rejected or stale delivery must never mutate another tenant's row.
		record := tc.IngestionTask
		if status != common.IngestionTaskCompleted && record.Schema != nil && record.UserID != "" {
			var doc entity.Document
			err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=? AND kb_id=? AND run=? AND status=?", record.DocumentID, record.DatasetID, entity.TaskStatusRunning, "1").Take(&doc).Error
			if err == nil {
				_, accessErr := service.AuthorizeDocumentDelete(tx, record.DatasetID, record.UserID, true)
				if accessErr == nil {
					run := entity.TaskStatusFail
					if status == common.IngestionTaskStopped {
						run = entity.TaskStatusCancel
					}
					if err := tx.Model(&doc).Updates(map[string]any{"run": run, "progress": -1, "progress_msg": "Document ingestion " + status}).Error; err != nil {
						return err
					}
				} else if !errors.Is(accessErr, service.ErrDocumentDeleteForbidden) {
					return accessErr
				}
			} else if !errors.Is(err, gorm.ErrRecordNotFound) {
				return err
			}
		}
		if cause != nil {
			log := &entity.IngestionTaskLog{TaskID: tc.IngestionTask.ID, AttemptID: record.AttemptID, Checkpoint: entity.JSONMap{"error": cause.Error()}}
			if err := tx.Create(log).Error; err != nil {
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
		switch status {
		case common.IngestionTaskCompleted:
			return e.ingestionTaskService.MarkCompleted(tx, &current)
		case common.IngestionTaskStopped:
			return e.ingestionTaskService.MarkStopped(tx, &current)
		default:
			return e.ingestionTaskService.MarkFailed(tx, &current)
		}
	})
	if err != nil {
		common.Error("persist ingestion task", errors.Join(err, e.ackOrNack(tc, false)))
		return
	}
	if err = e.ackOrNack(tc, true); err != nil {
		common.Error("acknowledge ingestion task", err)
	}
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
		common.Error(fmt.Sprintf("Task %s ack/nack error", taskCtx.IngestionTask.ID), err)
	}
	return err
}

func (e *Ingestor) Stop() {
	e.cancel()
}
