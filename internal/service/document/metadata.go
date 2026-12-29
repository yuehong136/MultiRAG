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
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
	"sort"
	"strings"

	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
)

// readableMetadataKB uses the DAO's active tenant/membership predicate and checks
// the current actor's account state before any metadata index is read.
func (s *DocumentService) readableMetadataKB(ctx context.Context, kbID, userID string) (*entity.Knowledgebase, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if strings.TrimSpace(kbID) == "" || strings.TrimSpace(userID) == "" {
		return nil, coresvc.ErrDatasetAccessDenied
	}
	if s.db == nil || s.kbDAO == nil {
		return nil, fmt.Errorf("metadata SQL is unavailable")
	}
	kb, err := s.kbDAO.GetReadableByID(ctx, s.db, kbID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, coresvc.ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, err
	}
	var actor entity.User
	err = s.db.WithContext(ctx).Select("id").Where("id=? AND status=? AND is_active=?", userID, string(entity.StatusValid), true).Take(&actor).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, coresvc.ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, err
	}
	if kb.ID != kbID || strings.TrimSpace(kb.TenantID) == "" {
		return nil, fmt.Errorf("metadata dataset identity is missing")
	}
	return kb, nil
}

// scopedMetadataRows validates the complete SQL document selection before the
// index call and checks every returned row before decoding any metadata.
func (s *DocumentService) scopedMetadataRows(ctx context.Context, kb *entity.Knowledgebase, docIDs []string) ([]map[string]interface{}, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if docIDs != nil && len(docIDs) == 0 {
		return []map[string]interface{}{}, nil
	}
	query := s.db.WithContext(ctx).Model(&entity.Document{}).Where("kb_id=? AND status=?", kb.ID, string(entity.StatusValid))
	selected := map[string]bool{}
	if docIDs != nil {
		for _, id := range docIDs {
			if strings.TrimSpace(id) == "" {
				return nil, coresvc.ErrInvalidChunkScope
			}
			selected[id] = true
		}
		query = query.Where("id IN ?", docIDs)
	}
	var activeIDs []string
	if err := query.Order("id").Pluck("id", &activeIDs).Error; err != nil {
		return nil, err
	}
	if docIDs != nil && len(activeIDs) != len(selected) {
		return nil, coresvc.ErrChunkNotFound
	}
	if len(activeIDs) == 0 {
		return []map[string]interface{}{}, nil
	}
	allowed := make(map[string]bool, len(activeIDs))
	for _, id := range activeIDs {
		allowed[id] = true
	}
	if s.metadataSvc == nil {
		return nil, fmt.Errorf("document metadata service is unavailable")
	}
	var found *coresvc.SearchMetadataResult
	var err error
	if docIDs == nil {
		// Keep the metadata directory's complete paged scan for an all-documents
		// request. SQL's active selection filters stale directory rows below.
		found, err = s.metadataSvc.SearchMetadataByKBsContext(ctx, []string{kb.ID}, 1000)
	} else {
		found, err = s.metadataSvc.SearchMetadataContext(ctx, kb.ID, kb.TenantID, activeIDs, len(activeIDs))
	}
	if err != nil {
		return nil, err
	}
	if found == nil {
		return nil, fmt.Errorf("document metadata result is unavailable")
	}
	rows := make([]map[string]interface{}, 0, len(found.Chunks))
	seen := map[string]bool{}
	for _, row := range found.Chunks {
		id, ok := row["id"].(string)
		if !ok || id == "" || row["kb_id"] != kb.ID || seen[id] {
			return nil, fmt.Errorf("document metadata scope mismatch")
		}
		seen[id] = true
		if !allowed[id] {
			if docIDs == nil {
				continue
			}
			return nil, fmt.Errorf("document metadata scope mismatch")
		}
		fields, err := coresvc.DecodeDocumentMetadata(row["meta_fields"])
		if err != nil {
			return nil, err
		}
		rows = append(rows, map[string]interface{}{"id": id, "kb_id": kb.ID, "meta_fields": fields})
	}
	return rows, ctx.Err()
}

