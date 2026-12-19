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

package elasticsearch

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"regexp"
	"strings"

	"github.com/elastic/go-elasticsearch/v8/esapi"
	"multirag/internal/engine/types"
)

var memoryMessageVectorFieldRE = regexp.MustCompile(`^q_\d+_vec$`)

func mapMemoryMessageESUpdateFields(newValue map[string]interface{}) map[string]interface{} {
	doc := make(map[string]interface{}, len(newValue))
	for k, v := range newValue {
		switch k {
		case "remove", "add":
			doc[k] = v
		default:
			doc[mapMemoryMessageESField(k, false)] = v
		}
	}
	return doc
}

func mapMemoryMessageESConditionFields(condition map[string]interface{}) map[string]interface{} {
	mapped := make(map[string]interface{}, len(condition))
	for k, v := range condition {
		mapped[mapMemoryMessageESField(k, false)] = v
	}
	return mapped
}

func mapMemoryMessageESField(field string, useTokenizedContent bool) string {
	name := field
	boost := ""
	if base, suffix, ok := strings.Cut(field, "^"); ok {
		name = base
		boost = "^" + suffix
	}

	switch name {
	case "message_type":
		name = "message_type_kwd"
	case "status":
		name = "status_int"
	case "content":
		if useTokenizedContent {
			name = "tokenized_content_ltks"
		} else {
			name = "content_ltks"
		}
	}
	return name + boost
}

func mapMemoryMessageESFields(fields []string, useTokenizedContent bool) []string {
	if len(fields) == 0 {
		return fields
	}
	mapped := make([]string, 0, len(fields))
	seen := make(map[string]struct{}, len(fields))
	for _, field := range fields {
		mappedField := mapMemoryMessageESField(field, useTokenizedContent)
		if _, ok := seen[mappedField]; ok {
			continue
		}
		seen[mappedField] = struct{}{}
		mapped = append(mapped, mappedField)
	}
	return mapped
}

func normalizeMemoryMessageChunks(chunks []map[string]interface{}) {
	for _, chunk := range chunks {
		for key, val := range chunk {
			if memoryMessageVectorFieldRE.MatchString(key) {
				chunk["content_embed"] = val
				delete(chunk, key)
			}
		}
		if val, ok := chunk["message_type_kwd"]; ok {
			chunk["message_type"] = val
			delete(chunk, "message_type_kwd")
		}
		if val, ok := chunk["status_int"]; ok {
			chunk["status"] = memoryMessageStatusBool(val)
			delete(chunk, "status_int")
		}
		if val, ok := chunk["content_ltks"]; ok {
			chunk["content"] = val
			delete(chunk, "content_ltks")
		}
	}
}

func memoryMessageStatusBool(value interface{}) bool {
	switch v := value.(type) {
	case bool:
		return v
	case int:
		return v != 0
	case int64:
		return v != 0
	case float64:
		return v != 0
	case json.Number:
		n, err := v.Int64()
		return err == nil && n != 0
	case string:
		return v != "" && v != "0" && !strings.EqualFold(v, "false")
	default:
		return false
	}
}

func (e *elasticsearchEngine) getMemoryMessage(ctx context.Context, index, id string, memories []string) (any, error) {
	number, err := types.MemoryMessageID(index, id, memories)
	if err != nil {
		return nil, err
	}
	res, err := (esapi.GetRequest{Index: index, DocumentID: id}).Do(ctx, e.client)
	if err != nil {
		return nil, err
	}
	defer res.Body.Close()
	var hit struct {
		Found  *bool          `json:"found"`
		ID     string         `json:"_id"`
		Source map[string]any `json:"_source"`
	}
	decoder := json.NewDecoder(res.Body)
	decoder.UseNumber()
	if err = decoder.Decode(&hit); err != nil {
		return nil, fmt.Errorf("invalid memory message response")
	}
	if res.StatusCode == 404 && hit.Found != nil && !*hit.Found {
		return nil, types.ErrMemoryMessageNotFound
	}
	if res.IsError() || hit.Found == nil || !*hit.Found || hit.ID != id || hit.Source["memory_id"] != memories[0] || fmt.Sprint(hit.Source["message_id"]) != fmt.Sprint(number) {
		return nil, fmt.Errorf("memory message identity unavailable")
	}
	normalizeMemoryMessageChunks([]map[string]any{hit.Source})
	return hit.Source, nil
}

func (e *elasticsearchEngine) updateSingleMemoryMessage(ctx context.Context, index, memory string, condition, updates map[string]any) error {
	id, number, status, err := types.MemoryStatusUpdate(index, memory, condition, updates)
	if err != nil {
		return err
	}
	row, err := e.readMemoryMessage(ctx, index, id, memory, number)
	if err != nil {
		return err
	}
	if row == nil {
		return types.ErrMemoryMessageNotFound
	}
	body, err := json.Marshal(map[string]any{"doc": mapMemoryMessageESUpdateFields(updates)})
	if err != nil {
		return err
	}
	res, err := (esapi.UpdateRequest{Index: index, DocumentID: id, Body: bytes.NewReader(body), IfSeqNo: row.SeqNo, IfPrimaryTerm: row.PrimaryTerm, Refresh: "wait_for"}).Do(ctx, e.client)
	if err != nil {
		return err
	}
	defer res.Body.Close()
	var result struct {
		Result string `json:"result"`
	}
	if res.IsError() || json.NewDecoder(res.Body).Decode(&result) != nil || (result.Result != "updated" && result.Result != "noop") {
		return fmt.Errorf("memory message status update failed: %d", res.StatusCode)
	}
	verified, err := e.readMemoryMessage(ctx, index, id, memory, number)
	if err != nil {
		return err
	}
	if verified == nil || verified.Source.Status == nil || *verified.Source.Status != status {
		return fmt.Errorf("memory message status could not be verified")
	}
	return ctx.Err()
}
