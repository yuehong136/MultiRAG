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
)

type IngestionTaskDAO struct{}

func NewIngestionTaskDAO() *IngestionTaskDAO {
	return &IngestionTaskDAO{}
}

// SetRunningByIngestor claims created tasks and completes pending stop requests.
func (dao *IngestionTaskDAO) SetRunningByIngestor(ctx context.Context, taskID string, commitDataset ...string) (*entity.IngestionTask, error) {
	tx := DB.WithContext(ctx).Begin()
	if tx.Error != nil {
		return nil, tx.Error
	}
	defer tx.Rollback()
	// Publication happens inside the producer's transaction. Wait for its
	// dataset row lock before deciding whether the delivery is stale.
	if len(commitDataset) > 0 && commitDataset[0] != "" {
		var kb entity.Knowledgebase
		if err := tx.Select("id").Clauses(clause.Locking{Strength: "SHARE"}).Where("id=?", commitDataset[0]).Take(&kb).Error; err != nil {
			return nil, err
		}
	}
	var tasks []*entity.IngestionTask
	if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ?", taskID).Find(&tasks).Error; err != nil {
		return nil, err
	}
	if len(tasks) == 0 {
		return nil, gorm.ErrRecordNotFound
	}
	if len(tasks) != 1 {
		return nil, fmt.Errorf("task %s has multiple records", taskID)
	}
	if len(commitDataset) > 0 && commitDataset[0] != "" && commitDataset[0] != tasks[0].DatasetID {
		return nil, gorm.ErrRecordNotFound
	}
	previous := tasks[0].Status
	next := previous
	switch previous {
	case common.IngestionTaskCreated:
		next = common.IngestionTaskRunning
	case common.IngestionTaskStopping:
		next = common.IngestionTaskStopped
	}
	if next != previous {
		result := tx.Model(&entity.IngestionTask{}).Where("id = ? AND status = ?", taskID, previous).Update("status", next)
		if result.Error != nil {
			return nil, result.Error
		}
		if result.RowsAffected != 1 {
			return nil, fmt.Errorf("task %s status changed during transition", taskID)
		}
		tasks[0].Status = next
	}
	if err := tx.Commit().Error; err != nil {
		return nil, err
	}
	return tasks[0], nil
}

func (dao *IngestionTaskDAO) SetStoppingByAPIServer(taskID string) (*entity.IngestionTask, error) {
	var task entity.IngestionTask
	err := DB.Transaction(func(tx *gorm.DB) error {
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ?", taskID).First(&task).Error; err != nil {
			return err
		}
		return stopIngestionTask(tx, &task)
	})
	if err != nil {
		return nil, err
	}
	return &task, nil
}

func stopIngestionTask(tx *gorm.DB, task *entity.IngestionTask) error {
	switch task.Status {
	case common.IngestionTaskCreated:
		task.Status = common.IngestionTaskStopped
	case common.IngestionTaskRunning:
		task.Status = common.IngestionTaskStopping
	default:
		return nil
	}
	return tx.Model(task).Update("status", task.Status).Error
}

// StopOwned locks a batch in a stable order and rejects mixed visibility or terminal jobs.
func (dao *IngestionTaskDAO) StopOwned(ctx context.Context, userID string, ids []string) (map[string]string, error) {
	statuses := make(map[string]string, len(ids))
	err := DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var tasks []entity.IngestionTask
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("user_id=? AND id IN ? AND status IN ?", userID, ids, []string{common.IngestionTaskCreated, common.IngestionTaskRunning, common.IngestionTaskStopping, common.IngestionTaskStopped}).
			Where("dataset_id IN (?)", readableKnowledgebases(ctx, userID).Select("id")).Order("id").Find(&tasks).Error; err != nil {
			return err
		}
		if len(tasks) != len(ids) {
			return gorm.ErrRecordNotFound
		}
		for i := range tasks {
			if err := stopIngestionTask(tx, &tasks[i]); err != nil {
				return err
			}
			statuses[tasks[i].ID] = tasks[i].Status
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	return statuses, nil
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
func (dao *IngestionTaskDAO) RemoveOwned(ctx context.Context, userID string, taskIDs []string) error {
	return DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		result := tx.Where("user_id=? AND id IN ? AND status IN ?", userID, taskIDs, removableIngestionStatuses()).
			Where("dataset_id IN (?)", readableKnowledgebases(ctx, userID).Select("id")).
			Delete(&entity.IngestionTask{})
		if result.Error != nil {
			return result.Error
		}
		if result.RowsAffected != int64(len(taskIDs)) {
			return gorm.ErrRecordNotFound
		}
		return nil
	})
}

