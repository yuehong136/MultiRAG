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

package service

import (
	"context"
	"errors"
	"fmt"
	"strings"

	"github.com/google/uuid"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/ingestion/pipeline"
)

func ValidateParserID(id string) error {
	r, err := pipeline.DefaultRegistry()
	if err != nil {
		return fmt.Errorf("builtin pipeline registry unavailable: %w", err)
	}
	if !r.IsValid(id) {
		refs := r.Refs()
		if len(refs) == 1 {
			return fmt.Errorf("Input should be '%s'", refs[0])
		}
		return fmt.Errorf("Input should be '%s' or '%s'", strings.Join(refs[:len(refs)-1], "', '"), refs[len(refs)-1])
	}
	return nil
}

// Settings for dataset-wide indexes and metadata are independent of the
// selected canvas. Changing them must not require the old canvas to exist.
func DatasetSettings(config map[string]any) map[string]any {
	var shared map[string]any
	for _, key := range []string{"llm_id", "raptor", "graphrag", "metadata", "built_in_metadata", "enable_metadata", "compilation_template_group_id"} {
		if value, exists := config[key]; exists {
			if shared == nil {
				shared = make(map[string]any)
			}
			shared[key] = value
		}
	}
	return shared
}

const MaximumTaskPageNumber = int64(100000000)

// NormalizeDatasetID maps UUIDs of any version to the storage key. Nil is reserved.
func NormalizeDatasetID(id string) (string, error) {
	parsed, err := uuid.Parse(id)
	if err != nil || parsed == uuid.Nil {
		return "", errors.New("Invalid UUID format")
	}
	return strings.ReplaceAll(parsed.String(), "-", ""), nil
}

// Dataset configuration compares base names across instances. Retrieval also
// verifies every active tenant binding before sharing one query vector. A
// registered reference always takes precedence over a cached display name.
func ValidateDatasetEmbeddingModels(ctx context.Context, kbs []*entity.Knowledgebase, provider *ModelProviderService, retrieval bool) (string, error) {
	var first string
	var space EmbeddingModelIdentity
	for i, kb := range kbs {
		selector := kb.EmbdID
		var resolved EmbeddingModelIdentity
		_, registered := RegisteredSelector(selector)
		switch {
		case kb.TenantEmbdID == nil && selector == "":
		// No embedding configured. Do not implicitly load a tenant default.
		case retrieval || registered || kb.TenantEmbdID != nil:
			var err error
			selector, err = retrievalModelSelector(ctx, kb.TenantID, entity.ModelTypeEmbedding, kb.TenantEmbdID, selector)
			if err != nil {
				return "", fmt.Errorf("embedding selector unavailable: %w", err)
			}
			if kb.TenantEmbdID != nil {
				resolved, err = provider.ResolvedEmbeddingIdentityByID(ctx, kb.TenantID, *kb.TenantEmbdID)
			} else {
				resolved, err = provider.ResolvedEmbeddingIdentity(ctx, kb.TenantID, selector)
			}
			if err != nil {
				return "", fmt.Errorf("embedding binding unavailable: %w", err)
			}
		case strings.Contains(selector, "@"):
			name, _, _, err := splitModelInstance(selector)
			if err != nil {
				return "", err
			}
			resolved.Model = name
		default:
			resolved.Model = selector
		}
		if i == 0 {
			first, space = selector, resolved
		} else if resolved.Model != space.Model || (retrieval && resolved != space) {
			return "", ErrMixedEmbeddingModels
		}
	}
	return first, nil
}

// Filter only the component portion of mixed parser_config. Do not copy
// wiring, removed node IDs, or undeclared parameters into a new pipeline.
func FilterPipelineParams(defaults, values map[string]any) map[string]any {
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
	base := common.GetParserConfig(parserID, common.DeepMergeMaps(defaults, FilterPipelineParams(defaults, saved)))
	changes := FilterPipelineParams(defaults, patch)
	config := common.DeepMergeMaps(base, changes)
	if err := mergeChildSettings(config, changes); err != nil {
		return nil, err
	}
	components, _ := dsl["components"].(map[string]any)
	parsers := make(map[string]bool)
	for id, raw := range components {
		node, _ := raw.(map[string]any)
		obj, _ := node["obj"].(map[string]any)
		if obj["component_name"] == "Parser" {
			parsers[id] = true
		}
		params, _ := config[id].(map[string]any)
		edited, _ := changes[id].(map[string]any)
		for flat, key := range BuiltinParserKeys(id, obj["component_name"]) {
			if v, ok := edited[key]; ok {
				config[flat] = v
			} else if v, ok := config[flat]; ok && params != nil {
				params[key] = v
			}
		}
	}
	if err := pipeline.NormalizeParserConfigPages(config, parsers); err != nil {
		return nil, err
	}
	return config, nil
}

// Apply explicit fields before inherited ones. Treating a sparse nested
// patch as a complete config could erase the saved switch or delimiter.
func mergeChildSettings(config, changes map[string]any) error {
	raw, hasNested := changes["parent_child"]
	flag, hasFlag := changes["enable_children"]
	value, hasValue := changes["children_delimiter"]
	if !hasNested && !hasFlag && !hasValue {
		return nil
	}
	patch, ok := raw.(map[string]any)
	if hasNested && !ok {
		return errors.New("parent_child must be an object")
	}
	if next, present := patch["use_parent_child"]; present {
		if previous, valid := flag.(bool); hasFlag && (!valid || next != previous) {
			return errors.New("parent_child and enable_children conflict")
		}
		flag, hasFlag = next, true
	}
	if next, present := patch["children_delimiter"]; present {
		if previous, valid := value.(string); hasValue && (!valid || next != previous) {
			return errors.New("nested and flat children_delimiter conflict")
		}
		value, hasValue = next, true
	}
	nested, _ := config["parent_child"].(map[string]any)
	enabled, _ := config["enable_children"].(bool)
	if old, ok := nested["use_parent_child"].(bool); ok {
		enabled = old
	}
	if hasFlag {
		enabled, ok = flag.(bool)
		if !ok {
			return errors.New("enable_children must be boolean")
		}
	} else if hasNested && len(patch) == 0 && !hasValue {
		enabled = false
	}
	delimiter, _ := nested["children_delimiter"].(string)
	if delimiter == "" {
		delimiter, _ = config["children_delimiter"].(string)
	}
	if delimiter == "" {
		delimiter = "\n"
	}
	if hasValue {
		delimiter, ok = value.(string)
		if !ok || delimiter == "" && (!hasFlag || enabled) {
			return errors.New("children_delimiter must be text and can be empty only when disabling children")
		}
	}
	if !enabled {
		nested = map[string]any{}
		delimiter = ""
	} else {
		if nested == nil {
			nested = map[string]any{}
		}
		nested["use_parent_child"], nested["children_delimiter"] = true, delimiter
	}
	config["parent_child"], config["enable_children"], config["children_delimiter"] = nested, enabled, delimiter
	return nil
}

func BuiltinParserKeys(id string, kind any) map[string]string {
	if id == "Extractor:AutoExtractDefault" && kind == "Extractor" {
		return map[string]string{"auto_keywords": "auto_keywords", "auto_questions": "auto_questions"}
	}
	if kind == "TokenChunker" {
		return map[string]string{"chunk_token_num": "chunk_token_size", "overlapped_percent": "overlapped_percent", "table_context_size": "table_context_size", "image_context_size": "image_context_size"}
	}
	return nil
}
