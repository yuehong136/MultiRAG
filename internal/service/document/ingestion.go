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

package document

import (
	"context"
	"errors"
	"strings"

	"gorm.io/gorm"

	"multirag/internal/entity"
	coresvc "multirag/internal/service"
)

// ListIngestionTasks scopes both list variants to the authenticated principal.
// The DAO accepts a page number, so it alone computes the SQL offset.
func (s *DocumentService) ListIngestionTasks(ctx context.Context, userID string, datasetID *string, page, pageSize int) ([]*entity.IngestionTask, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if strings.TrimSpace(userID) == "" {
		return nil, coresvc.ErrDatasetAccessDenied
	}
	tasks := coresvc.NewIngestionTaskService()
	if datasetID == nil {
		return tasks.ListByUser(ctx, userID, nil, page, pageSize)
	}
	if strings.TrimSpace(*datasetID) == "" {
		return nil, coresvc.ErrDatasetAccessDenied
	}
	if _, err := s.kbDAO.GetReadableByID(ctx, s.db, *datasetID, userID); err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, coresvc.ErrDatasetAccessDenied
		}
		return nil, err
	}
	return tasks.ListByUser(ctx, userID, datasetID, page, pageSize)
}
