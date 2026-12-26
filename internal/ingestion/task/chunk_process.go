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

package task

import (
	"encoding/json"
	"fmt"
	"math"
	"strconv"
	"strings"
	"time"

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
			ck["id"] = ChunkID(text, docID)
		}

		cleanupConsumedChunkFields(ck)
		metadata = mergeChunkMetadata(metadata, ck)
		RenameTextToContentWithWeight(ck)
		processChunkPositions(ck)
		removeInternalChunkFields(ck)
	}
	return metadata, nil
}

func removeInternalChunkFields(ck map[string]any) {
	delete(ck, "_pdf_positions")
	delete(ck, "image")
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
	poss, exists := ck["positions"]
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
			positions = nil
			for _, group := range groups {
				if len(group) != 5 {
					return
				}
				positions = append(positions, group...)
			}
		}
	}
	AddPositions(ck, positions)
}
