package service

import (
	"context"
	"errors"
	"fmt"
	"time"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/utility"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
)

type InvalidTaskTransitionError struct {
	TaskID string
	From   string
	To     string
}

func (e *InvalidTaskTransitionError) Error() string {
	return fmt.Sprintf("task %s status cannot transition from %s to %s", e.TaskID, e.From, e.To)
}

type TaskStatusConflictError struct {
	TaskID        string
	ExpectedFrom  string
	AttemptedTo   string
	ActualCurrent string
}

func (e *TaskStatusConflictError) Error() string {
	return fmt.Sprintf("task %s status conflict: expected %s -> %s, actual current %s", e.TaskID, e.ExpectedFrom, e.AttemptedTo, e.ActualCurrent)
}

type IngestionTaskService struct {
	userDAO             *dao.UserDAO
	ingestionTaskDAO    *dao.IngestionTaskDAO
	ingestionTaskLogDAO *dao.IngestionTaskLogDAO
	taskPublisher       TaskPublisher
}

func NewIngestionTaskService() *IngestionTaskService {
	return &IngestionTaskService{
		userDAO:             dao.NewUserDAO(),
		ingestionTaskDAO:    dao.NewIngestionTaskDAO(),
		ingestionTaskLogDAO: dao.NewIngestionTaskLogDAO(),
		taskPublisher:       NewMessageQueueTaskPublisher(),
	}
}

func (s *IngestionTaskService) SetTaskPublisher(taskPublisher TaskPublisher) {
	if taskPublisher == nil {
		return
	}
	s.taskPublisher = taskPublisher
}

func (s *IngestionTaskService) ListByUser(ctx context.Context, userID string, datasetID *string, page, pageSize int) ([]*entity.IngestionTask, error) {
	if datasetID == nil {
		return s.ingestionTaskDAO.ListByUserID(ctx, dao.DB, userID, page, pageSize)
	}
	return s.ingestionTaskDAO.ListByUserIDAndDatasetID(ctx, dao.DB, userID, *datasetID, page, pageSize)
}

// CreateForDocuments participates in the caller's transaction holding locks
// on the authorized documents and datasets. Publication failures roll back
// document changes, task creation/retry and the rest of the batch together.
func (s *IngestionTaskService) CreateForDocuments(ctx context.Context, tx *gorm.DB, tasks []*entity.IngestionTask) error {
	for _, task := range tasks {
		if _, err := s.CreateAndEnqueue(ctx, tx, task); err != nil {
			return err
		}
	}
	return nil
}

// StopForDocuments runs in the document cancellation transaction. Its caller
// has locked all selected documents. SQL rollback restores the task states
// if the subsequent document or Redis cancellation fails.
func (s *IngestionTaskService) StopForDocuments(ctx context.Context, tx *gorm.DB, datasetID string, ids []string, activeDocuments map[string]bool) error {
	present, err := dao.IngestionTablePresent(tx)
	if err != nil || !present {
		return err
	}
	var tasks []entity.IngestionTask
	active := []string{common.IngestionTaskCreated, common.IngestionTaskRunning, common.IngestionTaskStopping}
	if err := tx.WithContext(ctx).Clauses(clause.Locking{Strength: "UPDATE"}).Where("dataset_id=? AND document_id IN ? AND status IN ?", datasetID, ids, active).Order("id").Find(&tasks).Error; err != nil {
		return err
	}
	for i := range tasks {
		task := &tasks[i]
		if err := s.RequestStop(ctx, tx, task); err != nil {
			return err
		}
		// Only the worker can confirm that a running attempt has drained.
		// An unclaimed CREATED task has no worker and can stop immediately.
		activeDocuments[task.DocumentID] = true
	}
	return nil
}

