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
	"net/http"
	"regexp"
	"strconv"
	"strings"

	"github.com/elastic/go-elasticsearch/v8/esapi"
	"multirag/internal/common"
	"multirag/internal/engine/types"
	"multirag/internal/tokenizer"
)

var memoryMessageVectorFieldRE = regexp.MustCompile(`^q_\d+_vec$`)

func mapMemoryMessageESUpdateFields(newValue map[string]interface{}) map[string]interface{} {
	doc := make(map[string]interface{}, len(newValue))
	for k, v := range newValue {
		switch k {
		case "status":
			doc["status_int"] = memoryMessageStatusInt(v)
		case "remove", "add":
			doc[k] = v
		default:
			doc[mapMemoryMessageESField(k, false)] = v
		}
	}
	if content, ok := newValue["content"].(string); ok {
		doc["tokenized_content_ltks"] = tokenizeMemoryMessageContent(content)
	}
	return doc
}

// The memory index uses a whitespace analyzer. Preserve the source text and
// tokenize only the field used by keyword retrieval.
func mapMemoryMessageToESDoc(message map[string]any) map[string]any {
	doc := make(map[string]any, len(message)+1)
	for k, v := range message {
		switch k {
		case "message_type":
			doc["message_type_kwd"] = v
		case "status":
			doc["status_int"] = memoryMessageStatusInt(v)
		case "content":
			content, _ := v.(string)
			doc["content_ltks"] = content
			doc["tokenized_content_ltks"] = tokenizeMemoryMessageContent(content)
		case "memory_id", "message_id", "source_id", "agent_id", "user_id", "session_id", "valid_at", "invalid_at", "forget_at", "doc_id":
			doc[k] = v
		default:
			if memoryMessageVectorFieldRE.MatchString(k) {
				doc[k] = v
			}
		}
	}
	return doc
}

func tokenizeMemoryMessageContent(content string) string {
	coarse, err := tokenizer.Tokenize(content)
	if err != nil || strings.TrimSpace(coarse) == "" {
		common.Warn("memory tokenizer unavailable, using source text")
		return content
	}
	fine, err := tokenizer.FineGrainedTokenize(coarse)
	if err != nil || strings.TrimSpace(fine) == "" {
		common.Warn("memory fine tokenizer unavailable, using coarse tokens")
		return coarse
	}
	return fine
}

