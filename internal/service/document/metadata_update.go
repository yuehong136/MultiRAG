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
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"reflect"
	"slices"
	"strconv"
	"strings"

	"multirag/internal/common"
	"multirag/internal/entity"
	coresvc "multirag/internal/service"
)

func statusInt(status string) int {
	if status == "0" {
		return 0
	}
	return 1
}

func flattenMetadataSummaryValues(value interface{}) []interface{} {
	switch typed := value.(type) {
	case []interface{}:
		result := make([]interface{}, 0, len(typed))
		for _, item := range typed {
			result = append(result, flattenMetadataSummaryValues(item)...)
		}
		return result
	case []string:
		result := make([]interface{}, 0, len(typed))
		for _, item := range typed {
			result = append(result, item)
		}
		return result
	case nil:
		return nil
	default:
		return []interface{}{typed}
	}
}

// MetadataUpdate is one update item: set key to value.
type DocumentMetadataUpdate struct {
	Key       string      `json:"key"`
	Value     interface{} `json:"value"`
	Match     interface{} `json:"match,omitempty"`
	ValueType string      `json:"valueType,omitempty"`
}

// MetadataDelete removes a whole key, or a specific value from a list field.
type DocumentMetadataDelete struct {
	Key   string      `json:"key"`
	Value interface{} `json:"value,omitempty"`
}

// MetadataSelector selects which documents to target.
type DocumentMetadataSelector struct {
	DocumentIDs       []string               `json:"document_ids"`
	MetadataCondition map[string]interface{} `json:"metadata_condition"`
}

// UnmarshalJSON distinguishes omitted restrictions (all documents) from
// explicit nulls and rejects duplicate fields before they can widen a write.
func (s *DocumentMetadataSelector) UnmarshalJSON(raw []byte) error {
	dec := json.NewDecoder(bytes.NewReader(raw))
	if token, err := dec.Token(); err != nil || token != json.Delim('{') {
		return errors.New("selector must be an object")
	}
	var parsed DocumentMetadataSelector
	for dec.More() {
		key, err := dec.Token()
		if err != nil {
			return err
		}
		switch key {
		case "document_ids":
			if parsed.DocumentIDs != nil || dec.Decode(&parsed.DocumentIDs) != nil || parsed.DocumentIDs == nil {
				return errors.New("invalid document_ids")
			}
		case "metadata_condition":
			if parsed.MetadataCondition != nil || dec.Decode(&parsed.MetadataCondition) != nil || parsed.MetadataCondition == nil {
				return errors.New("invalid metadata_condition")
			}
		default:
			return errors.New("unknown document selector field")
		}
	}
	if _, err := dec.Token(); err != nil {
		return err
	}
	if err := parsed.validate(); err != nil {
		return err
	}
	*s = parsed
	return nil
}

func (s *DocumentMetadataSelector) validate() error {
	for _, id := range s.DocumentIDs {
		if strings.TrimSpace(id) == "" {
			return errors.New("document_ids must contain nonempty strings")
		}
	}
	if len(s.MetadataCondition) == 0 {
		return nil
	}
	for key := range s.MetadataCondition {
		if key != "logic" && key != "conditions" {
			return errors.New("unknown metadata_condition field")
		}
	}
	if logic, ok := s.MetadataCondition["logic"]; ok && logic != "and" && logic != "or" {
		return errors.New("invalid metadata_condition logic")
	}
	if _, ok := s.MetadataCondition["conditions"].([]any); !ok {
		return errors.New("metadata_condition requires a conditions array")
	}
	return nil
}

// BatchUpdateDocumentMetadatasResponse summarises the operation.
type BatchUpdateDocumentMetadatasResponse struct {
	Updated     int `json:"updated"`
	MatchedDocs int `json:"matched_docs"`
}

