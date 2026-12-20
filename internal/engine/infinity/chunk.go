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
	"errors"
	"fmt"
	"hash/fnv"
	"math"
	"strings"
	"sync"

	infinity "github.com/infiniflow/infinity-go-sdk"

	"multirag/internal/common"
	"multirag/internal/engine/types"
	"multirag/internal/utility"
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
	if v, ok := infinityInteger(result.Data["status_int"][0]); !ok || v != int64(status) {
		return fmt.Errorf("memory message status could not be verified")
	}
	return ctx.Err()
}

const (
	pagerankAdjustRetryCount = 2
	pagerankAdjustLockCount  = 256
)

var pagerankAdjustLocks [pagerankAdjustLockCount]sync.Mutex

// AdjustChunkPagerank changes the integer pagerank_fea defined by infinity_mapping.json.
// The service distributes whole points before dispatching an Infinity adjustment.
func (e *infinityEngine) AdjustChunkPagerank(ctx context.Context, baseName, chunkID, datasetID string, delta, minWeight, maxWeight float64) error {
	if ctx == nil {
		ctx = context.Background()
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	if err := validateChunkScope(baseName, datasetID); err != nil {
		return err
	}
	if strings.TrimSpace(chunkID) == "" {
		return fmt.Errorf("chunk id cannot be empty")
	}
	for _, v := range []float64{delta, minWeight, maxWeight} {
		if v != math.Trunc(v) || v < math.MinInt32 || v > math.MaxInt32 {
			return fmt.Errorf("Infinity pagerank requires 32-bit integer weights")
		}
	}
	if minWeight > maxWeight {
		return fmt.Errorf("invalid pagerank bounds")
	}
	filter, err := strictFilterFromCondition(map[string]any{"id": chunkID, "kb_id": datasetID}, nil)
	if err != nil {
		return err
	}
	if e == nil || e.client == nil || e.client.conn == nil {
		return fmt.Errorf("Infinity client not initialized")
	}

	tableName := buildChunkTableName(baseName, datasetID)
	lock := pagerankAdjustLock(tableName + ":" + chunkID)
	lock.Lock()
	defer lock.Unlock()

	conn, err := openPrivateConnection(ctx, e.client.hostURI)
	if err != nil {
		return err
	}
	defer conn.Disconnect()
	db, err := conn.GetDatabase(e.client.dbName)
	if err != nil {
		return err
	}
	table, err := db.GetTable(tableName)
	if err != nil {
		return err
	}
	for attempt := 0; ; attempt++ {
		if err := ctx.Err(); err != nil {
			return err
		}
		current, err := readChunkPagerank(table, filter, chunkID, datasetID)
		if err != nil {
			return err
		}
		next := min(int64(maxWeight), max(int64(minWeight), current+int64(delta)))
		if err := ctx.Err(); err != nil {
			return err
		}
		if next == current {
			return nil
		}
		// Update does not resolve the SDK's synthetic _row_id column. Match
		// both stored identities and the observed integer in a single update.
		condition := fmt.Sprintf("%s AND %s = %d", filter, common.PAGERANK_FLD, current)
		if _, err := table.Update(condition, map[string]any{common.PAGERANK_FLD: next}); err != nil {
			var conflict *infinity.InfinityException
			if attempt < pagerankAdjustRetryCount && errors.As(err, &conflict) && infinity.ErrorCode(conflict.ErrorCode) == infinity.ErrorCodeTXNConflict {
				continue
			}
			return fmt.Errorf("failed to adjust chunk pagerank: %w", err)
		}
		// The SDK reports no affected-row count. Never replay an increment
		// after an ambiguous write or failed readback.
		got, err := readChunkPagerank(table, filter, chunkID, datasetID)
		if err != nil {
			return err
		}
		if got != next {
			return fmt.Errorf("chunk pagerank update could not be verified")
		}
		return ctx.Err()
	}
}

func readChunkPagerank(table *infinity.Table, filter, chunkID, datasetID string) (int64, error) {
	result, err := table.Output([]string{"id", "kb_id", common.PAGERANK_FLD}).Filter(filter).Limit(2).ToResult()
	if err != nil {
		return 0, err
	}
	rows, ok := result.(*infinity.QueryResult)
	if !ok || rows == nil || len(rows.Data["id"]) != 1 || len(rows.Data["kb_id"]) != 1 || len(rows.Data[common.PAGERANK_FLD]) != 1 {
		return 0, fmt.Errorf("expected one chunk with a pagerank value")
	}
	if rows.Data["id"][0] != chunkID || rows.Data["kb_id"][0] != datasetID {
		return 0, fmt.Errorf("unexpected chunk identity")
	}
	weight, ok := infinityInteger(rows.Data[common.PAGERANK_FLD][0])
	if !ok || weight < math.MinInt32 || weight > math.MaxInt32 {
		return 0, fmt.Errorf("invalid Infinity pagerank value")
	}
	return weight, nil
}

func pagerankAdjustLock(key string) *sync.Mutex {
	hash := fnv.New32a()
	_, _ = hash.Write([]byte(key))
	return &pagerankAdjustLocks[hash.Sum32()%pagerankAdjustLockCount]
}

// transformChunkFields transforms chunk field names/values for insert/update.
// It handles field name conversions and value transformations:
// - docnm_kwd -> docnm
// - title_kwd/title_sm_tks -> docnm (if docnm_kwd not set)
// - important_kwd -> important_keywords (+ important_kwd_empty_count)
// - content_with_weight/content_ltks/content_sm_ltks -> content
// - authors_tks/authors_sm_tks -> authors
// - question_kwd -> questions (joined with \n), question_tks -> questions (if question_kwd not set)
// - kb_id: list -> str (first element)
// - position_int: list -> hex_joined string
// - page_num_int, top_int: list -> hex string
// - *_feas fields -> JSON string
// - keyword fields with list values -> ### joined string
// - chunk_data: dict -> JSON string
// - Missing embeddings filled with zeros if embeddingCols provided
func transformChunkFields(chunk map[string]interface{}, embeddingCols [][2]interface{}) map[string]interface{} {
	d := make(map[string]interface{})

	for k, v := range chunk {
		switch k {
		case "docnm_kwd":
			d["docnm"] = v
		case "title_kwd":
			if _, exists := chunk["docnm_kwd"]; !exists {
				d["docnm"] = utility.ConvertToString(v)
			}
		case "title_sm_tks":
			if _, exists := chunk["docnm_kwd"]; !exists {
				d["docnm"] = utility.ConvertToString(v)
			}
		case "important_kwd":
			// HTTP handlers supply []string, while decoded JSON uses []any.
			// Preserve the storage delimiter for both, including restored rows.
			if list := utility.ConvertToStringSlice(v); list != nil {
				emptyCount := 0
				tokens := make([]string, 0, len(list))
				for _, token := range list {
					if token == "" {
						emptyCount++
					} else {
						tokens = append(tokens, token)
					}
				}
				d["important_keywords"] = strings.Join(tokens, ",")
				d["important_kwd_empty_count"] = emptyCount
			} else {
				d["important_keywords"] = utility.ConvertToString(v)
			}
		case "important_tks":
			if _, exists := chunk["important_kwd"]; !exists {
				d["important_keywords"] = v
			}
		case "content_with_weight":
			d["content"] = v
		case "content_ltks":
			if _, exists := chunk["content_with_weight"]; !exists {
				d["content"] = v
			}
		case "content_sm_ltks":
			if _, exists := chunk["content_with_weight"]; !exists {
				d["content"] = v
			}
		case "authors_tks":
			d["authors"] = v
		case "authors_sm_tks":
			if _, exists := chunk["authors_tks"]; !exists {
				d["authors"] = v
			}
		case "question_kwd":
			d["questions"] = strings.Join(utility.ConvertToStringSlice(v), "\n")
		case "tag_kwd":
			d["tag_kwd"] = strings.Join(utility.ConvertToStringSlice(v), "###")
		case "question_tks":
			if _, exists := chunk["question_kwd"]; !exists {
				d["questions"] = utility.ConvertToString(v)
			}
		case "kb_id":
			if str, ok := v.(string); ok {
				d["kb_id"] = str
			} else if list := utility.ConvertToStringSlice(v); len(list) > 0 {
				d["kb_id"] = list[0]
			} else {
				d["kb_id"] = v
			}
		case "position_int":
			switch list := v.(type) {
			case nil:
				// GetChunk decodes an empty position into nil. The backing
				// column is VARCHAR and cannot accept a null SDK value.
				d[k] = ""
			case [][]int:
				var hexParts []string
				for _, row := range list {
					for _, n := range row {
						hexParts = append(hexParts, fmt.Sprintf("%08x", n))
					}
				}
				d[k] = strings.Join(hexParts, "_")
			case []any:
				d[k] = utility.ConvertPositionIntArrayToHex(list)
			default:
				d[k] = v
			}
		case "page_num_int", "top_int":
			if list, ok := v.([]interface{}); ok {
				d[k] = utility.ConvertIntArrayToHex(list)
			} else {
				d[k] = v
			}
		case "chunk_data":
			d["chunk_data"] = utility.ConvertMapToJSONString(v)
		default:
			// Check for *_feas fields
			if strings.HasSuffix(k, "_feas") {
				// An Infinity snapshot already contains serialized features.
				if serialized, ok := v.(string); ok && (serialized == "" || json.Valid([]byte(serialized))) {
					d[k] = serialized
					continue
				}
				jsonBytes, _ := json.Marshal(v)
				d[k] = string(jsonBytes)
			} else if fieldKeyword(k) {
				// keyword fields with list values -> ### joined
				if list, ok := v.([]interface{}); ok {
					d[k] = strings.Join(utility.ConvertToStringSlice(list), "###")
				} else {
					d[k] = v
				}
			} else {
				d[k] = v
			}
		}
	}

	// Remove intermediate token fields
	for _, key := range []string{"docnm_kwd", "title_tks", "title_sm_tks", "important_kwd", "important_tks",
		"content_with_weight", "content_ltks", "content_sm_ltks", "authors_tks", "authors_sm_tks",
		"question_kwd", "question_tks"} {
		delete(d, key)
	}

	// Fill missing embedding columns with zeros (raw slice, matching Python SDK)
	for _, ec := range embeddingCols {
		name, ok1 := ec[0].(string)
		size, ok2 := ec[1].(int)
		if !ok1 || !ok2 {
			continue
		}
		if _, exists := d[name]; !exists {
			zeros := make([]float64, size)
			for i := range zeros {
				zeros[i] = 0
			}
			d[name] = zeros
		}
	}

	return d
}