func memoryMessageStatusInt(value any) int {
	if memoryMessageStatusBool(value) {
		return 1
	}
	return 0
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

func memoryMessageVectorField(vectorSize int) string {
	return fmt.Sprintf("q_%d_vec", vectorSize)
}

func memoryMessageVectorProperty(vectorSize int) map[string]interface{} {
	return map[string]interface{}{
		"type":       "dense_vector",
		"dims":       vectorSize,
		"index":      true,
		"similarity": "cosine",
	}
}

func parseMemoryMessageVectorSize(field string) (int, bool) {
	if !memoryMessageVectorFieldRE.MatchString(field) {
		return 0, false
	}
	sizeText := strings.TrimSuffix(strings.TrimPrefix(field, "q_"), "_vec")
	vectorSize, err := strconv.Atoi(sizeText)
	if err != nil || vectorSize <= 0 {
		return 0, false
	}
	return vectorSize, true
}

func (e *elasticsearchEngine) memoryMessageVectorMappingExists(ctx context.Context, indexName, fieldName string) (bool, error) {
	req := esapi.IndicesGetMappingRequest{
		Index: []string{indexName},
	}
	res, err := req.Do(ctx, e.client)
	if err != nil {
		return false, fmt.Errorf("failed to get memory vector mapping: %w", err)
	}
	defer res.Body.Close()

	if res.StatusCode == http.StatusNotFound {
		return false, nil
	}
	if res.IsError() {
		return false, fmt.Errorf("get memory mapping: %s", res.Status())
	}
	var mappings map[string]interface{}
	if err := json.NewDecoder(res.Body).Decode(&mappings); err != nil {
		return false, fmt.Errorf("failed to decode memory vector mapping: %w", err)
	}

	indexMapping, ok := mappings[indexName].(map[string]interface{})
	if !ok {
		return false, nil
	}
	mapping, ok := indexMapping["mappings"].(map[string]interface{})
	if !ok {
		return false, nil
	}
	properties, ok := mapping["properties"].(map[string]interface{})
	if !ok {
		return false, nil
	}
	raw, exists := properties[fieldName]
	if !exists {
		return false, nil
	}
	prop, _ := raw.(map[string]any)
	size, _ := parseMemoryMessageVectorSize(fieldName)
	if prop["type"] != "dense_vector" || prop["dims"] != float64(size) || prop["index"] == false {
		return false, fmt.Errorf("incompatible memory vector mapping")
	}
	return true, nil
}

func (e *elasticsearchEngine) ensureMemoryMessageVectorMapping(ctx context.Context, indexName string, vectorSize int) error {
	if vectorSize <= 0 || vectorSize > 4096 {
		return fmt.Errorf("memory vector size must be positive, got %d", vectorSize)
	}

	fieldName := memoryMessageVectorField(vectorSize)
	exists, err := e.memoryMessageVectorMappingExists(ctx, indexName, fieldName)
	if err != nil {
		return err
	}
	if exists {
		return nil
	}

	body := map[string]interface{}{
		"properties": map[string]interface{}{
			fieldName: memoryMessageVectorProperty(vectorSize),
		},
	}
	data, err := json.Marshal(body)
	if err != nil {
		return fmt.Errorf("failed to marshal memory vector mapping: %w", err)
	}

	req := esapi.IndicesPutMappingRequest{
		Index: []string{indexName},
		Body:  bytes.NewReader(data),
	}
	res, err := req.Do(ctx, e.client)
	if err != nil {
		return fmt.Errorf("failed to update memory vector mapping: %w", err)
	}
	defer res.Body.Close()

	var ack struct{ Acknowledged bool }
	if res.IsError() || json.NewDecoder(res.Body).Decode(&ack) != nil || !ack.Acknowledged {
		return fmt.Errorf("memory mapping update not acknowledged")
	}
	return nil
}

func (e *elasticsearchEngine) ensureMemoryMessageVectorMappingsForDocs(ctx context.Context, indexName string, chunks []map[string]interface{}) error {
	seen := map[int]struct{}{}
	for _, chunk := range chunks {
		for field := range chunk {
			vectorSize, ok := parseMemoryMessageVectorSize(field)
			if !ok {
				continue
			}
			if _, ok := seen[vectorSize]; ok {
				continue
			}
			if err := e.ensureMemoryMessageVectorMapping(ctx, indexName, vectorSize); err != nil {
				return err
			}
			seen[vectorSize] = struct{}{}
		}
	}
	return nil
}

func (e *elasticsearchEngine) ensureMemoryMessageSearchVectorMappings(ctx context.Context, indexNames []string, vectorFieldName string, fallbackVectorSize int) error {
	vectorSize, ok := parseMemoryMessageVectorSize(vectorFieldName)
	if !ok || vectorSize != fallbackVectorSize {
		return fmt.Errorf("invalid memory vector dimension")
	}
	if vectorSize <= 0 || vectorSize > 4096 {
		return fmt.Errorf("memory vector size must be positive, got %d", vectorSize)
	}

	for _, indexName := range indexNames {
		if !strings.HasPrefix(indexName, "memory_") {
			continue
		}
		exists, err := e.indexExists(ctx, indexName)
		if err != nil {
			return fmt.Errorf("failed to check memory index existence: %w", err)
		}
		if !exists {
			continue
		}
		if err := e.ensureMemoryMessageVectorMapping(ctx, indexName, vectorSize); err != nil {
			return err
		}
	}
	return nil
}

func getMemoryMessageMapping(vectorSize int) map[string]interface{} {
	vectorField := memoryMessageVectorField(vectorSize)
	return map[string]interface{}{
		"settings": map[string]interface{}{
			"number_of_shards":   1,
			"number_of_replicas": 0,
		},
		"mappings": map[string]interface{}{
			"properties": map[string]interface{}{
				"memory_id": map[string]interface{}{
					"type": "keyword",
				},
				"user_id": map[string]interface{}{
					"type": "keyword",
				},
				"agent_id": map[string]interface{}{
					"type": "keyword",
				},
				"session_id": map[string]interface{}{
					"type": "keyword",
				},
				"message_id": map[string]interface{}{
					"type": "long",
				},
				"source_id": map[string]interface{}{
					"type": "long",
				},
				"message_type_kwd": map[string]interface{}{
					"type": "keyword",
				},
				"status_int": map[string]interface{}{
					"type": "integer",
				},
				"content_ltks": map[string]interface{}{
					"type":     "text",
					"analyzer": "whitespace",
				},
				"tokenized_content_ltks": map[string]interface{}{
					"type":     "text",
					"analyzer": "whitespace",
				},
				"valid_at": map[string]interface{}{
					"type":   "date",
					"format": "yyyy-MM-dd HH:mm:ss||strict_date_optional_time||epoch_millis",
				},
				"invalid_at": map[string]interface{}{
					"type":   "date",
					"format": "yyyy-MM-dd HH:mm:ss||strict_date_optional_time||epoch_millis",
				},
				"forget_at": map[string]interface{}{
					"type":   "date",
					"format": "yyyy-MM-dd HH:mm:ss||strict_date_optional_time||epoch_millis",
				},
				vectorField: memoryMessageVectorProperty(vectorSize),
			},
		},
	}
}

// InsertMemoryMessage uses the same physical key and field names as Python.
// Create-only semantics protect history if a restored Redis counter is stale.
func (e *elasticsearchEngine) InsertMemoryMessage(ctx context.Context, index, memory string, raw map[string]any) ([]string, error) {
	id, _ := raw["id"].(string)
	number, err := types.MemoryMessageID(index, id, []string{memory})
	if err != nil || number <= 0 || raw["message_id"] != number || raw["memory_id"] != memory || raw["message_type"] == nil {
		return nil, fmt.Errorf("invalid memory message")
	}
	sourceID, ok := raw["source_id"].(int64)
	kind, _ := raw["message_type"].(string)
	content, _ := raw["content"].(string)
	if !ok || strings.TrimSpace(content) == "" {
		return nil, fmt.Errorf("invalid memory source or content")
	}
	switch kind {
	case "raw":
		if sourceID != 0 {
			return nil, fmt.Errorf("invalid raw memory source")
		}
	case "semantic", "episodic", "procedural":
		if sourceID <= 0 || sourceID == number {
			return nil, fmt.Errorf("invalid extracted memory source")
		}
	default:
		return nil, fmt.Errorf("invalid memory type")
	}
	record := mapMemoryMessageToESDoc(raw)
	dimensions := 0
	for field, value := range record {
		size, ok := parseMemoryMessageVectorSize(field)
		if !ok {
			continue
		}
		vector, ok := value.([]float64)
		if !ok || len(vector) != size || dimensions != 0 {
			return nil, fmt.Errorf("invalid memory vector")
		}
		dimensions = size
	}
	if dimensions == 0 {
		return nil, fmt.Errorf("missing memory vector")
	}
	if err = e.ensureMemoryMessageVectorMappingsForDocs(ctx, index, []map[string]any{record}); err != nil {
		return nil, err
	}
	data, err := json.Marshal(record)
	if err != nil {
		return nil, err
	}
	resp, err := (&esapi.CreateRequest{Index: index, DocumentID: id, Refresh: "wait_for", Body: bytes.NewReader(data)}).Do(ctx, e.client)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var result struct {
		ID     string `json:"_id"`
		Result string `json:"result"`
	}
	if resp.StatusCode != http.StatusCreated || json.NewDecoder(resp.Body).Decode(&result) != nil || result.ID != id || result.Result != "created" {
		return nil, fmt.Errorf("memory append not confirmed")
	}
	return []string{id}, nil
}

// AdjustChunkPagerank atomically adjusts pagerank_fea and clamps it to
// [minWeight, maxWeight].
func (e *elasticsearchEngine) AdjustChunkPagerank(ctx context.Context, indexName, chunkID, kbID string, delta, minWeight, maxWeight float64) error {
	if strings.TrimSpace(kbID) == "" || strings.TrimSpace(chunkID) == "" {
		return fmt.Errorf("dataset and chunk IDs are required")
	}
	// Public references identify a chunk by (kb_id, id). Go and Python
	// writers use different Elasticsearch _ids for this same logical key.
	matches, err := e.Search(ctx, &types.SearchRequest{
		IndexNames:   []string{indexName},
		KbIDs:        []string{kbID},
		Filter:       map[string]any{"id": chunkID},
		SelectFields: []string{"id", "kb_id"},
		Limit:        2,
	})
	if err != nil {
		return fmt.Errorf("resolve feedback chunk: %w", err)
	}
	if matches.Total != 1 || len(matches.Chunks) != 1 {
		return fmt.Errorf("expected one feedback chunk in dataset, found %d", matches.Total)
	}
	hit := matches.Chunks[0]
	physicalID, _ := hit["_id"].(string)
	if strings.TrimSpace(physicalID) == "" || hit["id"] != chunkID || hit["kb_id"] != kbID {
		return fmt.Errorf("invalid feedback chunk identity")
	}
	// Check both identifiers again in the atomic update in case a writer
	// replaced the document after the search.
	script := `
		if (!params.id.equals(ctx._source.id) || !params.kb_id.equals(ctx._source.kb_id)) {
			ctx.op = 'noop';
		} else {
			double current = 0.0;
			if (ctx._source.containsKey(params.field) && ctx._source[params.field] != null) {
				Object currentValue = ctx._source[params.field];
				if (currentValue instanceof Number) {
					current = ((Number)currentValue).doubleValue();
				} else {
					try {
						current = Double.parseDouble(currentValue.toString());
					} catch (Exception e) {
						current = 0.0;
					}
				}
			}
			double next = current + params.delta;
			if (next < params.min_weight) {
				next = params.min_weight;
			}
			if (next > params.max_weight) {
				next = params.max_weight;
			}
			if (next <= 0.0) {
				ctx._source.remove(params.field);
			} else {
				ctx._source[params.field] = next;
			}
		}
	`
	body, err := json.Marshal(map[string]interface{}{
		"script": map[string]interface{}{
			"source": script,
			"lang":   "painless",
			"params": map[string]interface{}{
				"field":      common.PAGERANK_FLD,
				"id":         chunkID,
				"kb_id":      kbID,
				"delta":      delta,
				"min_weight": minWeight,
				"max_weight": maxWeight,
			},
		},
	})
	if err != nil {
		return fmt.Errorf("failed to marshal pagerank adjust request: %w", err)
	}
	retryOnConflict := 3
	req := esapi.UpdateRequest{
		Index:           indexName,
		DocumentID:      physicalID,
		Body:            bytes.NewReader(body),
		RetryOnConflict: &retryOnConflict,
	}
	res, err := req.Do(ctx, e.client)
	if err != nil {
		return fmt.Errorf("failed to adjust chunk pagerank: %w", err)
	}
	defer res.Body.Close()
	if res.IsError() {
		if res.StatusCode == http.StatusNotFound {
			return fmt.Errorf("chunk not found in dataset: %s", chunkID)
		}
		return fmt.Errorf("elasticsearch pagerank adjust error: %s", res.Status())
	}
	var updateResp struct {
		Result string `json:"result"`
	}
	if err := json.NewDecoder(res.Body).Decode(&updateResp); err != nil {
		return fmt.Errorf("failed to decode pagerank adjust response: %w", err)
	}
	switch updateResp.Result {
	case "updated":
		return nil
	case "noop":
		return fmt.Errorf("chunk %s does not belong to dataset %s", chunkID, kbID)
	default:
		return fmt.Errorf("unexpected result in pagerank adjust response")
	}
}
