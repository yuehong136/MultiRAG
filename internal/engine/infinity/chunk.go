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

package infinity

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"

	"multirag/internal/engine/types"
)

func memoryMessageStatusBool(value interface{}) bool {
	switch v := value.(type) {
	case bool:
		return v
	case int:
		return v != 0
	case int32:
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

func mapMemoryFields(filter map[string]any) map[string]any {
	fields := make(map[string]any, len(filter))
	for key, value := range filter {
		switch key {
		case "message_type":
			key = "message_type_kwd"
		case "status":
			key = "status_int"
		case "must_not":
			if negative, ok := value.(map[string]any); ok && len(negative) == 1 && negative["exists"] == "forget_at" {
				fields["forget_at"] = ""
				fields["forget_at_flt"] = 0
				continue
			}
		}
		fields[key] = value
	}
	return fields
}

func normalizeMemoryMessageChunks(rows []map[string]any) {
	for _, row := range rows {
		if status, ok := row["status_int"]; ok {
			row["status"] = memoryMessageStatusBool(status)
			delete(row, "status_int")
		}
		if kind, ok := row["message_type_kwd"]; ok {
			row["message_type"] = kind
			delete(row, "message_type_kwd")
		}
	}
}

func (e *infinityEngine) getMemoryMessage(ctx context.Context, index, id string, memories []string) (any, error) {
	number, err := types.MemoryMessageID(index, id, memories)
	if err != nil {
		return nil, err
	}
	result, err := e.Search(ctx, &types.SearchRequest{
		IndexNames: []string{index}, Limit: 2,
		Filter:       map[string]any{"id": id, "memory_id": memories},
		SelectFields: []string{"id", "memory_id", "message_id", "message_type", "source_id", "content", "status", "user_id", "agent_id", "session_id", "valid_at", "invalid_at", "forget_at"},
	})
	if err != nil {
		return nil, err
	}
	if len(result.Chunks) == 0 {
		return nil, types.ErrMemoryMessageNotFound
	}
	row := result.Chunks[0]
	if len(result.Chunks) != 1 || result.Total != 1 || row["id"] != id || row["memory_id"] != memories[0] || fmt.Sprint(row["message_id"]) != fmt.Sprint(number) {
		return nil, fmt.Errorf("memory message identity unavailable")
	}
	return row, nil
}

func (e *infinityEngine) updateSingleMemoryMessage(ctx context.Context, index, memory string, condition, updates map[string]any) error {
	id, number, status, err := types.MemoryStatusUpdate(index, memory, condition, updates)
	if err != nil {
		return err
	}
	conn, err := openMemoryConnection(ctx, e.config)
	if err != nil {
		return err
	}
	defer conn.Disconnect()
	db, err := conn.GetDatabase(e.config.DBName)
	if err != nil {
		return err
	}
	table, err := db.GetTable(index + "_" + memory)
	if err != nil {
		return err
	}
	store := sdkMemoryTable{table}
	row, err := readMemoryMessage(store, id, memory, number)
	if err != nil {
		return err
	}
	if row == nil {
		return types.ErrMemoryMessageNotFound
	}
	if err = ctx.Err(); err != nil {
		return err
	}
	filter, err := strictFilterFromCondition(map[string]any{"id": id, "memory_id": memory, "message_id": number}, nil)
	if err != nil {
		return err
	}
	if err = store.update(filter, map[string]any{"status_int": int64(status)}); err != nil {
		return err
	}
	result, err := store.query([]string{"status_int"}, filter)
	if err != nil {
		return err
	}
	if len(result.Data["status_int"]) != 1 {
		return fmt.Errorf("ambiguous memory status readback")
	}
	if v, ok := memoryInteger(result.Data["status_int"][0]); !ok || v != int64(status) {
		return fmt.Errorf("memory message status could not be verified")
	}
	return ctx.Err()
}
