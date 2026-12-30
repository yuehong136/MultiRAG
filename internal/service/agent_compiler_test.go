package service

import (
	"encoding/json"
	"testing"

	"multirag/agent/templates"
	"multirag/internal/entity"
)

func TestCompilerCanvasSaveReleaseAndReselection(t *testing.T) {
	var example struct{ DSL json.RawMessage }
	if err := json.Unmarshal(templates.Compiler, &example); err != nil {
		t.Fatal(err)
	}
	release := AgentRelease(true)
	title := "compiler"
	if _, err := validateAgentSave(&SaveAgentRequest{Title: &title, DSL: example.DSL, Release: &release}, true); err != nil {
		t.Fatal(err)
	}
	group := map[string]any{"compilation_template_group_id": "g"}
	child := map[string]any{"compilation_template_id": "t"}
	builtin := map[string]any{"builtin_compiler_id": "tree"}
	legacy := map[string]any{"compilation_template_group_ids": []string{"g", "h"}}
	empty := map[string]any{}
	for _, tc := range []struct {
		params, form   map[string]any
		draft, publish bool
	}{
		{group, group, true, true}, {child, child, true, true}, {builtin, builtin, true, true}, {empty, empty, true, false},
		{legacy, legacy, false, false}, {group, legacy, false, false}, {group, child, false, false},
		{map[string]any{"variant": "tree", "builtin_compiler_id": "tree"}, builtin, false, false},
	} {
		canvas := entity.JSONMap{"components": map[string]any{"C": map[string]any{"obj": map[string]any{"component_name": "Compiler", "params": tc.params}}}, "graph": map[string]any{"nodes": []any{map[string]any{"id": "C", "data": map[string]any{"form": tc.form}}}}}
		raw, err := json.Marshal(canvas)
		if err != nil {
			t.Fatal(err)
		}
		for _, create := range []bool{false, true} {
			for _, publish := range []AgentRelease{false, true} {
				want := tc.draft
				if publish {
					want = tc.publish
				}
				if _, err := validateAgentSave(&SaveAgentRequest{Title: &title, DSL: raw, Release: &publish}, create); (err == nil) != want {
					t.Fatal(create, publish, tc, err)
				}
				if err := validateStoredCompiler(canvas, bool(publish)); (err == nil) != want {
					t.Fatal(tc, err)
				}
			}
		}
	}
}