func (s *IngestionTaskService) RequestStopMany(ctx context.Context, ids []string, owner *string) ([]*entity.IngestionTask, error) {
	if !common.ValidIngestionTaskIDs(ids) {
		return nil, common.ErrTaskNotFound
	}
	ordered := make([]*entity.IngestionTask, 0, len(ids))
	err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		// Match the document writer's lock order. Recheck permissions and the
		// attempt after locking so a delayed stop cannot cancel a later retry.
		before, err := s.ingestionTaskDAO.ListForChange(ctx, tx, ids, owner)
		if err != nil {
			return err
		}
		var docIDs []string
		for _, task := range before {
			if task.AttemptID != "" {
				docIDs = append(docIDs, task.DocumentID)
			}
		}
		if len(docIDs) > 0 {
			var docs []entity.Document
			if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Select("id").Where("id IN ?", docIDs).Order("id").Find(&docs).Error; err != nil {
				return err
			}
		}
		tasks, err := s.ingestionTaskDAO.ListForChange(ctx, tx.Clauses(clause.Locking{Strength: "UPDATE"}), ids, owner)
		if err != nil {
			return err
		}
		byID := make(map[string]*entity.IngestionTask, len(tasks))
		for i, task := range tasks {
			if before[i].ID != task.ID || before[i].AttemptID != task.AttemptID {
				return common.ErrTaskNotFound
			}
			active := task.Status == common.IngestionTaskCreated || task.Status == common.IngestionTaskRunning
			if owner != nil && !active && task.Status != common.IngestionTaskStopping && task.Status != common.IngestionTaskStopped {
				return common.ErrTaskStateConflict
			}
			if err := s.RequestStop(ctx, tx, task); err != nil {
				return err
			}
			if active && task.AttemptID != "" {
				if err := tx.Model(&entity.Document{}).Where("id=? AND kb_id=? AND status=? AND run=?", task.DocumentID, task.DatasetID, "1", entity.TaskStatusRunning).Updates(map[string]any{"run": entity.TaskStatusCancel, "progress": -1, "progress_msg": "Document ingestion " + task.Status}).Error; err != nil {
					return err
				}
			}
			byID[task.ID] = task
		}
		for _, id := range ids {
			ordered = append(ordered, byID[id])
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	// A notification failure may not erase the stop intent. Repeating STOP
	// republishes the message for tasks still awaiting worker confirmation.
	var failures []error
	for _, task := range ordered {
		// Preserve the legacy user API for tasks created without a queue attempt.
		if task.Status == common.IngestionTaskStopping && (owner == nil || task.AttemptID != "") {
			if err := s.enqueueTask(task.ID, "", task.AttemptID); err != nil {
				failures = append(failures, fmt.Errorf("notify ingestor for task %s: %w", task.ID, err))
			}
		}
	}
	if len(failures) > 0 {
		return nil, errors.Join(failures...)
	}
	return ordered, nil
}

func (s *IngestionTaskService) RemoveMany(ctx context.Context, tasks []string, ownerUserID *string) ([]map[string]string, error) {
	deletedTasks := make([]map[string]string, 0, len(tasks))
	if ownerUserID != nil {
		if err := s.ingestionTaskDAO.RemoveOwned(ctx, dao.DB, *ownerUserID, tasks); err != nil {
			return nil, err
		}
		for _, id := range tasks {
			deletedTasks = append(deletedTasks, map[string]string{"task_id": id, "remove": "success"})
		}
		return deletedTasks, nil
	}
	for _, taskID := range tasks {
		taskRecord := map[string]string{"task_id": taskID}
		if _, err := s.Remove(ctx, taskID, ownerUserID); err != nil {
			taskRecord["remove"] = fmt.Sprintf("fail: %s", err.Error())
		} else {
			taskRecord["remove"] = "success"
		}
		deletedTasks = append(deletedTasks, taskRecord)
	}
	return deletedTasks, nil
}

func (s *IngestionTaskService) ListAllForAdmin(ctx context.Context) ([]map[string]interface{}, error) {
	tasks, err := s.ingestionTaskDAO.GetAllTasks(ctx, dao.DB, 0, 0)
	if err != nil {
		return nil, err
	}
	rows := make([]map[string]interface{}, 0, len(tasks))
	for _, task := range tasks {
		user, err := s.userDAO.GetByTenantIDWithContext(ctx, task.UserID)
		if err != nil {
			return nil, err
		}
		row := map[string]any{"id": task.ID, "user_id": task.UserID, "user": user.Email, "document_id": task.DocumentID, "status": task.Status}
		count, step, err := taskCounters(dao.DB.WithContext(ctx), task)
		if err != nil {
			return nil, err
		}
		if count > 0 {
			row["run_count"] = count
		}
		if step >= 0 {
			row["step"] = step
		}
		row["component_total"] = task.ComponentTotal
		if task.ComponentTotal > 0 {
			agg, err := s.ingestionTaskLogDAO.AggregateProgress(ctx, dao.DB, task.ID, task.AttemptID, task.ComponentTotal)
			if err != nil {
				return nil, err
			}
			row["component_done"] = agg.Done
		}
		rows = append(rows, row)
	}
	return rows, nil
}

// StartRunning waits on the producer's dataset lock before examining a
// delivery. Old messages from a rolled-back batch or a prior retry are stale.
func (s *IngestionTaskService) StartRunning(ctx context.Context, message common.TaskMessage) (*entity.IngestionTask, error) {
	var task *entity.IngestionTask
	claimed := false
	err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		if message.DatasetCommitID != "" {
			var kb entity.Knowledgebase
			if err := tx.Select("id").Clauses(clause.Locking{Strength: "SHARE"}).Where("id=?", message.DatasetCommitID).Take(&kb).Error; err != nil {
				return err
			}
		}
		var err error
		task, err = s.getTask(ctx, tx.Clauses(clause.Locking{Strength: "UPDATE"}), message.TaskID)
		if err != nil {
			return err
		}
		if message.DatasetCommitID != "" && task.DatasetID != message.DatasetCommitID {
			return common.ErrTaskNotFound
		}
		if task.AttemptID != message.AttemptID {
			return common.ErrTaskNotFound
		}
		switch task.Status {
		case common.IngestionTaskCreated:
			claimed = true
			return s.transition(ctx, tx, task, common.IngestionTaskRunning)
		case common.IngestionTaskStopping:
			return s.transition(ctx, tx, task, common.IngestionTaskStopped)
		case common.IngestionTaskRunning, common.IngestionTaskCompleted, common.IngestionTaskStopped, common.IngestionTaskFailed:
			return nil
		default:
			return fmt.Errorf("task %s has unsupported status %s", task.ID, task.Status)
		}
	})
	if err == nil && claimed && len(task.Schema) > 0 {
		// Never acquire the document lock while holding the task lock.
		// Match only this live attempt and never reset retained history.
		db := dao.DB.WithContext(ctx)
		active := db.Model(&entity.IngestionTask{}).Select("dataset_id").Where("id=? AND document_id=? AND attempt_id=? AND status=?", task.ID, task.DocumentID, task.AttemptID, common.IngestionTaskRunning)
		result := db.Model(&entity.Document{}).Where("id=? AND kb_id=? AND status=? AND kb_id IN (?)", task.DocumentID, task.DatasetID, "1", active).
			Where("(run IS NULL OR run IN ? OR (run=? AND progress=0 AND progress_msg=?))", []string{string(entity.TaskStatusUnstart), string(entity.TaskStatusSchedule)}, entity.TaskStatusRunning, "Task is queued...").
			Updates(map[string]any{"run": entity.TaskStatusRunning, "progress": 0, "progress_msg": "", "process_begin_at": time.Now()})
		if result.Error != nil {
			common.Warn(fmt.Sprintf("Mark ingestion document running for task %s: %v", task.ID, result.Error))
		}
	}
	return task, err
}

