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

package utility

import "encoding/json"

// UpdateMetadataTo merges newly extracted values with stored metadata. The
// incoming scalar wins. Only flat lists of strings participate in tag union.
func UpdateMetadataTo(target map[string]any, meta any) map[string]any {
	if target == nil {
		return nil
	}
	values, _ := meta.(map[string]any)
	for key, value := range values {
		existing, present := target[key]
		incoming, list := metadataStrings(value)
		if list && len(incoming) > 0 {
			value = dedupeStrings(incoming)
		} else {
			switch v := value.(type) {
			case string:
				if v == "" {
					continue
				}
			case []string:
				continue
			case []any:
				if list && len(v) > 0 {
					continue
				}
				if !present {
					target[key] = copyMetadataValue(value)
				}
				continue
			case map[string]any:
				if !present {
					target[key] = copyMetadataValue(value)
				}
				continue
			case nil, bool, json.Number, int, int8, int16, int32, int64, uint, uint8, uint16, uint32, uint64, float32, float64:
				target[key] = value
				continue
			default:
				continue
			}
		}
		if tags, ok := metadataStrings(existing); ok {
			if text, scalar := value.(string); scalar {
				incoming = []string{text}
			}
			target[key] = dedupeStrings(append(tags, incoming...))
		} else if _, structured := existing.([]any); !structured {
			target[key] = value
		}
	}
	return target
}

func metadataStrings(value any) ([]string, bool) {
	var out []string
	switch list := value.(type) {
	case []string:
		for _, s := range list {
			if s != "" {
				out = append(out, s)
			}
		}
	case []any:
		for _, v := range list {
			s, ok := v.(string)
			if !ok {
				return nil, false
			}
			if s != "" {
				out = append(out, s)
			}
		}
	default:
		return nil, false
	}
	return out, true
}

func copyMetadataValue(value any) any {
	switch v := value.(type) {
	case []string:
		return append([]string(nil), v...)
	case []any:
		out := make([]any, len(v))
		for i, item := range v {
			out[i] = copyMetadataValue(item)
		}
		return out
	case map[string]any:
		out := make(map[string]any, len(v))
		for k, item := range v {
			out[k] = copyMetadataValue(item)
		}
		return out
	default:
		return v
	}
}

// dedupeStrings removes duplicates while preserving order.
func dedupeStrings(input []string) []string {
	seen := make(map[string]struct{}, len(input))
	out := make([]string, 0, len(input))
	for _, s := range input {
		if _, ok := seen[s]; !ok {
			seen[s] = struct{}{}
			out = append(out, s)
		}
	}
	return out
}
