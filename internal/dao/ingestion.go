//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package dao

import (
	"context"
	"errors"
	"fmt"
	"slices"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/utility"
)

type IngestionTaskDAO struct{}

func NewIngestionTaskDAO() *IngestionTaskDAO {
	return &IngestionTaskDAO{}
}

func (d *IngestionTaskDAO) Create(ctx context.Context, tx *gorm.DB, task *entity.IngestionTask) (*entity.IngestionTask, error) {
	if task.ID == "" {
		task.ID = utility.GenerateUUID()
	}
	if err := tx.WithContext(ctx).Create(task).Error; err != nil {
		return nil, err
	}
	return task, nil
}

func (d *IngestionTaskDAO) GetByID(ctx context.Context, tx *gorm.DB, id string) (*entity.IngestionTask, error) {
	var row entity.IngestionTask
	if err := tx.WithContext(ctx).Where("id=?", id).Take(&row).Error; err != nil {
		return nil, err
	}
	return &row, nil
}

func (d *IngestionTaskDAO) GetByDocumentID(ctx context.Context, tx *gorm.DB, id string) (*entity.IngestionTask, error) {
	var row entity.IngestionTask
	err := tx.WithContext(ctx).Clauses(clause.Locking{Strength: "UPDATE"}).Where("document_id=?", id).Take(&row).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return &row, nil
}

func (d *IngestionTaskDAO) UpdateStatusIfCurrent(ctx context.Context, tx *gorm.DB, id, fromStatus, toStatus string) (bool, error) {
	result := tx.WithContext(ctx).Model(&entity.IngestionTask{}).Where("id=? AND status=?", id, fromStatus).Update("status", toStatus)
	return result.RowsAffected == 1, result.Error
}

// Read the complete batch before accepting a mutation. Only authenticated
// admin callers pass a nil owner. A hidden task invalidates the entire batch.
func (d *IngestionTaskDAO) ListForChange(ctx context.Context, tx *gorm.DB, ids []string, owner *string) ([]*entity.IngestionTask, error) {
	var rows []*entity.IngestionTask
	query := tx.WithContext(ctx).Where("id IN ?", ids)
	if owner != nil {
		query = query.Where("user_id=?", *owner).
			Where("dataset_id IN (?)", readableKnowledgebases(ctx, tx.Session(&gorm.Session{NewDB: true}), *owner).Select("id"))
	}
	if err := query.Order("id").Find(&rows).Error; err != nil {
		return nil, err
	}
	if len(rows) != len(ids) {
		return nil, common.ErrTaskNotFound
	}
	return rows, nil
}

type TaskInfo struct {
	TaskID        string   `json:"task_id"`
	FilesToDelete []string `json:"files_to_delete"`
}

// checkpointFiles returns filenames recorded in JSON checkpoints.
func checkpointFiles(checkpoints []entity.JSONMap) []string {
	files := map[string]struct{}{}
	for _, checkpoint := range checkpoints {
		values, _ := checkpoint["files"].([]any)
		for _, value := range values {
			if name, ok := value.(string); ok {
				files[name] = struct{}{}
			}
		}
	}
	names := make([]string, 0, len(files))
	for name := range files {
		names = append(names, name)
	}
	slices.Sort(names)
	return names
}

func removableIngestionStatuses() []string {
	return []string{common.IngestionTaskCreated, common.IngestionTaskStopped, common.IngestionTaskCompleted, common.IngestionTaskFailed}
}

// RemoveOwned deletes job records only. The same statement checks current
// ownership, dataset visibility and state. A partial match rolls back the batch.
func (dao *IngestionTaskDAO) RemoveOwned(ctx context.Context, db *gorm.DB, userID string, taskIDs []string) error {
	return db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		// Missing and hidden tasks both return not-found. Report conflicts only
		// after every requested task is known to be visible to the caller.
		tasks, err := dao.ListForChange(ctx, tx.Clauses(clause.Locking{Strength: "UPDATE"}), taskIDs, &userID)
		if err != nil {
			return err
		}
		for _, task := range tasks {
			if !slices.Contains(removableIngestionStatuses(), task.Status) {
				return common.ErrTaskStateConflict
			}
		}
		result := tx.Where("user_id=? AND id IN ? AND status IN ?", userID, taskIDs, removableIngestionStatuses()).
			Where("dataset_id IN (?)", readableKnowledgebases(ctx, tx, userID).Select("id")).
			Delete(&entity.IngestionTask{})
		if result.Error != nil {
			return result.Error
		}
		if result.RowsAffected != int64(len(taskIDs)) {
			return common.ErrTaskNotFound
		}
		return nil
	})
}