// BatchUpdateDocumentMetadatas implements the shared logic for
// PATCH /datasets/:dataset_id/documents/metadatas  and
// POST  /datasets/:dataset_id/metadata/update.
func (s *DocumentService) BatchUpdateDocumentMetadatas(
	ctx context.Context, userID string,
	datasetID string,
	selector *DocumentMetadataSelector,
	updates []DocumentMetadataUpdate,
	deletes []DocumentMetadataDelete,
) (*BatchUpdateDocumentMetadatasResponse, common.ErrorCode, error) {
	if selector == nil {
		selector = &DocumentMetadataSelector{}
	}
	if code, err := validateBatchUpdateDocumentMetadatasRequest(selector, updates, deletes); err != nil {
		return nil, code, err
	}

	// Resolve the dataset's active membership and every document ID before
	// touching the tenant index. An omitted selection means all documents,
	// while an explicit empty selection never broadens the operation.
	kb, err := s.readableMetadataKB(ctx, datasetID, userID)
	if errors.Is(err, coresvc.ErrDatasetAccessDenied) {
		return nil, common.CodeDataError, fmt.Errorf("You don't own the dataset %s.", datasetID)
	}
	if err != nil || s.docEngine == nil {
		return nil, common.CodeServerError, errors.New("Document metadata unavailable.")
	}
	ids := slices.Clone(selector.DocumentIDs)
	if ids != nil && len(ids) == 0 {
		return &BatchUpdateDocumentMetadatasResponse{}, common.CodeSuccess, nil
	}
	slices.Sort(ids)
	ids = slices.Compact(ids)
	query := s.db.WithContext(ctx).Model(&entity.Document{}).Where("kb_id = ? AND status = ?", kb.ID, "1")
	if ids != nil {
		query = query.Where("id IN ?", ids)
	}
	var documents []string
	if err := query.Order("id").Pluck("id", &documents).Error; err != nil {
		return nil, common.CodeServerError, errors.New("Document lookup failed.")
	}
	if ids != nil && !slices.Equal(ids, documents) {
		return nil, common.CodeDataError, fmt.Errorf("These documents do not belong to dataset %s.", datasetID)
	}
	if len(documents) == 0 {
		return &BatchUpdateDocumentMetadatasResponse{}, common.CodeSuccess, nil
	}

	current := make(map[string]map[string]any, len(documents))
	exists, err := s.docEngine.MetadataStoreExists(ctx, kb.TenantID)
	if err != nil {
		return nil, common.CodeServerError, errors.New("Metadata store unavailable.")
	}
	var rows []map[string]any
	if exists {
		for start := 0; start < len(documents); start += DocumentDeletePageSize {
			part := documents[start:min(start+DocumentDeletePageSize, len(documents))]
			page, err := s.scopedMetadataRows(ctx, kb, part)
			if err != nil {
				return nil, common.CodeServerError, errors.New("Document metadata read failed.")
			}
			rows = append(rows, page...)
			for _, row := range page {
				current[row["id"].(string)] = row["meta_fields"].(map[string]any)
			}
		}
	}

	if len(selector.MetadataCondition) > 0 {
		directory, err := coresvc.FlattenMetadataRows(rows)
		if err != nil {
			return nil, common.CodeServerError, errors.New("Document metadata filter failed.")
		}
		documents = common.MetaFilter(directory, common.ParseAndConvert(selector.MetadataCondition))
	}
	response := &BatchUpdateDocumentMetadatasResponse{MatchedDocs: len(documents)}
	for _, id := range documents {
		before := current[id]
		meta := cloneDocumentMetadata(before)
		changed := applyDocumentMetadataUpdates(meta, updates)
		changed = applyDocumentMetadataDeletes(meta, deletes) || changed
		if !changed || (len(meta) == 0 && len(before) == 0) || reflect.DeepEqual(before, meta) {
			continue
		}
		if err := s.patchDocumentMetadata(ctx, kb, id, before, meta); err != nil {
			return response, common.CodeServerError, errors.New("Document metadata update failed. Read back before retrying.")
		}
		response.Updated++
	}
	return response, common.CodeSuccess, nil
}

