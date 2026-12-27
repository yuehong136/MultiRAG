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
	"math"
	"multirag/internal/dao"
	"sort"
	"strings"
	"time"

	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/engine"
	"multirag/internal/engine/types"
	coresvc "multirag/internal/service"
)

// AggregateTags authorizes every dataset before querying any tenant's index.
func (s *DatasetService) AggregateTags(ctx context.Context, datasetIDs []string, userID string, store engine.DocEngine) ([]map[string]interface{}, common.ErrorCode, error) {
	seen := make(map[string]bool)
	datasetIDsByTenant := make(map[string][]string)
	for _, raw := range datasetIDs {
		if strings.TrimSpace(raw) == "" {
			continue
		}
		id, err := coresvc.NormalizeDatasetID(strings.TrimSpace(raw))
		if err != nil {
			return nil, common.CodeDataError, err
		}
		if seen[id] {
			continue
		}
		kb, err := s.kbDAO.GetReadableByID(ctx, dao.DB, id, userID)
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, common.CodeForbidden, coresvc.ErrDatasetAccessDenied
		}
		if err != nil || kb == nil || kb.TenantID == "" {
			return nil, common.CodeServerError, errors.New("Database operation failed")
		}
		seen[id] = true
		if kb.DocNum > 0 {
			datasetIDsByTenant[kb.TenantID] = append(datasetIDsByTenant[kb.TenantID], id)
		}
	}
	if len(seen) == 0 {
		return nil, common.CodeDataError, errors.New("Lack of dataset_ids in query parameters")
	}
	if store == nil {
		return nil, common.CodeServerError, errors.New("Document engine is not initialized")
	}
	merged := map[string]int{}
	for tenantID, kbIDs := range datasetIDsByTenant {
		// Infinity applies offset to each physical table before truncating the
		// merged page. A shared offset would skip rows on the second page.
		groups := [][]string{kbIDs}
		if typed, ok := store.(interface{ Type() string }); (ok && typed.Type() == string(engine.EngineInfinity)) || (!ok && engine.GetEngineType() == engine.EngineInfinity) {
			groups = nil
			for _, id := range kbIDs {
				groups = append(groups, []string{id})
			}
		}
		for _, group := range groups {
			if err := datasetTagCounts(ctx, store, "multirag_"+tenantID, group, merged); err != nil {
				return nil, common.CodeServerError, fmt.Errorf("failed to aggregate tags: %w", err)
			}
		}
	}
	result := make([]map[string]interface{}, 0, len(merged))
	for tag, count := range merged {
		result = append(result, map[string]interface{}{"value": tag, "count": count})
	}
	sort.Slice(result, func(i, j int) bool { return result[i]["value"].(string) < result[j]["value"].(string) })
	return result, common.CodeSuccess, nil
}