func (dao *IngestionTaskDAO) Delete(ctx context.Context, db *gorm.DB, taskID string, userID *string) (*TaskInfo, error) {
	info := TaskInfo{TaskID: taskID}
	err := db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var task entity.IngestionTask
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ?", taskID).First(&task).Error; err != nil {
			return err
		}
		if userID != nil && task.UserID != *userID {
			return errors.New("task does not belong to the user")
		}
		if !slices.Contains(removableIngestionStatuses(), task.Status) {
			return fmt.Errorf("task %s is executing, cannot be removed", taskID)
		}
		var checkpoints []entity.JSONMap
		if err := tx.Model(&entity.IngestionTaskLog{}).Where("task_id = ?", taskID).Pluck("checkpoint", &checkpoints).Error; err != nil {
			return err
		}
		info.FilesToDelete = checkpointFiles(checkpoints)
		return tx.Delete(&task).Error
	})
	if err != nil {
		return nil, err
	}
	return &info, nil
}
func (dao *IngestionTaskDAO) GetAllTasks(ctx context.Context, db *gorm.DB, page, pageSize int) ([]*entity.IngestionTask, error) {
	var tasks []*entity.IngestionTask
	var err error
	if pageSize == 0 {
		err = db.WithContext(ctx).Find(&tasks).Error
	} else {
		err = db.WithContext(ctx).Order("create_time DESC").Offset((page - 1) * pageSize).Limit(pageSize).Find(&tasks).Error
	}
	return tasks, err
}

func (dao *IngestionTaskDAO) ListByUserID(ctx context.Context, db *gorm.DB, userID string, page, pageSize int) ([]*entity.IngestionTask, error) {
	var tasks []*entity.IngestionTask
	var err error
	if pageSize == 0 {
		err = db.WithContext(ctx).Where("user_id = ?", userID).Order("create_time DESC, id DESC").Find(&tasks).Error
	} else {
		err = db.WithContext(ctx).Where("user_id = ?", userID).Order("create_time DESC, id DESC").Offset((page - 1) * pageSize).Limit(pageSize).Find(&tasks).Error
	}

	return tasks, err
}

func (dao *IngestionTaskDAO) ListByUserIDAndDatasetID(ctx context.Context, db *gorm.DB, userID, datasetID string, page, pageSize int) ([]*entity.IngestionTask, error) {
	var tasks []*entity.IngestionTask
	var err error
	if pageSize == 0 {
		err = db.WithContext(ctx).Where("user_id = ? AND dataset_id = ?", userID, datasetID).Order("create_time DESC, id DESC").Find(&tasks).Error
	} else {
		err = db.WithContext(ctx).Where("user_id = ? AND dataset_id = ?", userID, datasetID).Order("create_time DESC, id DESC").Offset((page - 1) * pageSize).Limit(pageSize).Find(&tasks).Error
	}

	return tasks, err
}

type IngestionTaskLogDAO struct{}

func NewIngestionTaskLogDAO() *IngestionTaskLogDAO {
	return &IngestionTaskLogDAO{}
}

func (dao *IngestionTaskLogDAO) LatestLogByTaskID(ctx context.Context, db *gorm.DB, taskID, attemptID string) (*entity.IngestionTaskLog, error) {
	var task *entity.IngestionTaskLog
	err := db.WithContext(ctx).Where("task_id = ? AND attempt_id=? AND (component IS NULL OR component = '')", taskID, attemptID).Order("create_time DESC, id DESC").First(&task).Error
	return task, err
}

func (dao *IngestionTaskLogDAO) Create(ctx context.Context, db *gorm.DB, log *entity.IngestionTaskLog) error {
	return db.WithContext(ctx).Create(log).Error
}

func (dao *IngestionTaskLogDAO) Update(ctx context.Context, db *gorm.DB, log *entity.IngestionTaskLog) error {
	return db.WithContext(ctx).Model(log).Where("id = ? AND task_id = ?", log.ID, log.TaskID).Update("checkpoint", log.Checkpoint).Error
}

// UpdateComponentTotal records the number of components in the task's DSL
// graph. It is the authoritative denominator for progress percentage.
func (dao *IngestionTaskDAO) UpdateComponentTotal(ctx context.Context, db *gorm.DB, taskID, attemptID string, total int) error {
	return db.WithContext(ctx).Model(&entity.IngestionTask{}).Where("id = ? AND attempt_id=?", taskID, attemptID).Update("component_total", total).Error
}

// TaskProgress summarizes the latest event for each component.
type TaskProgress struct {
	Total   int     `json:"total"`
	Done    int     `json:"done"`
	Failed  int     `json:"failed"`
	Running int     `json:"running"`
	Percent float64 `json:"percent"`
}

