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

package dataset

import (
	"context"
	"errors"
	"fmt"
	"sort"
	"strings"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
)

// UpdateMetadataSetting updates the metadata settings for a knowledge base
func (s *DatasetService) UpdateMetadataSetting(ctx context.Context, req *coresvc.UpdateMetadataSettingRequest, userID string) (map[string]interface{}, common.ErrorCode, error) {
	if userID == "" {
		return nil, common.CodeAuthenticationError, errors.New("No authorization.")
	}
	if req == nil || strings.TrimSpace(req.KBID) == "" || req.Metadata == nil {
		return nil, common.CodeArgumentError, errors.New("kb_id and metadata are required")
	}
	var kb entity.Knowledgebase
	code := common.CodeServerError
	err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		// Lock membership before the dataset to serialize revocation with a write.
		var membership entity.UserTenant
		if err := tx.Clauses(clause.Locking{Strength: "SHARE"}).Where("user_id = ? AND status = ? AND role IN ? AND tenant_id = (SELECT tenant_id FROM t_ai_knowledgebases WHERE id = ?)", userID, "1", []string{"owner", "admin", "normal"}, req.KBID).Take(&membership).Error; err != nil {
			if errors.Is(err, gorm.ErrRecordNotFound) {
				code = common.CodeAuthenticationError
				return errors.New("No authorization.")
			}
			return err
		}
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ? AND status = ? AND (created_by = ? OR permission = ?)", req.KBID, string(entity.StatusValid), userID, string(entity.TenantPermissionTeam)).Take(&kb).Error; err != nil {
			if errors.Is(err, gorm.ErrRecordNotFound) {
				code = common.CodeAuthenticationError
				return errors.New("No authorization.")
			}
			return err
		}
		config := kb.ParserConfig
		if config == nil {
			config = entity.JSONMap{}
		}
		config["metadata"] = req.Metadata
		enabled := true
		if req.EnableMetadata != nil {
			enabled = *req.EnableMetadata
		}
		config["enable_metadata"] = enabled
		if err := tx.Model(&kb).Update("parser_config", config).Error; err != nil {
			return err
		}
		kb.ParserConfig = config
		return nil
	})
	if err != nil {
		if code == common.CodeAuthenticationError {
			return nil, code, errors.New("No authorization.")
		}
		return nil, code, errors.New("Unable to update metadata setting.")
	}
	return kb.ToMap(), common.CodeSuccess, nil
}

// FlattenMetadata authorizes the complete scope before reading any document store.
func (s *DatasetService) FlattenMetadata(ctx context.Context, ids []string, userID string, store engine.DocEngine) (map[string]any, common.ErrorCode, error) {
	if len(ids) == 0 || len(ids) > 100 {
		return nil, common.CodeDataError, fmt.Errorf("between 1 and 100 dataset IDs are required")
	}
	seen := map[string]bool{}
	datasets := []*entity.Knowledgebase{}
	for _, raw := range ids {
		id, err := coresvc.NormalizeDatasetID(strings.TrimSpace(raw))
		if err != nil || seen[id] {
			return nil, common.CodeDataError, fmt.Errorf("distinct valid dataset IDs are required")
		}
		seen[id] = true
		kb, err := s.kbDAO.GetReadableByID(ctx, dao.DB, id, userID)
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, common.CodeForbidden, coresvc.ErrDatasetAccessDenied
		}
		if err != nil {
			return nil, common.CodeServerError, fmt.Errorf("authorize dataset: %w", err)
		}
		if kb.ID == "" || strings.TrimSpace(kb.TenantID) == "" {
			return nil, common.CodeServerError, fmt.Errorf("authorized dataset identity is missing")
		}
		datasets = append(datasets, kb)
	}
	if store == nil {
		return nil, common.CodeServerError, fmt.Errorf("document engine is not initialized")
	}
	result := map[string]any{}
	metadata := coresvc.NewMetadataService(store)
	for _, kb := range datasets {
		rows, err := metadata.SearchMetadataDirectory(ctx, kb.TenantID, []string{kb.ID}, 1000)
		if err != nil {
			return nil, common.CodeServerError, fmt.Errorf("read dataset metadata: %w", err)
		}
		for _, row := range rows {
			docID := row["id"].(string) // The complete directory validates every identity.
			fields, err := coresvc.DecodeDocumentMetadata(row["meta_fields"])
			if err != nil {
				return nil, common.CodeServerError, err
			}
			for field, raw := range fields {
				values, err := coresvc.FlattenedMetadataValues(raw)
				if err != nil {
					return nil, common.CodeServerError, err
				}
				for _, value := range values {
					if result[field] == nil {
						result[field] = map[string]any{}
					}
					labels := result[field].(map[string]any)
					list, _ := labels[value].([]string)
					found := false
					for _, existing := range list {
						found = found || existing == docID
					}
					if !found {
						list = append(list, docID)
						sort.Strings(list)
						labels[value] = list
					}
				}
			}
		}
	}
	return result, common.CodeSuccess, nil
}
