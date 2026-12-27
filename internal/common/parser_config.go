package common

import "strings"

// deepCopyMap duplicates a JSON-like map so later merges do not mutate shared defaults.
func deepCopyMap(source map[string]interface{}) map[string]interface{} {
	if source == nil {
		return nil
	}

	cloned := make(map[string]interface{}, len(source))
	for key, value := range source {
		cloned[key] = deepCopyValue(value)
	}
	return cloned
}

// deepCopyValue recursively copies nested maps and slices inside parser_config values.
func deepCopyValue(value interface{}) interface{} {
	switch typedValue := value.(type) {
	case map[string]interface{}:
		return deepCopyMap(typedValue)
	case []interface{}:
		cloned := make([]interface{}, len(typedValue))
		for idx, item := range typedValue {
			cloned[idx] = deepCopyValue(item)
		}
		return cloned
	default:
		return typedValue
	}
}

// DeepMergeMaps applies override onto base while preserving nested defaults such as raptor/graphrag.
func DeepMergeMaps(base, override map[string]interface{}) map[string]interface{} {
	merged := deepCopyMap(base)
	if merged == nil {
		merged = make(map[string]interface{})
	}
	if override == nil {
		return merged
	}

	for key, value := range override {
		overrideMap, overrideIsMap := value.(map[string]interface{})
		existingMap, existingIsMap := merged[key].(map[string]interface{})
		if overrideIsMap && existingIsMap {
			merged[key] = DeepMergeMaps(existingMap, overrideMap)
			continue
		}
		merged[key] = deepCopyValue(value)
	}
	return merged
}

// CanonicalParserID resolves stored aliases without rewriting existing records.
func CanonicalParserID(id string) string {
	if id == "naive" {
		return "general"
	}
	return id
}

// GetParserConfig builds the final parser_config stored on a dataset:
// base defaults -> chunk-method defaults -> caller overrides.
func GetParserConfig(parserID string, parserConfig map[string]interface{}) map[string]interface{} {
	baseDefaults := map[string]interface{}{
		"table_context_size": 0,
		"image_context_size": 0,
	}

	defaultConfigs := map[string]map[string]interface{}{
		"general": {
			"layout_recognize": "DeepDOC",
			"chunk_token_num":  512,
			"delimiter":        "\n",
			"auto_keywords":    0,
			"auto_questions":   0,
			"html4excel":       false,
			"topn_tags":        3,
		},
	}

	merged := DeepMergeMaps(baseDefaults, defaultConfigs[CanonicalParserID(parserID)])
	return DeepMergeMaps(merged, parserConfig)
}

// ExtractPipelineDefaults returns editable node parameters. File inputs and
// output declarations belong to the canvas and are never dataset settings.
func ExtractPipelineDefaults(dsl map[string]any) map[string]any {
	if inner, ok := dsl["dsl"].(map[string]any); ok {
		dsl = inner
	}
	components, _ := dsl["components"].(map[string]any)
	var defaults map[string]any
	for id, raw := range components {
		node, _ := raw.(map[string]any)
		obj, _ := node["obj"].(map[string]any)
		name, _ := obj["component_name"].(string)
		params, _ := obj["params"].(map[string]any)
		if id == "" || name == "" || name == "File" || params == nil {
			continue
		}
		editable := deepCopyMap(params)
		if name == "Parser" {
			FlattenParserSetups(editable)
		}
		delete(editable, "outputs")
		if defaults == nil {
			defaults = make(map[string]any)
		}
		defaults[id] = editable
	}
	return defaults
}

// FlattenParserSetups expands legacy families on an isolated parameter map.
// Direct families replace their whole legacy counterpart, including {}.
func FlattenParserSetups(params map[string]any) {
	families, ok := params["setups"].(map[string]any)
	if !ok {
		return
	}
	delete(params, "setups")
	for family, options := range families {
		if family == "outputs" || family == "setups" {
			continue
		}
		if _, direct := params[family]; !direct {
			params[family] = options
		}
	}
}

// MergePipelineParameters seeds only edited parameter keys missing from the
// saved node. A saved key already replaces the entire canvas value at runtime.
func MergePipelineParameters(saved, patch, defaults map[string]any, parserIDs map[string]bool) map[string]any {
	base := DeepMergeMaps(nil, saved)
	changes := deepCopyMap(patch)
	for id, raw := range changes {
		edit, ok := raw.(map[string]any)
		node, known := defaults[id].(map[string]any)
		if !ok || (!known && !parserIDs[id]) {
			continue
		}
		current, _ := base[id].(map[string]any)
		if current == nil {
			current = make(map[string]any)
			base[id] = current
		}
		if parserIDs[id] {
			FlattenParserSetups(current)
			FlattenParserSetups(edit)
		}
		for key := range edit {
			if _, exists := current[key]; !exists {
				if value, found := node[key]; found {
					current[key] = value
				}
			}
		}
	}
	return DeepMergeMaps(base, changes)
}

// InjectExtractorLLMID fills unconfigured extractors with the dataset default.
// Old canvases use an underscore between the operator and its instance ID.
func InjectExtractorLLMID(config map[string]any, modelID string) bool {
	if strings.TrimSpace(modelID) == "" {
		return false
	}
	updated := false
	for id, raw := range config {
		key := strings.ToLower(id)
		if !strings.HasPrefix(key, "extractor:") && !strings.HasPrefix(key, "extractor_") {
			continue
		}
		if params, ok := raw.(map[string]any); ok && params != nil {
			if current, ok := params["llm_id"].(string); ok && strings.TrimSpace(current) != "" {
				continue
			}
			params["llm_id"] = modelID
			updated = true
		}
	}
	return updated
}

// IsDocumentParserSetting distinguishes global options from component IDs.
func IsDocumentParserSetting(key string) bool {
	switch key {
	case "auto_keywords", "auto_questions", "chunk_token_num", "delimiter", "graphrag",
		"html4excel", "layout_recognize", "parent_child", "enable_children", "children_delimiter",
		"raptor", "compilation_template_group_id", "tag_kb_ids", "topn_tags", "filename_embd_weight",
		"task_page_size", "pages", "image_context_size", "table_context_size", "toc_extraction",
		"overlapped_percent", "mineru_parse_method", "mineru_formula_enable", "mineru_table_enable",
		"mineru_lang", "enable_metadata", "metadata", "built_in_metadata", "llm_id", "analyze_hyperlink",
		"hyperlink_urls", "video_prompt", "table_column_overrides", "table_column_mode", "table_column_roles",
		"ext", "field_map", "table_column_names":
		return true
	}
	return false
}
