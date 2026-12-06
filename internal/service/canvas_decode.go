package service

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"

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
	// Python persists an empty retrieval list after reset. Go materializes its
	// aggregate as a map while running, leaving the editor representation intact.
	if list, ok := object["retrieval"].([]any); ok && len(list) == 0 {
		object = maps.Clone(object)
		object["retrieval"] = map[string]any{}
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