// GetMetadataSummaryRequest request for metadata summary
type GetMetadataSummaryRequest struct {
	KBID   string   `json:"kb_id" binding:"required"`
	DocIDs []string `json:"doc_ids"`
}

// GetMetadataSummaryResponse response for metadata summary
type GetMetadataSummaryResponse struct {
	Summary map[string]interface{} `json:"summary"`
}

// GetMetadataSummary authorizes the full selection and preserves nil versus empty.
func (s *DocumentService) GetMetadataSummary(ctx context.Context, kbID, userID string, docIDs []string) (map[string]interface{}, error) {
	kb, err := s.readableMetadataKB(ctx, kbID, userID)
	if err != nil {
		return nil, err
	}
	rows, err := s.scopedMetadataRows(ctx, kb, docIDs)
	if err != nil {
		return nil, err
	}
	return aggregateMetadata(rows), nil
}

// metadataScope authorizes SQL identities before touching the document engine.
func (s *DocumentService) metadataScope(ctx context.Context, docID, userID string) (*entity.Document, *entity.Knowledgebase, error) {
	if strings.TrimSpace(docID) == "" {
		return nil, nil, coresvc.ErrInvalidChunkScope
	}
	var doc entity.Document
	err := s.db.WithContext(ctx).Where("id = ? AND status = ?", docID, string(entity.StatusValid)).First(&doc).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, nil, coresvc.ErrChunkNotFound
	}
	if err != nil {
		return nil, nil, err
	}
	kb, err := s.readableMetadataKB(ctx, doc.KbID, userID)
	if err != nil {
		return nil, nil, err
	}
	if s.docEngine == nil || strings.TrimSpace(kb.TenantID) == "" {
		return nil, nil, fmt.Errorf("document engine or tenant identity is missing")
	}
	return &doc, kb, nil
}

// SetDocumentMetadata replaces the document metadata after SQL authorization.
func (s *DocumentService) SetDocumentMetadata(ctx context.Context, docID, userID string, meta map[string]interface{}) error {
	doc, kb, err := s.metadataScope(ctx, docID, userID)
	if err != nil {
		return err
	}
	if meta == nil {
		return fmt.Errorf("metadata must be an object")
	}
	return s.replaceDocumentMetadata(ctx, kb, doc.ID, common.SplitCombinedMetadataValues(meta))
}

// DeleteDocumentMetadata uses nil only for an omitted keys selection. An explicit
// empty selection is rejected before SQL or storage and never deletes the row.
func (s *DocumentService) DeleteDocumentMetadata(ctx context.Context, docID, userID string, keys []string) error {
	if keys != nil {
		if err := types.ValidateMetadataKeys(keys); err != nil {
			return fmt.Errorf("%w: %v", coresvc.ErrInvalidChunkScope, err)
		}
	}
	doc, kb, err := s.metadataScope(ctx, docID, userID)
	if err != nil {
		return err
	}
	if keys != nil {
		return s.docEngine.DeleteMetadataKeys(ctx, doc.ID, kb.ID, keys, kb.TenantID)
	}
	_, err = s.docEngine.DeleteMetadata(ctx, map[string]interface{}{"id": doc.ID, "kb_id": kb.ID}, kb.TenantID)
	return err
}

// GetDocumentMetadataByID validates an active exact-KB document before index access.
func (s *DocumentService) GetDocumentMetadataByID(ctx context.Context, docID, userID string) (map[string]interface{}, error) {
	doc, kb, err := s.metadataScope(ctx, docID, userID)
	if err != nil {
		return nil, err
	}
	rows, err := s.scopedMetadataRows(ctx, kb, []string{doc.ID})
	if err != nil {
		return nil, err
	}
	if len(rows) == 0 {
		return map[string]interface{}{}, nil
	}
	return rows[0]["meta_fields"].(map[string]interface{}), nil
}

