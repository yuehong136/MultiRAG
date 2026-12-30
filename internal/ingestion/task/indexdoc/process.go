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

package indexdoc

import (
	"encoding/json"
	"fmt"
	"math"
	"strconv"
	"strings"
	"time"

	"multirag/internal/common"
	"multirag/internal/tokenizer"
	"multirag/internal/utility"
)

// TruncateTexts truncates each text by token count using cl100k_base encoding.
// maxLength is reduced by 10 as a safety margin, matching Python.
// Mirrors Python: EmbeddingUtils.truncate_texts()
func TruncateTexts(texts []string, maxLength int) []string {
	if texts == nil {
		return nil
	}
	safeMax := maxLength - 10
	if safeMax < 0 {
		safeMax = 0
	}
	result := make([]string, len(texts))
	for i, text := range texts {
		result[i] = tokenizer.TrimContentToTokenLimit(text, safeMax)
	}
	return result
}

// RenameTextToContentWithWeight renames the "text" key to "content_with_weight".
// If "content_with_weight" already exists, the "text" key is simply removed.
// Mirrors Python: ck["content_with_weight"] = ck["text"]; del ck["text"]
func RenameTextToContentWithWeight(chunk map[string]any) {
	if _, exists := chunk["content_with_weight"]; !exists {
		if text, ok := chunk["text"]; ok {
			chunk["content_with_weight"] = text
		}
	}
	delete(chunk, "text")
}

// GetEmbeddingTokenConsumption extracts the embedding token consumption from pipeline output.
// Handles both int (Go native) and float64 (after JSON round-trip).
func GetEmbeddingTokenConsumption(output map[string]any) (int, error) {
	value, exists := output[EmbeddingTokenConsumptionKey]
	if !exists {
		return 0, nil
	}
	switch v := value.(type) {
	case int:
		if v >= 0 {
			return v, nil
		}
	case float64:
		if v >= 0 && v < math.Exp2(float64(strconv.IntSize-1)) && math.Trunc(v) == v {
			return int(v), nil
		}
	}
	return 0, fmt.Errorf("invalid embedding token consumption")
}

// ProcessChunksForPipeline mutates chunks into the pre-index structure used by
// dataflow and returns merged metadata.
func ProcessChunksForPipeline(
	chunks []map[string]any,
	docID string,
	kbID string,
	docName string,
	now time.Time,
) (map[string]any, error) {
	if chunks == nil {
		return nil, nil
	}
	// Validate before mutating any chunk, including entries carrying an id.
	for i, ck := range chunks {
		text, err := GetChunkTextString(ck)
		if err != nil {
			return nil, fmt.Errorf("chunk %d: %w", i, err)
		}
		if strings.TrimSpace(text) == "" {
			return nil, fmt.Errorf("chunk %d has no text", i)
		}
	}
	metadata := make(map[string]any)
	timeStr := now.Format("2006-01-02 15:04:05")
	timestamp := float64(now.UnixMicro()) / 1e6

	for _, ck := range chunks {
		text := ck["text"].(string)
		ck["doc_id"] = docID
		ck["kb_id"] = []string{kbID}
		ck["docnm_kwd"] = docName
		ck["create_time"] = timeStr
		ck["create_timestamp_flt"] = timestamp

		if _, exists := ck["id"]; !exists {
			ck["id"] = common.ChunkID(docID, text)
		}

		cleanupConsumedChunkFields(ck)
		metadata = mergeChunkMetadata(metadata, ck)
		RenameTextToContentWithWeight(ck)
		processChunkPositions(ck)
	}
	return metadata, nil
}

// Keep tokenizer-supplied arrays and linguistic tokens. A raw terminal
// may only supply questions or keywords, in which case map the array fields.
func cleanupConsumedChunkFields(ck map[string]any) {
	if q, ok := ck["questions"].(string); ok {
		if _, exists := ck["question_kwd"]; !exists {
			ck["question_kwd"] = utility.SplitQuestions(q)
		}
	}
	if kw, ok := ck["keywords"].(string); ok {
		if _, exists := ck["important_kwd"]; !exists {
			ck["important_kwd"] = utility.SplitKeywords(kw)
		}
	}
	delete(ck, "questions")
	delete(ck, "keywords")
	delete(ck, "summary")
	// The executor has already collected the image. Standalone callers may
	// still pass its raw bytes, which must never enter the search document.
	delete(ck, "image")
}

func mergeChunkMetadata(metadata map[string]any, ck map[string]any) map[string]any {
	metaVal, exists := ck["metadata"]
	if !exists {
		return metadata
	}
	if metaMap, ok := metaVal.(map[string]any); ok {
		metadata = utility.UpdateMetadataTo(metadata, metaMap)
	}
	delete(ck, "metadata")
	return metadata
}