func (s *IngestionTaskService) RequestStop(ctx context.Context, tx *gorm.DB, task *entity.IngestionTask) error {
	switch task.Status {
	case common.IngestionTaskCreated:
		return s.transition(ctx, tx, task, common.IngestionTaskStopped)
	case common.IngestionTaskRunning:
		return s.transition(ctx, tx, task, common.IngestionTaskStopping)
	default:
		return nil
	}
}

func IsTerminalIngestionStatus(status string) bool {
	return status == common.IngestionTaskCompleted || status == common.IngestionTaskFailed || status == common.IngestionTaskStopped
}

// DeliverySettled reads the committed attempt independently of worker state.
// Deleted or superseded attempts cannot perform work on a newer document.
func (s *IngestionTaskService) DeliverySettled(ctx context.Context, task *entity.IngestionTask) (bool, error) {
	var current entity.IngestionTask
	err := dao.DB.WithContext(ctx).Select("status", "attempt_id").Where("id=?", task.ID).Take(&current).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return true, nil
	}
	if err != nil {
		return false, err
	}
	return current.AttemptID != task.AttemptID || IsTerminalIngestionStatus(current.Status), nil
}

func (s *IngestionTaskService) MarkCompleted(ctx context.Context, tx *gorm.DB, task *entity.IngestionTask) error {
	if IsTerminalIngestionStatus(task.Status) {
		return nil
	}
	return s.transition(ctx, tx, task, common.IngestionTaskCompleted)
}

