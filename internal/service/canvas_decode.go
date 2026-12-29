package service

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"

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
	normalized := dsl.NormalizeForRun(object)
	// A saved version or a resumed session can differ from the current draft.
	if hasIngestionComponents(normalized) {
		return nil, fmt.Errorf("Document processing requires an ingestion pipeline.")
	}
	return decodeCanvasFromDSL(normalized)
}

func decodeCanvasFromDSL(object map[string]any) (*canvas.Canvas, error) {
	graph, err := canvas.DecodeFromDSL(object)
	if err != nil {
		return nil, fmt.Errorf("Invalid agent DSL components.")
	}
	if graph.Version > 1 {
		return nil, fmt.Errorf("Unsupported agent DSL version.")
	}
	return graph, nil
}
