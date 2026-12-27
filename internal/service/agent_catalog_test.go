package service

import (
	"slices"
	"testing"
)

func TestCatalogCategorySelection(t *testing.T) {
	for _, raw := range []string{"other", "agent_canvas,unknown", "compilation_template_group,", ",agent_canvas", ","} {
		if _, err := catalogCategories(raw); err == nil {
			t.Errorf("invalid selection %q", raw)
		}
	}
	for raw, want := range map[string][]string{
		"":                           nil,
		"compilation_template_group": {"compilation_template_group"},
		"agent_canvas, dataflow_canvas, agent_canvas": {"agent_canvas", "dataflow_canvas"},
		"dataflow_canvas,compilation_template_group":  {"dataflow_canvas", "compilation_template_group"},
	} {
		if got, err := catalogCategories(raw); err != nil || !slices.Equal(got, want) {
			t.Fatal(raw, got, want, err)
		}
	}
}
