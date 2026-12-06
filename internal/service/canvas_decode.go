package service

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"slices"

	"multirag/internal/agent/canvas"
	"multirag/internal/agent/dsl"
	"multirag/internal/entity"
)

func decodeAgentDSL(raw json.RawMessage) (entity.JSONMap, error) {
	var value entity.JSONMap
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	if err := d.Decode(&value); err != nil || value == nil {
		return nil, fmt.Errorf("dsl must be a JSON object")
	}
	if err := d.Decode(new(any)); !errors.Is(err, io.EOF) {
		return nil, fmt.Errorf("dsl must contain one JSON object")
	}
	return value, nil
}

// decodeExecutableCanvas normalizes the runtime copy before decoding it into
// Eino's component model. The wire representation remains suitable for Python
// and the editor, and numbers are kept exact on both decode passes.
func decodeExecutableCanvas(raw json.RawMessage) (*canvas.Canvas, error) {
	object, err := decodeAgentDSL(raw)
	if err != nil {
		return nil, err
	}
	components, _ := object["components"].(map[string]any)
	if len(components) == 0 || len(components) > 256 {
		return nil, fmt.Errorf("Agent DSL must contain 1 to 256 components.")
	}
	return decodeCanvasFromDSL(dsl.NormalizeForRun(object))
}

func decodeCanvasFromDSL(object map[string]any) (*canvas.Canvas, error) {
	// Saved Python runs keep one reference aggregate per turn and serialize
	// history as role/value pairs. Convert only this invocation's copy.
	object = maps.Clone(object)
	if turns, ok := object["retrieval"].([]any); ok {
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
		object["retrieval"] = current
	}
	if entries, ok := object["history"].([]any); ok {
		history := slices.Clone(entries)
		for i, entry := range entries {
			pair, ok := entry.([]any)
			if !ok {
				continue
			}
			if len(pair) != 2 {
				return nil, fmt.Errorf("Invalid agent history turn.")
			}
			role, ok := pair[0].(string)
			if !ok {
				return nil, fmt.Errorf("Invalid agent history role.")
			}
			content, err := canvasHistoryContent(pair[1])
			if err != nil {
				return nil, err
			}
			history[i] = map[string]any{"role": role, "content": content}
		}
		object["history"] = history
	}
	raw, err := json.Marshal(object)
	if err != nil {
		return nil, fmt.Errorf("Invalid agent DSL.")
	}
	var graph canvas.Canvas
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	if err := decoder.Decode(&graph); err != nil || len(graph.Components) == 0 {
		return nil, fmt.Errorf("Invalid agent DSL components.")
	}
	if graph.Version > 1 {
		return nil, fmt.Errorf("Unsupported agent DSL version.")
	}
	graph.NodeParents = dsl.NodeParents(object)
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