func (s *IngestionTaskService) MarkFailed(ctx context.Context, tx *gorm.DB, task *entity.IngestionTask) error {
	if IsTerminalIngestionStatus(task.Status) {
		return nil
	}
	return s.transition(ctx, tx, task, common.IngestionTaskFailed)
}

func (s *IngestionTaskService) MarkStopped(ctx context.Context, tx *gorm.DB, task *entity.IngestionTask) error {
	if IsTerminalIngestionStatus(task.Status) {
		return nil
	}
	if task.Status == common.IngestionTaskRunning {
		if err := s.RequestStop(ctx, tx, task); err != nil {
			return err
		}
	}
	return s.transition(ctx, tx, task, common.IngestionTaskStopped)
}

func (s *IngestionTaskService) Remove(ctx context.Context, taskID string, userID *string) (*dao.TaskInfo, error) {
	return s.ingestionTaskDAO.Delete(ctx, dao.DB, taskID, userID)
}

func (s *IngestionTaskService) getTask(ctx context.Context, tx *gorm.DB, taskID string) (*entity.IngestionTask, error) {
	task, err := s.ingestionTaskDAO.GetByID(ctx, tx, taskID)
	if err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, common.ErrTaskNotFound
		}
		return nil, err
	}
	return task, nil
}

func validateTransition(from, to string) error {
	switch from {
	case common.IngestionTaskCreated:
		if to == common.IngestionTaskRunning || to == common.IngestionTaskStopped {
			return nil
		}
	case common.IngestionTaskRunning:
		if to == common.IngestionTaskStopping || to == common.IngestionTaskCompleted || to == common.IngestionTaskFailed {
			return nil
		}
	case common.IngestionTaskStopping:
		if to == common.IngestionTaskStopped {
			return nil
		}
	case common.IngestionTaskFailed, common.IngestionTaskStopped:
		if to == common.IngestionTaskCreated {
			return nil
		}
	}
	return &InvalidTaskTransitionError{From: from, To: to}
}

func (s *IngestionTaskService) newTaskStatusConflictError(ctx context.Context, tx *gorm.DB, taskID, expectedFrom, attemptedTo string) error {
	current, err := s.getTask(ctx, tx, taskID)
	if err != nil {
		return err
	}
	return &TaskStatusConflictError{
		TaskID:        taskID,
		ExpectedFrom:  expectedFrom,
		AttemptedTo:   attemptedTo,
		ActualCurrent: current.Status,
	}
}

func (s *IngestionTaskService) transition(ctx context.Context, tx *gorm.DB, task *entity.IngestionTask, to string) error {
	if err := validateTransition(task.Status, to); err != nil {
		return &InvalidTaskTransitionError{TaskID: task.ID, From: task.Status, To: to}
	}
	updated, err := s.ingestionTaskDAO.UpdateStatusIfCurrent(ctx, tx.WithContext(ctx).Where("attempt_id=?", task.AttemptID), task.ID, task.Status, to)
	if err != nil {
		return err
	}
	if !updated {
		return s.newTaskStatusConflictError(ctx, tx, task.ID, task.Status, to)
	}
	task.Status = to
	return nil
}

