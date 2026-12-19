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
	infinity "github.com/infiniflow/infinity-go-sdk"
	"hash/fnv"
	"multirag/internal/common"
	"strconv"
	"strings"
	"sync"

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

const (
	pagerankAdjustRetryCount = 2
	pagerankAdjustLockCount  = 256
)

var pagerankAdjustLocks [pagerankAdjustLockCount]sync.Mutex

// AdjustChunkPagerank adjusts pagerank_fea and clamps it to [minWeight, maxWeight].
func (e *infinityEngine) AdjustChunkPagerank(ctx context.Context, baseName, chunkID, datasetID string, delta, minWeight, maxWeight float64) error {
	if baseName == "" {
		return fmt.Errorf("index name cannot be empty")
	}
	if chunkID == "" {
		return fmt.Errorf("chunk id cannot be empty")
	}
	if ctx == nil {
		ctx = context.Background()
	}
	if e.client == nil || e.client.conn == nil {
		return fmt.Errorf("Infinity client not initialized")
	}

	if err := validateChunkScope(baseName, datasetID); err != nil {
		return err
	}
	tableName := buildChunkTableName(baseName, datasetID)
	lock := pagerankAdjustLock(tableName + ":" + chunkID)
	lock.Lock()
	defer lock.Unlock()

	db, err := e.client.conn.GetDatabase(e.client.dbName)
	if err != nil {
		return fmt.Errorf("failed to get database: %w", err)
	}
	table, err := db.GetTable(tableName)
	if err != nil {
		return fmt.Errorf("failed to get table %s: %w", tableName, err)
	}

	var lastErr error
	literal, err := filterLiteral(chunkID)
	if err != nil {
		return err
	}
	filter := "id = " + literal
	for attempt := 0; attempt <= pagerankAdjustRetryCount; attempt++ {
		if err := ctx.Err(); err != nil {
			return err
		}
		result, err := table.Output([]string{common.PAGERANK_FLD, "row_id()"}).Filter(filter).ToResult()
		if err != nil {
			lastErr = err
			continue
		}
		qr, ok := result.(*infinity.QueryResult)
		if !ok {
			return fmt.Errorf("unexpected query result type: %T", result)
		}

		rowID, ok := firstQueryInt64(qr.Data, "ROW_ID", "row_id()", "row_id")
		if !ok {
			return fmt.Errorf("chunk not found in dataset: %s", chunkID)
		}

		currentWeight := 0.0
		if currentValue, ok := firstQueryValue(qr.Data, common.PAGERANK_FLD); ok {
			if weight, ok := feedbackWeight(currentValue); ok {
				currentWeight = weight
			}
		}
		nextWeight := currentWeight + delta
		if nextWeight < minWeight {
			nextWeight = minWeight
		}
		if nextWeight > maxWeight {
			nextWeight = maxWeight
		}
		if floatsEqual(currentWeight, nextWeight) {
			return nil
		}

		updateFilter := fmt.Sprintf("_row_id = %d AND %s = %s", rowID, common.PAGERANK_FLD, formatFilterFloat(currentWeight))
		if _, err := table.Update(updateFilter, map[string]interface{}{common.PAGERANK_FLD: nextWeight}); err != nil {
			lastErr = err
			continue
		}
		verifyResult, err := table.Output([]string{common.PAGERANK_FLD}).Filter(filter).ToResult()
		if err != nil {
			lastErr = err
			continue
		}
		verifyQR, ok := verifyResult.(*infinity.QueryResult)
		if !ok {
			return fmt.Errorf("unexpected query result type: %T", verifyResult)
		}
		if currentValue, ok := firstQueryValue(verifyQR.Data, common.PAGERANK_FLD); ok {
			if actualWeight, ok := feedbackWeight(currentValue); ok && floatsEqual(actualWeight, nextWeight) {
				return nil
			}
		}
		lastErr = fmt.Errorf("pagerank update conflict")
	}
	return fmt.Errorf("failed to adjust chunk pagerank: %w", lastErr)
}

func firstQueryValue(data map[string][]interface{}, columns ...string) (interface{}, bool) {
	for _, column := range columns {
		values, ok := data[column]
		if ok && len(values) > 0 {
			return values[0], true
		}
	}
	return nil, false
}

func firstQueryInt64(data map[string][]interface{}, columns ...string) (int64, bool) {
	value, ok := firstQueryValue(data, columns...)
	if !ok {
		return 0, false
	}
	switch v := value.(type) {
	case int:
		return int64(v), true
	case int8:
		return int64(v), true
	case int16:
		return int64(v), true
	case int32:
		return int64(v), true
	case int64:
		return v, true
	case uint:
		if uint64(v) <= ^uint64(0)>>1 {
			return int64(v), true
		}
	case uint8:
		return int64(v), true
	case uint16:
		return int64(v), true
	case uint32:
		return int64(v), true
	case uint64:
		if v <= ^uint64(0)>>1 {
			return int64(v), true
		}
	case float32:
		return int64(v), true
	case float64:
		return int64(v), true
	case string:
		parsed, err := strconv.ParseInt(v, 10, 64)
		if err == nil {
			return parsed, true
		}
	}
	return 0, false
}

func pagerankAdjustLock(key string) *sync.Mutex {
	hash := fnv.New32a()
	_, _ = hash.Write([]byte(key))
	return &pagerankAdjustLocks[hash.Sum32()%pagerankAdjustLockCount]
}

func formatFilterFloat(value float64) string {
	return strconv.FormatFloat(value, 'f', -1, 64)
}

func floatsEqual(a, b float64) bool {
	diff := a - b
	if diff < 0 {
		diff = -diff
	}
	return diff < 1e-9
}

func feedbackWeight(value any) (float64, bool) {
	weight, err := strconv.ParseFloat(fmt.Sprint(value), 64)
	return weight, err == nil
}
