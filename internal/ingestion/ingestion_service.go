package ingestion

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"sync"
	"time"

	"go.uber.org/zap"
	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity"
	"multirag/internal/ingestion/component"
	"multirag/internal/ingestion/pipeline"
	_ "multirag/internal/ingestion/wire"
	"multirag/internal/service"
	"multirag/internal/utility"
)

type Ingestor struct {
	id               string
	name             string
	maxConcurrency   int
	ctx              context.Context
	cancel           context.CancelFunc
	workers          sync.WaitGroup
	taskChan         chan *TaskContext
	ingestionTaskDAO *dao.IngestionTaskDAO
}

type TaskContext struct {
	Ctx        context.Context
	Task       *entity.IngestionTask
	TaskHandle common.TaskHandle
}

func NewIngestor(name string, maxConcurrency int) *Ingestor {
	ctx, cancel := context.WithCancel(context.Background())
	return &Ingestor{
		id:   utility.GenerateUUID(),
		name: name, maxConcurrency: maxConcurrency, ctx: ctx, cancel: cancel,
		taskChan:         make(chan *TaskContext, maxConcurrency),
		ingestionTaskDAO: dao.NewIngestionTaskDAO(),
	}
}

func (e *Ingestor) Start() error {
	queue := engine.GetMessageQueueEngine()
	if queue == nil {
		return fmt.Errorf("message queue is not initialized")
	}
	if err := queue.InitConsumer(common.IngestionTaskSubject); err != nil {
		return err
	}
	common.Info(fmt.Sprintf("Ingestor %s consuming %s", e.name, common.IngestionTaskSubject), zap.String("ingestor_id", e.id))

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
			record, err := e.ingestionTaskDAO.SetRunningByIngestor(e.ctx, message.TaskID)
			if errors.Is(err, gorm.ErrRecordNotFound) {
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
				case e.taskChan <- &TaskContext{Ctx: e.ctx, Task: record, TaskHandle: handle}:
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

func (e *Ingestor) executeTask(taskCtx *TaskContext) {
	ctx, task := taskCtx.Ctx, taskCtx.Task
	if ctx == nil {
		ctx = e.ctx
	}
	raw := defaultPipelineDSL(task)
	if len(raw) == 0 {
		e.failTask(taskCtx, errors.New("missing canonical ingestion DSL in schema.pipeline or schema.dsl"))
		return
	}
	pl, err := pipeline.NewPipelineFromDSL(raw, task.ID)
	if err != nil {
		e.failTask(taskCtx, err)
		return
	}
	ctx = component.WithTaskDocument(ctx, task.UserID, task.DatasetID, task.DocumentID, service.ResolveIngestionModel, service.EmbedIngestionChunks)
	ctx = component.WithPDFVisionModelResolver(ctx, service.ResolveIngestionPDFModel)
	_, err = pl.Run(ctx, map[string]any{"doc_id": task.DocumentID})
	if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
		e.finishTask(taskCtx, common.IngestionTaskStopped, nil)
		return
	}
	if err != nil {
		e.failTask(taskCtx, err)
		return
	}
	e.finishTask(taskCtx, common.IngestionTaskCompleted, nil)
}

func defaultPipelineDSL(task *entity.IngestionTask) []byte {
	if task != nil && task.Schema != nil {
		if raw, ok := task.Schema["pipeline"]; ok {
			switch v := raw.(type) {
			case map[string]any, entity.JSONMap:
				if encoded, err := json.Marshal(v); err == nil {
					return encoded
				}
			case []byte:
				if len(v) > 0 {
					return v
				}
			case string:
				if v != "" {
					return []byte(v)
				}
			}
		}
		if raw, ok := task.Schema["dsl"]; ok {
			switch v := raw.(type) {
			case map[string]any, entity.JSONMap:
				if encoded, err := json.Marshal(v); err == nil {
					return encoded
				}
			case []byte:
				if len(v) > 0 {
					return v
				}
			case string:
				if v != "" {
					return []byte(v)
				}
			}
		}
	}
	return nil
}

// failTask updates the task to FAILED and Acks the message
// (terminal-failure path: even on error, the message must be
// removed from the queue, otherwise the broker redelivers it
// indefinitely). This fixes the pre-existing bug that the
// placeholder sleep loop never called Ack at all (plan §8 Q3).
func (e *Ingestor) failTask(tc *TaskContext, cause error) {
	e.finishTask(tc, common.IngestionTaskFailed, cause)
}

// Commit a terminal status and its failure record together. A failed commit
// must leave the delivery available for a retry, including during shutdown.
func (e *Ingestor) finishTask(tc *TaskContext, status string, cause error) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		if cause != nil {
			log := &entity.IngestionTaskLog{TaskID: tc.Task.ID, Checkpoint: entity.JSONMap{"error": cause.Error()}}
			if err := tx.Create(log).Error; err != nil {
				return err
			}
		}
		result := tx.Model(&entity.IngestionTask{}).Where("id = ? AND status = ?", tc.Task.ID, common.IngestionTaskRunning).Update("status", status)
		if result.Error != nil {
			return result.Error
		}
		if result.RowsAffected != 1 {
			return fmt.Errorf("ingestion task state changed before completion")
		}
		return nil
	})
	if err != nil {
		common.Error("persist ingestion task", errors.Join(err, e.ackOrNack(tc, false)))
		return
	}
	if err = e.ackOrNack(tc, true); err != nil {
		common.Error("acknowledge ingestion task", err)
	}
}

func (e *Ingestor) ackOrNack(taskCtx *TaskContext, ack bool) error {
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
		common.Error(fmt.Sprintf("Task %s ack/nack error", taskCtx.Task.ID), err)
	}
	return err
}

func (e *Ingestor) Stop() {
	e.cancel()
}