func validateBatchUpdateDocumentMetadatasRequest(
	selector *DocumentMetadataSelector,
	updates []DocumentMetadataUpdate,
	deletes []DocumentMetadataDelete,
) (common.ErrorCode, error) {
	for _, upd := range updates {
		if strings.TrimSpace(upd.Key) == "" || upd.Value == nil {
			return common.CodeDataError, errors.New("Each update requires key and value.")
		}
	}
	for _, del := range deletes {
		if strings.TrimSpace(del.Key) == "" {
			return common.CodeDataError, errors.New("Each delete requires key.")
		}
	}
	if selector != nil {
		if err := selector.validate(); err != nil {
			return common.CodeDataError, err
		}
	}
	return common.CodeSuccess, nil
}

func cloneDocumentMetadata(meta map[string]interface{}) map[string]interface{} {
	if meta == nil {
		return map[string]interface{}{}
	}
	cloned := make(map[string]interface{}, len(meta))
	for k, v := range meta {
		cloned[k] = cloneDocumentMetadataValue(v)
	}
	return cloned
}

func cloneDocumentMetadataValue(v interface{}) interface{} {
	switch typed := v.(type) {
	case []interface{}:
		cp := make([]interface{}, len(typed))
		copy(cp, typed)
		return cp
	case []string:
		cp := make([]interface{}, 0, len(typed))
		for _, item := range typed {
			cp = append(cp, item)
		}
		return cp
	default:
		return typed
	}
}

func applyDocumentMetadataUpdates(meta map[string]interface{}, updates []DocumentMetadataUpdate) bool {
	changed := false
	for _, upd := range updates {
		key := strings.TrimSpace(upd.Key)
		if key == "" {
			continue
		}
		normalizedValue := normalizeDocumentMetadataUpdateValue(upd.Value, upd.ValueType)
		matchProvided := upd.Match != nil && !(fmt.Sprintf("%v", upd.Match) == "")
		current, exists := meta[key]
		if !exists {
			if matchProvided {
				continue
			}
			if listVal, ok := toMetadataInterfaceSlice(normalizedValue); ok {
				meta[key] = dedupeDocumentMetadataList(listVal)
			} else {
				meta[key] = normalizedValue
			}
			changed = true
			continue
		}

		if curList, ok := toMetadataInterfaceSlice(current); ok {
			if !matchProvided {
				newList := append([]interface{}{}, curList...)
				if appendList, ok := toMetadataInterfaceSlice(normalizedValue); ok {
					newList = append(newList, appendList...)
				} else {
					newList = append(newList, normalizedValue)
				}
				newList = dedupeDocumentMetadataList(newList)
				if !reflect.DeepEqual(curList, newList) {
					meta[key] = newList
					changed = true
				}
				continue
			}

			replaced := false
			newList := make([]interface{}, 0, len(curList))
			for _, item := range curList {
				if documentMetadataValuesEqual(item, upd.Match) {
					if replacementList, ok := toMetadataInterfaceSlice(normalizedValue); ok {
						newList = append(newList, replacementList...)
					} else {
						newList = append(newList, normalizedValue)
					}
					replaced = true
				} else {
					newList = append(newList, item)
				}
			}
			newList = dedupeDocumentMetadataList(newList)
			if replaced && !reflect.DeepEqual(curList, newList) {
				meta[key] = newList
				changed = true
			}
			continue
		}

		if !matchProvided {
			if !reflect.DeepEqual(current, normalizedValue) {
				meta[key] = normalizedValue
				changed = true
			}
			continue
		}
		if documentMetadataValuesEqual(current, upd.Match) && !reflect.DeepEqual(current, normalizedValue) {
			meta[key] = normalizedValue
			changed = true
		}
	}
	return changed
}

