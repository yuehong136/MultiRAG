package service

import (
	"testing"

	catalog "multirag/api/db/init_data/compilation_templates"
	"multirag/internal/entity"
)

func TestCompilationTemplateRules(t *testing.T) {
	items, err := catalog.Builtins()
	if err != nil {
		t.Fatal(err)
	}
	for _, template := range items {
		data := CompilationTemplateInput{Kind: template["kind"].(string), Name: template["display_name"].(string), Config: template["config"].(map[string]any)}
		if err := validateCompilationTemplate(data); err != nil {
			t.Fatal("built-in rejected", data.Kind, err)
		}
	}
	for _, row := range []struct {
		kind   string
		config map[string]any
	}{
		{"datasetnav", map[string]any{}},
		{"wiki", map[string]any{"page_example": "old"}},
		{"tree", map[string]any{"raptor": map[string]any{"tree_order": 4.0}}},
		{"tree", map[string]any{"raptor": map[string]any{"threshold": .3}}},
		{"tree", map[string]any{"raptor": map[string]any{"clustering_threshold": false}}},
		{"tree", map[string]any{"raptor": map[string]any{"clustering_ratio": 1.01}}},
		{"tree", map[string]any{"raptor": map[string]any{"max_token": 511.0}}},
		{"list", map[string]any{"rechunk": "true"}},
		{"session_graph", map[string]any{"kind": "knowledge_graph", "rechunk": true}},
		{"timeline", map[string]any{"synthesis": map[string]any{"enabled": true}}},
		{"knowledge_graph", map[string]any{"entity": map[string]any{"fields": []any{map[string]any{"type": "a", "description": "x"}, map[string]any{"type": "a", "description": "x"}}}}},
	} {
		if err := validateCompilationTemplate(CompilationTemplateInput{Name: "invalid", Kind: row.kind, Config: row.config}); err == nil {
			t.Fatal("invalid config accepted", row.kind)
		}
	}
	for _, kind := range []string{"tree", "wiki"} {
		group := entity.CompilationTemplateGroup{}
		var inputs []CompilationTemplateInput
		for _, name := range []string{"first", "second"} {
			inputs = append(inputs, CompilationTemplateInput{Name: name, Kind: kind, Config: map[string]any{"raptor": map[string]any{"rechunk": true}}})
		}
		if err := groupTemplates(nil, &group, inputs, true); err == nil {
			t.Fatal("conflicting templates", kind)
		}
	}
}
