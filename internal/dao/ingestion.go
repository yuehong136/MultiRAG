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
	"fmt"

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
func (dao *IngestionTaskDAO) SetRunningByIngestor(ctx context.Context, taskID string) (*entity.IngestionTask, error) {
	tx := DB.WithContext(ctx).Begin()
	if tx.Error != nil {
		return nil, tx.Error
	}
	defer tx.Rollback()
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
