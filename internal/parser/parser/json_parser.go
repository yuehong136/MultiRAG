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

// JSONParser handles .json, .jsonl, and .ldjson files. It detects
// the payload shape:
//
//   - JSON array: each element becomes one item.
//   - Single JSON object: emitted as one item.
//   - JSONL (newline-delimited JSON): each non-empty line is
//     independently parsed; lines that fail to parse are skipped
//     matching the Python JsonParser behaviour.
//
// For JSON objects, the parser serialises the full object into a
// `text` field so the downstream chunker receives a readable
// representation. Arrays of objects emit one item per element.

package parser

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"strings"
)

// JSONParser handles JSON / JSONL / LDJSON files.
type JSONParser struct{}

func NewJSONParser() *JSONParser {
	return &JSONParser{}
}

func (p *JSONParser) String() string {
	return "JSONParser"
}

// ParseWithResult implements ParseResultProducer. It detects the JSON
// shape (array, single object, or line-delimited) and emits one JSON
// item per logical record, with {text, doc_type_kwd:"text"}.
func (p *JSONParser) ParseWithResult(ctx context.Context, filename string, data []byte) ParseResult {
	if err := ctx.Err(); err != nil {
		return ParseResult{Err: err}
	}

	text := string(bytes.TrimSpace(data))
	items := parseJSONContent(text)
	if items == nil {
		items = []map[string]any{}
	}
	return ParseResult{
		OutputFormat: "json",
		File: map[string]any{
			"name":     filename,
			"size":     len(data),
			"encoding": "utf-8",
		},
		JSON: items,
	}
}

// parseJSONContent prefers a complete document over a sequence of records.
func parseJSONContent(text string) []map[string]any {
	trimmed := strings.TrimSpace(text)
	if trimmed == "" {
		return nil
	}
	if json.Valid([]byte(trimmed)) {
		return parseJSONRecord(trimmed, true)
	}
	if isJSONL(trimmed) {
		var items []map[string]any
		for line := range strings.SplitSeq(trimmed, "\n") {
			line = strings.TrimSpace(line)
			if json.Valid([]byte(line)) {
				items = append(items, parseJSONRecord(line, false)...)
			}
		}
		return items
	}
	// Retain the text fallback for malformed single documents.
	return []map[string]any{jsonTextItem(trimmed)}
}

// Keep object-only logs with occasional invalid rows readable. For mixed
// records use the same ten-line, 80 percent sample as the Python parser.
func isJSONL(text string) bool {
	objects, rows, valid := 0, 0, 0
	for line := range strings.SplitSeq(text, "\n") {
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		if strings.HasPrefix(line, "{") {
			objects++
			if objects >= 2 {
				return true
			}
		}
		if rows < 10 {
			rows++
			if json.Valid([]byte(line)) {
				valid++
			}
		}
	}
	return rows > 1 && valid*5 >= rows*4
}

func jsonTextItem(text string) map[string]any {
	return map[string]any{"text": text, "doc_type_kwd": "text"}
}

// Record roots can be scalars. Exclude only empty roots, never zero, false
// or a nested null. UseNumber avoids rounding large integer identifiers.
func parseJSONRecord(text string, splitArray bool) []map[string]any {
	dec := json.NewDecoder(strings.NewReader(text))
	dec.UseNumber()
	var value any
	if err := dec.Decode(&value); err != nil {
		return nil
	}
	switch v := value.(type) {
	case nil:
		return nil
	case string:
		if v == "" {
			return nil
		}
		return []map[string]any{jsonTextItem(text)}
	case map[string]any:
		if len(v) == 0 {
			return nil
		}
	case []any:
		if len(v) == 0 {
			return nil
		}
		if splitArray {
			items := make([]map[string]any, 0, len(v))
			for _, elem := range v {
				if s, ok := elem.(string); ok {
					items = append(items, jsonTextItem(s))
					continue
				}
				items = append(items, jsonTextItem(formatJSONValue(elem)))
			}
			return items
		}
	}
	return []map[string]any{jsonTextItem(formatJSONValue(value))}
}

func formatJSONValue(value any) string {
	raw, err := json.Marshal(value)
	if err != nil {
		return fmt.Sprint(value)
	}
	return string(raw)
}