func processChunkPositions(ck map[string]any) {
	// The crop pass has consumed these even when no public positions exist.
	poss, exists := ck["positions"]
	if !exists {
		poss, exists = ck["_pdf_positions"]
	}
	delete(ck, "_pdf_positions")
	if !exists {
		return
	}
	delete(ck, "positions")
	positions, ok := poss.([]float64)
	if !ok {
		data, err := json.Marshal(poss)
		if err != nil {
			return
		}
		if json.Unmarshal(data, &positions) != nil {
			var groups [][]float64
			if json.Unmarshal(data, &groups) != nil {
				return
			}
			// Standard parser rows already carry absolute, one-based pages.
			positions = make([]float64, 0, len(groups)*5)
			for _, group := range groups {
				if len(group) == 5 {
					positions = append(positions, group...)
				}
			}
			AddPositions(ck, positions)
			return
		}
	}
	// Historical flat arrays use zero-based pages. Upgrade only that shape,
	// without mutating a slice that can also be retained by a checkpoint.
	legacy := append([]float64(nil), positions...)
	for i := 0; i < len(legacy); i += 5 {
		legacy[i]++
	}
	AddPositions(ck, legacy)
}

// AggregateTableDocMetadata reads the original scalar cells, not tokenized text.
// Keep first occurrence order within each column and leave chunk_data intact for indexing.
func AggregateTableDocMetadata(chunks []map[string]any, parserConfig map[string]any) map[string]any {
	columns := tableMetadataColumns(parserConfig)
	if len(columns) == 0 {
		return nil
	}
	seen := make(map[string]map[string]bool)
	out := make(map[string]any)
	for _, chunk := range chunks {
		row, _ := chunk["chunk_data"].(map[string]any)
		for name, value := range row {
			if !columns[name] {
				continue
			}
			switch cell := value.(type) {
			case string:
				if strings.TrimSpace(cell) == "" {
					continue
				}
			case bool, int, int8, int16, int32, int64, uint, uint8, uint16, uint32, uint64, float32, float64, json.Number:
			default:
				continue
			}
			// JSON keys distinguish false, 0 and "0". Ignore non-finite numbers.
			key, err := json.Marshal(value)
			if err != nil || seen[name][string(key)] {
				continue
			}
			if seen[name] == nil {
				seen[name] = make(map[string]bool)
			}
			seen[name][string(key)] = true
			values, _ := out[name].([]any)
			out[name] = append(values, value)
		}
	}
	return out
}

// A flat document override is authoritative as a unit, including an explicit reset.
// A graph with several spreadsheet parsers must supply the active one, never a map-order guess.
func resolveTableColumnConfig(config map[string]any) (mode, roles, names any) {
	for _, key := range []string{"table_column_mode", "table_column_roles", "table_column_names"} {
		if _, ok := config[key]; ok {
			return config["table_column_mode"], config["table_column_roles"], config["table_column_names"]
		}
	}
	var selected map[string]any
	for id, value := range config {
		if !strings.HasPrefix(id, "Parser:") {
			continue
		}
		component, _ := value.(map[string]any)
		sheet, _ := component["spreadsheet"].(map[string]any)
		if sheet == nil {
			continue
		}
		if selected != nil {
			return nil, nil, nil
		}
		selected = sheet
	}
	return selected["column_mode"], selected["column_roles"], selected["column_names"]
}

func tableMetadataColumns(config map[string]any) map[string]bool {
	mode, rawRoles, rawNames := resolveTableColumnConfig(config)
	if mode != nil && mode != "" && mode != "auto" && mode != "manual" {
		return nil
	}
	var roles map[string]any
	switch fields := rawRoles.(type) {
	case nil:
	case map[string]any:
		roles = fields
	case map[string]string:
		roles = make(map[string]any, len(fields))
		for name, role := range fields {
			roles[name] = role
		}
	default:
		return nil
	}
	columns := make(map[string]bool)
	add := func(name string) {
		role, set := roles[name]
		if strings.TrimSpace(name) != "" && (!set || role == "metadata" || role == "both") {
			columns[name] = true
		}
	}
	switch names := rawNames.(type) {
	case nil:
	case []string:
		for _, name := range names {
			add(name)
		}
		if len(names) > 0 {
			return columns
		}
	case []any:
		for _, value := range names {
			if name, ok := value.(string); ok {
				add(name)
			}
		}
		if len(names) > 0 {
			return columns
		}
	default:
		return nil
	}
	for name := range roles {
		add(name)
	}
	return columns
}
