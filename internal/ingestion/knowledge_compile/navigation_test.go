package knowledgecompile

import (
	"encoding/json"
	"slices"
	"testing"
)

func navigationRow(k scope, kind, role, content, template string) map[string]any {
	row := sample(k, "first", content, template)
	row["compile_kwd"] = kind
	row["compilation_template_kind_kwd"] = kind
	row["kc_kind"] = role
	return row
}

func TestNavigationInput(t *testing.T) {
	k := scope{"t", "kb"}
	tree := navigationRow(k, "tree", "root", " root title ", "r")
	second := navigationRow(k, "tree", "root", "alternative", "r2")
	page := navigationRow(k, "page_index", "entity", `{"name":"intro","description":"chapter   one"}`, "p")
	chapter := navigationRow(k, "page_index", "entity", `{"name":"conclusion","description":"chapter two"}`, "p2")
	ignored := []map[string]any{
		navigationRow(k, "tree", "summary", "not root", "t"),
		navigationRow(k, "page_index", "graph", `{"description":"duplicate"}`, "x"),
		navigationRow(k, "page_index", "entity", `{"name":"-1","description":"placeholder"}`, "x"),
		navigationRow(k, "wiki", "page", "wiki page", "wiki"),
		navigationRow(k, "knowledge_graph", "entity", `{"description":"other"}`, "g"),
	}
	for _, tc := range []struct {
		rows          []map[string]any
		kind, summary string
		templates     []string
		dim           int
	}{
		{[]map[string]any{tree, second, page}, "tree", "root title", []string{"r"}, 2},
		{[]map[string]any{page, tree, chapter}, "tree", "root title", []string{"r"}, 2},
		{[]map[string]any{page, page, chapter}, "page_index", "intro: chapter one\nconclusion: chapter two", []string{"p", "p2"}, 0},
		{nil, "", "", nil, 0},
	} {
		rows := append(ignored, tc.rows...)
		for _, row := range rows {
			row["kb_id"] = "kb"
			row["source_doc_ids"] = []string{"first"}
		}
		raw, err := json.Marshal(rows)
		if err != nil {
			t.Fatal(err)
		}
		in, err := navigationInput(k, "first", string(raw))
		if err != nil || in.Summary != tc.summary || in.CompileKind != tc.kind || !slices.Equal(in.TemplateIDs, tc.templates) || len(in.Embedding) != tc.dim {
			t.Fatal(in, err)
		}
		if tc.kind != "" {
			if _, err := navigationInput(k, "unrelated", string(raw)); err == nil {
				t.Fatal("accepted foreign document")
			}
		}
	}
}