// Keep the same scope and pagination checks for aggregation and listing. A
// tenant index may have the same chunk ID in two different datasets.
func datasetTagCounts(ctx context.Context, store engine.DocEngine, index string, ids []string, counts map[string]int) error {
	const pageSize = 10000
	scoped := make(map[string]bool, len(ids))
	for _, id := range ids {
		scoped[id] = true
	}
	seen := make(map[[2]string]bool)
	expected := int64(-1)
	for offset := 0; ; {
		if err := ctx.Err(); err != nil {
			return err
		}
		page, err := store.Search(ctx, &types.SearchRequest{
			IndexNames: []string{index}, KbIDs: ids, Offset: offset, Limit: pageSize,
			SelectFields: []string{"id", "kb_id", "tag_kwd"},
			OrderBy:      new(types.OrderByExpr).Asc("id").Asc("kb_id"),
		})
		if err != nil {
			return err
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		if page == nil || page.Total < 0 || len(page.Chunks) > pageSize || (expected >= 0 && expected != page.Total) {
			return errors.New("invalid tag pagination")
		}
		expected = page.Total
		for _, row := range page.Chunks {
			kb, ok := coresvc.TagScopeString(row["kb_id"])
			id, valid := coresvc.TagScopeString(row["id"])
			key := [2]string{kb, id}
			if !ok || !scoped[kb] || !valid || id == "" || seen[key] {
				return errors.New("tag directory scope or identity mismatch")
			}
			if owner, exists := row["_index"]; exists && owner != index {
				return errors.New("tag directory owner index mismatch")
			}
			seen[key] = true
			if _, err := coresvc.CheckedTagValues(row["tag_kwd"]); err != nil {
				return err
			}
		}
		for _, agg := range store.GetAggregation(page.Chunks, "tag_kwd") {
			tag, _ := agg["key"].(string)
			if tag == "" {
				continue
			}
			var n int
			switch count := agg["count"].(type) {
			case int:
				n = count
			case int32:
				n = int(count)
			case int64:
				n = int(count)
			case float64:
				if count != math.Trunc(count) || count < 0 || count >= float64(math.MaxInt) {
					return errors.New("invalid tag count")
				}
				n = int(count)
			default:
				return errors.New("invalid tag count")
			}
			if n < 0 || counts[tag] > math.MaxInt-n {
				return errors.New("tag count overflow")
			}
			counts[tag] += n
		}
		offset += len(page.Chunks)
		if int64(offset) == expected {
			return nil
		}
		if int64(offset) > expected || len(page.Chunks) == 0 {
			return errors.New("inconsistent tag count total")
		}
	}
}

func (s *DatasetService) ListTags(ctx context.Context, datasetID, userID string, store engine.DocEngine) ([]map[string]interface{}, common.ErrorCode, error) {
	datasetID = strings.TrimSpace(datasetID)
	if datasetID == "" {
		return nil, common.CodeDataError, errors.New("Lack of \"Dataset ID\"")
	}

	normalizedID, err := coresvc.NormalizeDatasetID(datasetID)
	if err != nil {
		return nil, common.CodeDataError, err
	}
	datasetID = normalizedID

	kb, err := s.kbDAO.GetReadableByID(ctx, dao.DB, datasetID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeForbidden, coresvc.ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, common.CodeServerError, err
	}
	if store == nil {
		return nil, common.CodeServerError, errors.New("Document engine is not initialized")
	}
	indexName := "multirag_" + kb.TenantID
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	exists, err := store.ChunkStoreExists(ctx, indexName, datasetID)
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("failed to inspect chunk store: %w", err)
	}
	if !exists {
		return []map[string]interface{}{}, common.CodeSuccess, nil
	}

	counts := make(map[string]int)
	if err := datasetTagCounts(ctx, store, indexName, []string{datasetID}, counts); err != nil {
		return nil, common.CodeServerError, fmt.Errorf("failed to list tags: %w", err)
	}
	if len(counts) == 0 {
		return []map[string]interface{}{}, common.CodeSuccess, nil
	}

	tags := make([]string, 0, len(counts))
	for tag := range counts {
		tags = append(tags, tag)
	}
	sort.Slice(tags, func(i, j int) bool {
		if counts[tags[i]] != counts[tags[j]] {
			return counts[tags[i]] > counts[tags[j]]
		}
		return tags[i] < tags[j]
	})

	result := make([]map[string]interface{}, 0, len(tags))
	for _, tag := range tags {
		result = append(result, map[string]interface{}{
			"key":   tag,
			"count": counts[tag],
		})
	}

	return result, common.CodeSuccess, nil
}

func (s *DatasetService) RenameTag(ctx context.Context, datasetID, userID, fromTag, toTag string, store engine.DocEngine) (map[string]interface{}, common.ErrorCode, error) {
	fromTag = strings.TrimSpace(fromTag)
	toTag = strings.TrimSpace(toTag)

	datasetID, err := coresvc.NormalizeDatasetID(datasetID)
	if err != nil {
		return nil, common.CodeDataError, err
	}
	if fromTag == "" || toTag == "" {
		return nil, common.CodeArgumentError, errors.New("from_tag and to_tag must not be empty")
	}
	kb, err := s.kbDAO.GetReadableByID(ctx, dao.DB, datasetID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeForbidden, coresvc.ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, common.CodeServerError, err
	}
	if store == nil {
		return nil, common.CodeServerError, errors.New("Document engine is not initialized")
	}
	indexName := "multirag_" + kb.TenantID
	condition := map[string]interface{}{
		"tag_kwd": fromTag,
		"kb_id":   datasetID,
	}
	newValue := map[string]interface{}{
		"remove": map[string]interface{}{
			"tag_kwd": fromTag,
		},
		"add": map[string]interface{}{
			"tag_kwd": toTag,
		},
	}

	err = store.UpdateChunks(ctx, condition, newValue, indexName, datasetID)
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("failed to rename tag: %w", err)
	}

	return map[string]interface{}{
		"from": fromTag,
		"to":   toTag,
	}, common.CodeSuccess, nil
}
