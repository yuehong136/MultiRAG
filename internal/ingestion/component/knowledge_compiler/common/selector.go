package common

import (
	"errors"
	"fmt"
	"strings"
)

// Selector represents one compiler source. Empty drafts can be edited but
// may not run until one of the three sources is selected.
type Selector struct {
	GroupID           string
	TemplateID        string
	BuiltinCompilerID string
}

func ParseSelector(raw map[string]any, required bool) (Selector, error) {
	var result Selector
	for _, name := range []string{"variant", "compilation_template_ids", "template_ids", "compilation_template_group_ids", "template_group_ids", "group_ids"} {
		if _, ok := raw[name]; ok {
			return result, errors.New("compiler selection has changed; select one group, template, or built-in compiler")
		}
	}
	for _, field := range []struct {
		name   string
		target *string
	}{
		{"compilation_template_group_id", &result.GroupID},
		{"compilation_template_id", &result.TemplateID},
		{"builtin_compiler_id", &result.BuiltinCompilerID},
	} {
		v, present := raw[field.name]
		if !present {
			continue
		}
		value, ok := v.(string)
		if !ok || strings.TrimSpace(value) == "" || result != (Selector{}) {
			return Selector{}, errors.New("expected exactly one nonempty compiler selection")
		}
		*field.target = strings.TrimSpace(value)
	}
	if required && result == (Selector{}) {
		return result, errors.New("select a compilation template group, template, or built-in compiler")
	}
	return result, nil
}

// ValidateCanvasSelectors checks the persisted runtime parameters and the
// editable graph mirror together. A draft can omit its choice until release.
func ValidateCanvasSelectors(definition map[string]any, required bool) error {
	if wrapped, ok := definition["dsl"].(map[string]any); ok {
		definition = wrapped
	}
	components, _ := definition["components"].(map[string]any)
	choices := map[string]Selector{}
	invalid := errors.New("compiler selection has changed; select one group, template, or built-in compiler")
	for key, item := range components {
		node, _ := item.(map[string]any)
		obj, _ := node["obj"].(map[string]any)
		name, _ := obj["component_name"].(string)
		if !strings.EqualFold(strings.TrimSpace(name), "Compiler") {
			continue
		}
		extra, _ := node["params"].(map[string]any)
		for _, wrapper := range []map[string]any{node, obj, extra} {
			if misplaced, err := ParseSelector(wrapper, false); err != nil || misplaced != (Selector{}) {
				return invalid
			}
		}
		params, ok := obj["params"].(map[string]any)
		if _, present := obj["params"]; present && !ok {
			return invalid
		}
		selected, err := ParseSelector(params, required)
		if err != nil {
			return invalid
		}
		choices[key] = selected
	}
	graph, _ := definition["graph"].(map[string]any)
	nodes, _ := graph["nodes"].([]any)
	seen := map[string]bool{}
	for _, item := range nodes {
		node, _ := item.(map[string]any)
		key, _ := node["id"].(string)
		expected, ok := choices[key]
		if !ok {
			continue
		}
		data, _ := node["data"].(map[string]any)
		if _, exists := data["form"]; !exists {
			continue
		}
		form, valid := data["form"].(map[string]any)
		actual, err := ParseSelector(form, required)
		if !valid || seen[key] || err != nil || actual != expected {
			return invalid
		}
		seen[key] = true
	}
	return nil
}

// KindToVariant preserves the original template kind as separate provenance.
func KindToVariant(kind string) (Variant, error) {
	switch kind {
	case "tree":
		return VariantTree, nil
	case "knowledge_graph", "session_graph", "session_essence", "page_index", "timeline", "hypergraph", "list", "set", "empty", "structure":
		return VariantStructure, nil
	case "mind_map", "mindmap":
		return VariantMindmap, nil
	case "wiki":
		return VariantWiki, nil
	default:
		return "", fmt.Errorf("%w: %s", ErrUnknownVariant, kind)
	}
}

func validateSemanticRechunk(kind string, cfg map[string]any) error {
	if raw, ok := cfg["rechunk_rules"]; ok {
		if _, valid := raw.(string); !valid {
			return errors.New("semantic rechunk rules must be text")
		}
	}
	raw, exists := cfg["rechunk"]
	if !exists {
		return nil
	}
	enabled, ok := raw.(bool)
	if !ok {
		return errors.New("semantic rechunk must be a boolean")
	}
	if enabled {
		switch kind {
		case "knowledge_graph", "mind_map", "page_index", "timeline", "hypergraph", "list", "set":
		default:
			return errors.New("semantic rechunk requires a document structure template")
		}
	}
	return nil
}

// SavedTemplates checks the entire ordered group before any model can run.
func SavedTemplates(rows []map[string]any) ([]Template, error) {
	if len(rows) == 0 {
		return nil, errors.New("empty compiler selection")
	}
	result := make([]Template, 0, len(rows))
	var rechunk bool
	seen := make(map[string]bool)
	for _, row := range rows {
		id, _ := row["id"].(string)
		kind, _ := row["kind"].(string)
		if strings.TrimSpace(id) == "" || seen[id] {
			return nil, errors.New("missing or duplicated template ID")
		}
		seen[id] = true
		variant, err := KindToVariant(kind)
		if err != nil {
			return nil, err
		}
		if variant == VariantWiki && len(rows) != 1 {
			return nil, errors.New("a wiki requires a dedicated group")
		}
		cfg, ok := row["config"].(map[string]any)
		if !ok || cfg == nil {
			return nil, errors.New("invalid compilation template config")
		}
		cfg = copyValue(cfg).(map[string]any)
		internalKind := kind
		if kind == "session_graph" || kind == "session_essence" {
			internalKind = "knowledge_graph"
		}
		if declared, present := cfg["kind"]; present && declared != internalKind {
			return nil, errors.New("compilation template kind mismatch")
		}
		cfg["kind"] = internalKind
		if variant == VariantWiki {
			mode, err := TemplateMode(cfg)
			if err != nil {
				return nil, err
			}
			cfg["mode"] = mode
		}
		if err := validateSemanticRechunk(kind, cfg); err != nil {
			return nil, err
		}
		if variant == VariantTree {
			if raw, present := cfg["raptor"]; present {
				settings, ok := raw.(map[string]any)
				if !ok {
					return nil, errors.New("invalid tree settings")
				}
				if raw, present := settings["tree_order"]; present {
					order, ok := raw.(float64)
					if !ok || order < 2 || order > 16 || order != float64(int(order)) {
						return nil, errors.New("invalid tree order")
					}
				}
				if value, present := settings["rechunk"]; present {
					enabled, ok := value.(bool)
					if !ok || (enabled && rechunk) {
						return nil, errors.New("invalid tree rechunk selection")
					}
					rechunk = rechunk || enabled
				}
			}
		}
		result = append(result, Template{ID: id, Kind: kind, Variant: variant, ParserConfig: cfg})
	}
	return result, nil
}
