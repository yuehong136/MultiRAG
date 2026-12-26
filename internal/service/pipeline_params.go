package service

import (
	"errors"
	"fmt"
	"strings"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/ingestion/pipeline"
)

// selectDatasetParser resolves the mode before validating either selector. A
// form may post both fields when it switches between a builtin and a canvas.
func selectDatasetParser(mode *int, parser, canvas *string) (*string, *string, error) {
	if mode == nil {
		if parser != nil && canvas != nil {
			return nil, nil, errors.New("parser_id and pipeline_id are mutually exclusive")
		}
		return parser, canvas, nil
	}
	switch *mode {
	case 1:
		if parser == nil {
			fallback := "naive"
			parser = &fallback
		}
		return parser, nil, nil
	case 2:
		if canvas == nil || strings.TrimSpace(*canvas) == "" {
			return nil, nil, errors.New("pipeline_id is required for a canvas")
		}
		return nil, canvas, nil
	default:
		return nil, nil, errors.New("parse_type must be 1 or 2")
	}
}

// Filter only the component portion of mixed parser_config. Do not copy
// wiring, removed node IDs, or undeclared parameters into a new pipeline.
func filterPipelineParams(defaults, values map[string]any) map[string]any {
	cleaned := common.DeepMergeMaps(nil, values)
	for id, value := range cleaned {
		schema, known := defaults[id].(map[string]any)
		params, object := value.(map[string]any)
		if !known {
			if !common.IsDocumentParserSetting(id) && (strings.Contains(id, ":") || id == "File") {
				delete(cleaned, id)
			}
			continue
		}
		if !object {
			delete(cleaned, id)
			continue
		}
		if _, parser := schema["pdf"]; parser {
			common.FlattenParserSetups(params)
		}
		for key := range params {
			if _, ok := schema[key]; !ok {
				delete(params, key)
			}
		}
	}
	return cleaned
}

// BuiltinParserConfig uses a fresh template per call. Flat options are still
// consumed by the document task scheduler, metadata and indexing stages.
func BuiltinParserConfig(parserID string, saved, patch map[string]any) (entity.JSONMap, error) {
	dsl, err := pipeline.LoadBuiltinDSL(parserID)
	if err != nil {
		return nil, fmt.Errorf("load builtin parameters: %w", err)
	}
	defaults := common.ExtractPipelineDefaults(dsl)
	base := common.GetParserConfig(parserID, common.DeepMergeMaps(defaults, filterPipelineParams(defaults, saved)))
	changes := filterPipelineParams(defaults, patch)
	config := common.DeepMergeMaps(base, changes)
	components, _ := dsl["components"].(map[string]any)
	for id, raw := range components {
		node, _ := raw.(map[string]any)
		obj, _ := node["obj"].(map[string]any)
		params, _ := config[id].(map[string]any)
		edited, _ := changes[id].(map[string]any)
		for flat, key := range builtinParserKeys(id, obj["component_name"]) {
			if v, ok := edited[key]; ok {
				config[flat] = v
			} else if v, ok := config[flat]; ok && params != nil {
				params[key] = v
			}
		}
	}
	return config, nil
}

func builtinParserKeys(id string, kind any) map[string]string {
	if id == "Extractor:AutoExtractDefault" && kind == "Extractor" {
		return map[string]string{"auto_keywords": "auto_keywords", "auto_questions": "auto_questions"}
	}
	if kind == "TokenChunker" {
		return map[string]string{"chunk_token_num": "chunk_token_size", "overlapped_percent": "overlapped_percent", "table_context_size": "table_context_size", "image_context_size": "image_context_size"}
	}
	return nil
}