func applyDocumentMetadataDeletes(meta map[string]interface{}, deletes []DocumentMetadataDelete) bool {
	changed := false
	for _, del := range deletes {
		key := strings.TrimSpace(del.Key)
		current, exists := meta[key]
		if key == "" || !exists {
			continue
		}

		if curList, ok := toMetadataInterfaceSlice(current); ok {
			if del.Value == nil {
				delete(meta, key)
				changed = true
				continue
			}
			newList := make([]interface{}, 0, len(curList))
			for _, item := range curList {
				if !documentMetadataValuesEqual(item, del.Value) {
					newList = append(newList, item)
				}
			}
			if len(newList) != len(curList) {
				if len(newList) == 0 {
					delete(meta, key)
				} else {
					meta[key] = newList
				}
				changed = true
			}
			continue
		}

		if del.Value == nil || documentMetadataValuesEqual(current, del.Value) {
			delete(meta, key)
			changed = true
		}
	}
	return changed
}

func toMetadataInterfaceSlice(v interface{}) ([]interface{}, bool) {
	switch typed := v.(type) {
	case []interface{}:
		cp := make([]interface{}, len(typed))
		copy(cp, typed)
		return cp, true
	case []string:
		cp := make([]interface{}, 0, len(typed))
		for _, item := range typed {
			cp = append(cp, item)
		}
		return cp, true
	default:
		return nil, false
	}
}

func dedupeDocumentMetadataList(items []interface{}) []interface{} {
	result := make([]interface{}, 0, len(items))
	seen := make(map[string]struct{}, len(items))
	for _, item := range items {
		key := fmt.Sprintf("%T:%v", item, item)
		if _, ok := seen[key]; ok {
			continue
		}
		seen[key] = struct{}{}
		result = append(result, item)
	}
	return result
}

func documentMetadataValuesEqual(a, b interface{}) bool {
	return fmt.Sprintf("%v", a) == fmt.Sprintf("%v", b)
}

func normalizeDocumentMetadataUpdateValue(value interface{}, valueType string) interface{} {
	switch strings.ToLower(strings.TrimSpace(valueType)) {
	case "list":
		if list, ok := normalizeMetadataListValue(value); ok {
			return list
		}
		return []interface{}{value}
	case "number":
		scalar, ok := firstScalarMetadataValue(value)
		if !ok {
			return value
		}
		switch typed := scalar.(type) {
		case float64, float32, int, int8, int16, int32, int64:
			return typed
		case json.Number:
			if i, err := typed.Int64(); err == nil {
				return i
			}
			if f, err := typed.Float64(); err == nil {
				return f
			}
		case string:
			trimmed := strings.TrimSpace(typed)
			if trimmed == "" {
				return ""
			}
			if i, err := strconv.ParseInt(trimmed, 10, 64); err == nil {
				return i
			}
			if f, err := strconv.ParseFloat(trimmed, 64); err == nil && !math.IsNaN(f) && !math.IsInf(f, 0) {
				return f
			}
			return trimmed
		}
		return scalar
	case "string", "time":
		if scalar, ok := firstScalarMetadataValue(value); ok {
			return fmt.Sprintf("%v", scalar)
		}
		return ""
	default:
		return value
	}
}

func normalizeMetadataListValue(value interface{}) ([]interface{}, bool) {
	switch typed := value.(type) {
	case []interface{}:
		result := make([]interface{}, 0, len(typed))
		for _, item := range typed {
			if nested, ok := normalizeMetadataListValue(item); ok {
				result = append(result, nested...)
				continue
			}
			if item != nil {
				result = append(result, item)
			}
		}
		return result, true
	case []string:
		result := make([]interface{}, 0, len(typed))
		for _, item := range typed {
			result = append(result, item)
		}
		return result, true
	default:
		return nil, false
	}
}

func firstScalarMetadataValue(value interface{}) (interface{}, bool) {
	if list, ok := normalizeMetadataListValue(value); ok {
		for _, item := range list {
			if item != nil {
				return item, true
			}
		}
		return nil, false
	}
	if value == nil {
		return nil, false
	}
	return value, true
}