// Use a savepoint for a single request and the surrounding document
// transaction for batch rollback. Publication always carries an attempt ID.
func (s *IngestionTaskService) CreateAndEnqueue(ctx context.Context, tx *gorm.DB, task *entity.IngestionTask) (*entity.IngestionTask, error) {
	if task == nil || task.UserID == "" || task.DatasetID == "" || task.DocumentID == "" || task.Status != common.IngestionTaskCreated {
		return nil, errors.New("invalid ingestion task")
	}
	err := tx.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		existing, err := s.ingestionTaskDAO.GetByDocumentID(ctx, tx, task.DocumentID)
		if err != nil {
			return err
		}
		task.AttemptID = utility.GenerateUUID()
		if existing == nil {
			if _, err = s.ingestionTaskDAO.Create(ctx, tx, task); err != nil {
				return err
			}
		} else {
			if existing.DatasetID != task.DatasetID || existing.UserID != task.UserID {
				return common.ErrTaskNotFound
			}
			if err = s.transition(ctx, tx, existing, common.IngestionTaskCreated); err != nil {
				return err
			}
			task.ID = existing.ID
			if err = tx.WithContext(ctx).Model(existing).Updates(map[string]any{"schema": task.Schema, "component_total": 0, "attempt_id": task.AttemptID}).Error; err != nil {
				return err
			}
		}
		return s.enqueueTask(task.ID, task.DatasetID, task.AttemptID)
	})
	if err != nil {
		return nil, err
	}
	return task, nil
}

func (s *IngestionTaskService) enqueueTask(taskID, datasetID, attemptID string) error {
	return s.taskPublisher.PublishTaskMessage(common.IngestionTaskSubject, common.TaskMessage{
		TaskID: taskID, TaskType: common.TaskTypeIngestionTask, DatasetCommitID: datasetID, AttemptID: attemptID,
	})
}

func (s *IngestionTaskService) UpdateComponentTotal(ctx context.Context, taskID, attemptID string, total int) error {
	return s.ingestionTaskDAO.UpdateComponentTotal(ctx, dao.DB, taskID, attemptID, total)
}
func (s *IngestionTaskService) RecordComponentProgress(ctx context.Context, taskID, docID, attemptID string, total, index int, component string, phase int, msg string) error {
	return dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		if err := s.ingestionTaskLogDAO.Create(ctx, tx, &entity.IngestionTaskLog{
			TaskID: taskID, AttemptID: attemptID, Checkpoint: entity.JSONMap{}, ComponentIndex: index, Phase: phase, Component: component, Message: msg,
		}); err != nil {
			return err
		}
		if docID == "" || total <= 0 {
			return nil
		}
		return s.ingestionTaskLogDAO.MirrorProgress(ctx, tx, taskID, docID, attemptID, total, msg)
	})
}

// CancelRequested only observes the original attempt. A replacement or
// removed task must not continue indexing from a stale worker.
func (s *IngestionTaskService) CancelRequested(ctx context.Context, task *entity.IngestionTask) (bool, error) {
	var current entity.IngestionTask
	err := dao.DB.WithContext(ctx).Select("status", "attempt_id").Where("id=?", task.ID).Take(&current).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return true, nil
	}
	if err != nil {
		return false, err
	}
	return current.AttemptID != task.AttemptID || current.Status != common.IngestionTaskRunning, nil
}

func taskCounters(tx *gorm.DB, task *entity.IngestionTask) (int, int, error) {
	var rows []entity.IngestionTaskLog
	if err := tx.Select("checkpoint", "attempt_id").Where("task_id=? AND (component IS NULL OR component='')", task.ID).Order("id DESC").Find(&rows).Error; err != nil {
		return 0, 0, err
	}
	count, step := 0, -1
	for _, row := range rows {
		if n, ok := row.Checkpoint["run_count"].(float64); ok && count == 0 && n > 0 && float64(int(n)) == n {
			count = int(n)
		}
		if n, ok := row.Checkpoint["current_step"].(float64); ok && step < 0 && row.AttemptID == task.AttemptID {
			step = int(n)
		}
		if count > 0 && step >= 0 {
			break
		}
	}
	return count, step, nil
}

// IncrementRunCount serializes the counter with status and retry transitions.
// Component progress and older attempts' checkpoints remain intact.
func (s *IngestionTaskService) IncrementRunCount(ctx context.Context, task *entity.IngestionTask) error {
	return dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var current entity.IngestionTask
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Select("id").Where("id=? AND attempt_id=? AND status=?", task.ID, task.AttemptID, common.IngestionTaskRunning).Take(&current).Error; err != nil {
			return err
		}
		count, _, err := taskCounters(tx, task)
		if err != nil {
			return err
		}
		return tx.Create(&entity.IngestionTaskLog{TaskID: task.ID, AttemptID: task.AttemptID, Checkpoint: entity.JSONMap{"run_count": count + 1}}).Error
	})
}