// AggregateProgress computes {total, done, failed, running, percent} for a
// task purely in SQL. It takes each component's latest row (max id per
// component) and classifies by its phase:
//
//	done    = latest phase is exit/success   (1)
//	failed  = latest phase is error/failure  (-1 legacy, or 2 after 1c)
//	running = anything else (started, 0)
//
// `total` is the authoritative denominator from ingestion_task.component_total.
// The classification is forward-compatible with the §5.1 ProgressPhase
// renumbering (exit=1 stays; error moves -1 -> 2).
func (dao *IngestionTaskLogDAO) AggregateProgress(ctx context.Context, db *gorm.DB, taskID, attemptID string, total int) (*TaskProgress, error) {
	// Latest row id per component for this task.
	latestIDs := db.WithContext(ctx).Model(&entity.IngestionTaskLog{}).
		Select("MAX(id)").
		Where("task_id = ? AND attempt_id=? AND component <> ''", taskID, attemptID).
		Group("component")

	type phaseRow struct {
		Phase int
	}
	var rows []phaseRow
	err := db.WithContext(ctx).Model(&entity.IngestionTaskLog{}).
		Select("phase").
		Where("id IN (?)", latestIDs).
		Scan(&rows).Error
	if err != nil {
		return nil, err
	}

	progress := &TaskProgress{Total: total}
	for _, r := range rows {
		switch {
		case r.Phase == 1:
			progress.Done++
		case r.Phase < 0 || r.Phase == 2:
			progress.Failed++
		default:
			progress.Running++
		}
	}
	if total > 0 {
		progress.Percent = float64(min(progress.Done, total)) / float64(total) * 100
	}
	return progress, nil
}

// MirrorProgress only updates a running document owned by this running
// task. Committing the indexed chunks owns the final 100% and run state.
func (dao *IngestionTaskLogDAO) MirrorProgress(ctx context.Context, db *gorm.DB, taskID, documentID, attemptID string, total int, message string) error {
	progress, err := dao.AggregateProgress(ctx, db, taskID, attemptID, total)
	if err != nil {
		return err
	}
	active := db.WithContext(ctx).Model(&entity.IngestionTask{}).Select("dataset_id").Where("id=? AND document_id=? AND status=? AND attempt_id=?", taskID, documentID, common.IngestionTaskRunning, attemptID)
	return db.WithContext(ctx).Model(&entity.Document{}).
		Where("id=? AND status=? AND run=? AND kb_id IN (?)", documentID, "1", entity.TaskStatusRunning, active).
		Updates(map[string]any{"progress": min(0.99, progress.Percent/100), "progress_msg": message}).Error
}

var ErrDocumentIngestionActive = errors.New("document ingestion is still active")

// IngestionTablePresent distinguishes Python-only deployments from a failed
// probe. A failed probe must never allow an unfenced reset or cancellation.
func IngestionTablePresent(tx *gorm.DB) (bool, error) {
	var present bool
	var query string
	switch tx.Dialector.Name() {
	case "postgres":
		query = "SELECT to_regclass('ingestion_task') IS NOT NULL"
	case "mysql":
		query = "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name='ingestion_task')"
	case "sqlite":
		query = "SELECT EXISTS (SELECT 1 FROM sqlite_master WHERE type='table' AND name='ingestion_task')"
	default:
		return false, errors.New("ingestion task authority probe unavailable")
	}
	err := tx.Raw(query).Scan(&present).Error
	return present, err
}

// LockDocumentIngestions protects deletion and fresh parses from active
// workers. The caller holds the dataset and document locks. Keep audit logs.
func LockDocumentIngestions(tx *gorm.DB, datasetID string, docIDs []string, retire bool) error {
	present, err := IngestionTablePresent(tx)
	if err != nil || !present {
		return err
	}
	var jobs []entity.IngestionTask
	if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Select("id", "status").Where("dataset_id=? AND document_id IN ?", datasetID, docIDs).Order("id").Find(&jobs).Error; err != nil {
		return err
	}
	for _, job := range jobs {
		if !slices.Contains(removableIngestionStatuses(), job.Status) {
			return ErrDocumentIngestionActive
		}
	}
	if !retire || len(jobs) == 0 {
		return nil
	}
	result := tx.Where("dataset_id=? AND document_id IN ? AND status IN ?", datasetID, docIDs, removableIngestionStatuses()).Delete(&entity.IngestionTask{})
	if result.Error != nil {
		return result.Error
	}
	if result.RowsAffected != int64(len(jobs)) {
		return errors.New("document ingestion task count changed")
	}
	return nil
}
