package ingestion

import (
	"context"
	"errors"
	"fmt"
	"sync"

	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity"
)

type Ingestor struct {
	name             string
	maxConcurrency   int
	ctx              context.Context
	cancel           context.CancelFunc
	workers          sync.WaitGroup
	taskChan         chan *TaskContext
	ingestionTaskDAO *dao.IngestionTaskDAO
}

type TaskContext struct {
	Task       *entity.IngestionTask
	TaskHandle common.TaskHandle
}

func NewIngestor(name string, maxConcurrency int) *Ingestor {
	ctx, cancel := context.WithCancel(context.Background())
	return &Ingestor{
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
	common.Info(fmt.Sprintf("Ingestor %s consuming %s", e.name, common.IngestionTaskSubject))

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
				case e.taskChan <- &TaskContext{Task: record, TaskHandle: handle}:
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
	record := taskCtx.Task
	const failure = "ingestion task execution is not implemented"
	err := dao.DB.WithContext(e.ctx).Transaction(func(tx *gorm.DB) error {
		log := &entity.IngestionTaskLog{TaskID: record.ID, Checkpoint: entity.JSONMap{"error": failure}}
		if err := tx.Create(log).Error; err != nil {
			return err
		}
		result := tx.Model(&entity.IngestionTask{}).Where("id = ? AND status = ?", record.ID, common.IngestionTaskRunning).Update("status", common.IngestionTaskFailed)
		if result.Error != nil {
			return result.Error
		}
		if result.RowsAffected != 1 {
			return fmt.Errorf("ingestion task state changed before failure was committed")
		}
		return nil
	})
	if err != nil {
		common.Error("Persist ingestion task failure", errors.Join(err, taskCtx.TaskHandle.Nack()))
		return
	}
	if err := taskCtx.TaskHandle.Ack(); err != nil {
		common.Error("Acknowledge ingestion task failure", err)
	}
}

// Stop cancels intake. Start waits for the workers to exit before it returns.
func (e *Ingestor) Stop() {
	e.cancel()
}