// GetMetadataByKBs authorizes every dataset before reading the first index.
func (s *DocumentService) GetMetadataByKBs(ctx context.Context, userID string, kbIDs []string) (map[string]interface{}, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	kbs := make([]*entity.Knowledgebase, 0, len(kbIDs))
	seen := map[string]bool{}
	for _, id := range kbIDs {
		if seen[id] {
			continue
		}
		kb, err := s.readableMetadataKB(ctx, id, userID)
		if err != nil {
			return nil, err
		}
		seen[id] = true
		kbs = append(kbs, kb)
	}
	flattened := map[string]map[string][]string{}
	for _, kb := range kbs {
		rows, err := s.scopedMetadataRows(ctx, kb, nil)
		if err != nil {
			return nil, err
		}
		for _, row := range rows {
			docID := row["id"].(string)
			for field, raw := range row["meta_fields"].(map[string]interface{}) {
				if field == "kb_id" || field == "id" {
					continue
				}
				if flattened[field] == nil {
					flattened[field] = map[string][]string{}
				}
				values, ok := raw.([]interface{})
				if !ok {
					values = []interface{}{raw}
					if list, ok := raw.([]string); ok {
						values = make([]interface{}, len(list))
						for i, value := range list {
							values[i] = value
						}
					}
				}
				for _, value := range values {
					if value != nil {
						label := fmt.Sprintf("%v", value)
						flattened[field][label] = append(flattened[field][label], docID)
					}
				}
			}
		}
	}
	result := map[string]interface{}{}
	for field, values := range flattened {
		result[field] = values
	}
	return result, ctx.Err()
}

// valueInfo holds count and order of first appearance
type valueInfo struct {
	count      int
	firstOrder int
}

