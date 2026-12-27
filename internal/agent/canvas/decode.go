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

package canvas

import (
	"bytes"
	"encoding/json"
	"fmt"
	"maps"
	"multirag/internal/agent/dsl"
	"slices"
)

// DecodeFromDSL converts a canonical canvas DSL map into a Canvas.
// It accepts both canonical IMPORT shape (`obj.component_name`) and the
// normalized flat shape (`name`/`params`) that NormalizeForCanvas emits.
func DecodeFromDSL(raw map[string]any) (*Canvas, error) {
	if len(raw) == 0 {
		return nil, fmt.Errorf("canvas: empty DSL")
	}
	rawComps, ok := raw["components"].(map[string]any)
	if !ok || len(rawComps) == 0 {
		return nil, fmt.Errorf("canvas: no components")
	}
	// Keep the original caller's maps intact, including saved history, retrieval
	// and numeric configuration. Normalize the component envelopes only.
	// Saved Python runs keep one reference aggregate per turn and serialize
	// history as role/value pairs. Convert only this invocation's copy.
	normalized := maps.Clone(raw)
	if turns, ok := normalized["retrieval"].([]any); ok {
		current := map[string]any{}
		if len(turns) > 0 {
			last, ok := turns[len(turns)-1].(map[string]any)
			if !ok {
				return nil, fmt.Errorf("Invalid agent retrieval turn.")
			}
			current = maps.Clone(last)
			if byID, ok := current["chunks"].(map[string]any); ok {
				chunks := make([]any, 0, len(byID))
				for _, id := range slices.Sorted(maps.Keys(byID)) {
					chunks = append(chunks, byID[id])
				}
				current["chunks"] = chunks
			}
		}
		normalized["retrieval"] = current
	}
	if entries, ok := normalized["history"].([]any); ok {
		history, err := decodeHistory(entries)
		if err != nil {
			return nil, err
		}
		normalized["history"] = history
	}
	if entries, ok := normalized["memory"].([]any); ok {
		normalized["memory"] = decodeMemory(entries)
	}

	components := make(map[string]any, len(rawComps))
	for id, value := range rawComps {
		comp, ok := value.(map[string]any)
		if !ok || comp == nil {
			return nil, fmt.Errorf("canvas: invalid component %q", id)
		}
		comp = maps.Clone(comp)
		obj, exists := comp["obj"]
		if !exists {
			comp["obj"] = map[string]any{"component_name": comp["name"], "params": comp["params"]}
		} else if fields, ok := obj.(map[string]any); ok {
			if _, set := comp["downstream"]; !set {
				comp["downstream"] = fields["downstream"]
			}
		}
		components[id] = comp
	}
	normalized["components"] = components
	data, err := json.Marshal(normalized)
	if err != nil {
		return nil, fmt.Errorf("canvas: encode DSL: %w", err)
	}
	var graph Canvas
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	if err := decoder.Decode(&graph); err != nil {
		return nil, fmt.Errorf("canvas: decode DSL: %w", err)
	}
	for id, comp := range graph.Components {
		if comp.Obj.ComponentName == "" {
			return nil, fmt.Errorf("canvas: component %q has empty component_name", id)
		}
	}
	graph.NodeParents = dsl.NodeParents(raw)
	return &graph, nil
}

// Canvas.get_history accepts text or a saved component output. UI-only
// messages store their commands in the output or its a2ui field.
func canvasHistoryContent(value any) (any, error) {
	output, ok := value.(map[string]any)
	if !ok {
		return value, nil
	}
	if content := output["content"]; content != nil && content != "" {
		return content, nil
	}
	ui, _ := output["a2ui"].(map[string]any)
	commands, ok := ui["commands"].([]any)
	if !ok {
		commands, ok = output["commands"].([]any)
	}
	if !ok {
		return "", nil
	}
	encoded, err := json.Marshal(commands)
	return string(encoded), err
}

func decodeHistory(items []any) ([]map[string]any, error) {
	history := make([]map[string]any, 0, len(items))
	for _, item := range items {
		var role string
		var payload any
		switch value := item.(type) {
		case []any: // Persisted Canvas shape: [role, payload].
			if len(value) < 2 {
				continue
			}
			role, _ = value[0].(string)
			payload = value[1]
		case map[string]any: // Runtime shape: {role, content/payload}.
			role, _ = value["role"].(string)
			if preserved, exists := value["payload"]; exists {
				payload = preserved
			} else {
				payload = value["content"]
			}
		default:
			continue
		}
		if role == "" {
			continue
		}
		content, err := canvasHistoryContent(payload)
		if err != nil {
			return nil, err
		}
		history = append(history, map[string]any{
			"role":    role,
			"content": content,
			"payload": payload,
		})
	}
	return history, nil
}

// decodeMemory restores [user, assistant, tool summary] entries.
func decodeMemory(items []any) []map[string]any {
	memory := make([]map[string]any, 0, len(items))
	for _, item := range items {
		switch value := item.(type) {
		case []any: // [[user_query, assistant_response, tool_summary], ...]
			if len(value) < 3 {
				continue
			}
			memory = append(memory, map[string]any{
				"user":      value[0],
				"assistant": value[1],
				"summary":   value[2],
			})
		case map[string]any:
			memory = append(memory, map[string]any{
				"user":      value["user"],
				"assistant": value["assistant"],
				"summary":   value["summary"],
			})
		}
	}
	return memory
}

// EncodeHistory converts runtime conversation entries back to the Python DSL
// list-of-pairs shape: [[role, payload], ...].
func EncodeHistory(history []map[string]any) []any {
	out := make([]any, 0, len(history))
	for _, entry := range history {
		role, _ := entry["role"].(string)
		if role == "" {
			continue
		}
		payload, exists := entry["payload"]
		if !exists {
			payload = entry["content"]
		}
		out = append(out, []any{role, payload})
	}
	return out
}

// EncodeMemory converts runtime tool-call memory back to Python's
// [[user, assistant, summary], ...] DSL shape.
func EncodeMemory(memory []map[string]any) []any {
	out := make([]any, 0, len(memory))
	for _, entry := range memory {
		out = append(out, []any{entry["user"], entry["assistant"], entry["summary"]})
	}
	return out
}