func (dao *IngestionTaskDAO) Delete(taskID string, userID *string) (*TaskInfo, error) {
	info := TaskInfo{TaskID: taskID}
	err := DB.Transaction(func(tx *gorm.DB) error {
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
func (dao *IngestionTaskDAO) GetAllTasks(page, pageSize int) ([]*entity.IngestionTask, error) {
	var tasks []*entity.IngestionTask
	var err error
	if pageSize == 0 {
		err = DB.Find(&tasks).Error
	} else {
		err = DB.Order("create_time DESC").Offset((page - 1) * pageSize).Limit(pageSize).Find(&tasks).Error
	}
	return tasks, err
}

func (dao *IngestionTaskDAO) ListByUserID(userID string, page, pageSize int) ([]*entity.IngestionTask, error) {
	var tasks []*entity.IngestionTask
	var err error
	if pageSize == 0 {
		err = DB.Where("user_id = ?", userID).Order("create_time DESC, id DESC").Find(&tasks).Error
	} else {
		err = DB.Where("user_id = ?", userID).Order("create_time DESC, id DESC").Offset((page - 1) * pageSize).Limit(pageSize).Find(&tasks).Error
	}

	return tasks, err
}

func (dao *IngestionTaskDAO) ListByUserIDAndDatasetID(userID, datasetID string, page, pageSize int) ([]*entity.IngestionTask, error) {
	var tasks []*entity.IngestionTask
	var err error
	if pageSize == 0 {
		err = DB.Where("user_id = ? AND dataset_id = ?", userID, datasetID).Order("create_time DESC, id DESC").Find(&tasks).Error
	} else {
		err = DB.Where("user_id = ? AND dataset_id = ?", userID, datasetID).Order("create_time DESC, id DESC").Offset((page - 1) * pageSize).Limit(pageSize).Find(&tasks).Error
	}

	return tasks, err
}

type IngestionTaskLogDAO struct{}

func NewIngestionTaskLogDAO() *IngestionTaskLogDAO {
	return &IngestionTaskLogDAO{}
}

func (dao *IngestionTaskLogDAO) LatestLogByTaskID(taskID string) (*entity.IngestionTaskLog, error) {
	var task *entity.IngestionTaskLog
	err := DB.Where("task_id = ? AND (component IS NULL OR component = '')", taskID).Order("create_time DESC, id DESC").First(&task).Error
	return task, err
}

func (dao *IngestionTaskLogDAO) Create(log *entity.IngestionTaskLog) error {
	return DB.Create(log).Error
}

func (dao *IngestionTaskLogDAO) Update(log *entity.IngestionTaskLog) error {
	return DB.Model(log).Where("id = ? AND task_id = ?", log.ID, log.TaskID).Update("checkpoint", log.Checkpoint).Error
}

// UpdateComponentTotal records the number of components in the task's DSL
// graph. It is the authoritative denominator for progress percentage.
func (dao *IngestionTaskDAO) UpdateComponentTotal(taskID string, total int) error {
	return DB.Model(&entity.IngestionTask{}).Where("id = ?", taskID).Update("component_total", total).Error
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
func (dao *IngestionTaskLogDAO) AggregateProgress(taskID string, total int) (*TaskProgress, error) {
	// Latest row id per component for this task.
	latestIDs := DB.Model(&entity.IngestionTaskLog{}).
		Select("MAX(id)").
		Where("task_id = ? AND component <> ''", taskID).
		Group("component")

	type phaseRow struct {
		Phase int
	}
	var rows []phaseRow
	err := DB.Model(&entity.IngestionTaskLog{}).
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
func (dao *IngestionTaskLogDAO) MirrorProgress(taskID, documentID string, total int, message string) error {
	progress, err := dao.AggregateProgress(taskID, total)
	if err != nil {
		return err
	}
	active := DB.Model(&entity.IngestionTask{}).Select("dataset_id").Where("id=? AND document_id=? AND status=?", taskID, documentID, common.IngestionTaskRunning)
	return DB.Model(&entity.Document{}).
		Where("id=? AND status=? AND run=? AND kb_id IN (?)", documentID, "1", entity.TaskStatusRunning, active).
		Updates(map[string]any{"progress": min(0.99, progress.Percent/100), "progress_msg": message}).Error
}

// LockDocumentIngestions protects the document deletion from active Go
// consumers. The caller holds the dataset and document locks; job logs
// follow the existing audit retention policy. Python-only deployments may
// have no Go ingestion table.
func LockDocumentIngestions(tx *gorm.DB, datasetID string, docIDs []string, retire bool) error {
	var present bool
	switch tx.Dialector.Name() {
	case "postgres":
		if err := tx.Raw("SELECT to_regclass('ingestion_task') IS NOT NULL").Scan(&present).Error; err != nil {
			return err
		}
	case "mysql":
		if err := tx.Raw("SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name='ingestion_task')").Scan(&present).Error; err != nil {
			return err
		}
	default:
		return errors.New("ingestion task authority probe unavailable")
	}
	if !present {
		return nil
	}
	var jobs []entity.IngestionTask
	if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Select("id", "status").Where("dataset_id=? AND document_id IN ?", datasetID, docIDs).Order("id").Find(&jobs).Error; err != nil {
		return err
	}
	for _, job := range jobs {
		if !slices.Contains(removableIngestionStatuses(), job.Status) {
			return errors.New("document ingestion is still active")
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