// aggregateMetadata aggregates metadata from search results
func aggregateMetadata(chunks []map[string]interface{}) map[string]interface{} {
	// summary: map[fieldName]map[value]valueInfo
	summary := make(map[string]map[string]valueInfo)
	typeCounter := make(map[string]map[string]int)
	orderCounter := 0

	for _, chunk := range chunks {
		// For metadata table, the actual metadata is in the "meta_fields" JSON field
		// Extract it first
		metaFieldsVal := chunk["meta_fields"]
		if metaFieldsVal == nil {
			continue
		}

		// Parse meta_fields - could be a string (JSON) or a map
		var metaFields map[string]interface{}
		switch v := metaFieldsVal.(type) {
		case string:
			// Parse JSON string
			if err := json.Unmarshal([]byte(v), &metaFields); err != nil {
				continue
			}
		case []byte:
			// Handle byte slice - Infinity returns concatenated JSON objects with length prefixes
			rawBytes := v

			// Try to detect and handle length-prefixed format
			// Format: [4-byte length][JSON][4-byte length][JSON]...
			parsedMetaFields := make(map[string]interface{})
			offset := 0
			for offset < len(rawBytes) {
				// Need at least 4 bytes for length prefix
				if offset+4 > len(rawBytes) {
					break
				}

				// Read 4-byte length (little-endian, not big-endian!)
				length := uint32(rawBytes[offset]) | uint32(rawBytes[offset+1])<<8 |
					uint32(rawBytes[offset+2])<<16 | uint32(rawBytes[offset+3])<<24

				// Check if length looks valid (not too large)
				if length > 10000 || length == 0 {
					// Try to find next '{' from current position
					nextBrace := -1
					for i := offset; i < len(rawBytes) && i < offset+100; i++ {
						if rawBytes[i] == '{' {
							nextBrace = i
							break
						}
					}
					if nextBrace > offset {
						// Skip to the next '{'
						offset = nextBrace
						continue
					}
					break
				}

				// Extract JSON data
				jsonStart := offset + 4
				jsonEnd := jsonStart + int(length)
				if jsonEnd > len(rawBytes) {
					jsonEnd = len(rawBytes)
				}

				jsonBytes := rawBytes[jsonStart:jsonEnd]

				// Try to parse this JSON
				var singleMeta map[string]interface{}
				if err := json.Unmarshal(jsonBytes, &singleMeta); err == nil {
					// Merge metadata from this document
					for k, vv := range singleMeta {
						if existing, ok := parsedMetaFields[k]; ok {
							// Combine values
							if existList, ok := existing.([]interface{}); ok {
								if newList, ok := vv.([]interface{}); ok {
									parsedMetaFields[k] = append(existList, newList...)
								} else {
									parsedMetaFields[k] = append(existList, vv)
								}
							} else {
								parsedMetaFields[k] = []interface{}{existing, vv}
							}
						} else {
							parsedMetaFields[k] = vv
						}
					}
				}

				offset = jsonEnd
			}

			// If we successfully parsed multiple JSON objects, use the merged result
			if len(parsedMetaFields) > 0 {
				metaFields = parsedMetaFields
			} else {
				// Fallback: try the original parsing method
				startIdx := -1
				for i, b := range rawBytes {
					if b == '{' {
						startIdx = i
						break
					}
				}
				if startIdx > 0 {
					strVal := string(rawBytes[startIdx:])
					if err := json.Unmarshal([]byte(strVal), &metaFields); err != nil {
						metaFields = map[string]interface{}{"raw": strVal}
					}
				} else if err := json.Unmarshal(rawBytes, &metaFields); err != nil {
					metaFields = map[string]interface{}{"raw": string(rawBytes)}
				}
			}
		case map[string]interface{}:
			metaFields = v
		default:
			continue
		}

		// Now iterate over the extracted metadata fields
		for k, v := range metaFields {
			// Skip nil values
			if v == nil {
				continue
			}

			// Determine value type
			valueType := getMetaValueType(v)

			// Track type counts
			if valueType != "" {
				if _, ok := typeCounter[k]; !ok {
					typeCounter[k] = make(map[string]int)
				}
				typeCounter[k][valueType] = typeCounter[k][valueType] + 1
			}

			// Flatten nested values before counting, including empty arrays.
			for _, vv := range flattenMetadataSummaryValues(v) {
				if vv == nil {
					continue
				}
				sv := fmt.Sprintf("%v", vv)

				if _, ok := summary[k]; !ok {
					summary[k] = make(map[string]valueInfo)
				}

				if existing, ok := summary[k][sv]; ok {
					// Already exists, just increment count
					existing.count++
					summary[k][sv] = existing
				} else {
					// First time seeing this value - record order
					summary[k][sv] = valueInfo{count: 1, firstOrder: orderCounter}
					orderCounter++
				}
			}
		}
	}

	// Build result with type information and sorted values
	result := make(map[string]interface{})
	for k, v := range summary {
		// Sort by count descending, then by firstOrder ascending (to match Python stable sort)
		// values: [value, count, firstOrder]
		values := make([][3]interface{}, 0, len(v))
		for val, info := range v {
			values = append(values, [3]interface{}{val, info.count, info.firstOrder})
		}
		// Use stable sort - sort by count descending, then by firstOrder
		sort.SliceStable(values, func(i, j int) bool {
			cntI := values[i][1].(int)
			cntJ := values[j][1].(int)
			if cntI != cntJ {
				return cntI > cntJ // count descending
			}
			// If counts equal, use firstOrder ascending (earlier appearance first)
			return values[i][2].(int) < values[j][2].(int)
		})

		// Determine dominant type
		valueType := "string"
		if typeCounts, ok := typeCounter[k]; ok {
			maxCount := 0
			for t, c := range typeCounts {
				if c > maxCount {
					maxCount = c
					valueType = t
				}
			}
		}

		// Convert from [value, count, firstOrder] to [value, count] for output
		outputValues := make([][2]interface{}, len(values))
		for i, val := range values {
			outputValues[i] = [2]interface{}{val[0], val[1]}
		}

		result[k] = map[string]interface{}{
			"type":   valueType,
			"values": outputValues,
		}
	}

	return result
}

// getMetaValueType determines the type of a metadata value
func getMetaValueType(value interface{}) string {
	if value == nil {
		return ""
	}

	switch v := value.(type) {
	case []interface{}:
		if len(v) > 0 {
			return "list"
		}
		return ""
	case bool:
		return "string"
	case int, int8, int16, int32, int64:
		return "number"
	case float32, float64, json.Number:
		return "number"
	case string:
		if isTimeString(v) {
			return "time"
		}
		return "string"
	}
	return "string"
}

// isTimeString checks if a string is an ISO 8601 datetime
func isTimeString(s string) bool {
	matched, _ := regexp.MatchString(`^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$`, s)
	return matched
}
