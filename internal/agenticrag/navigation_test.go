package agenticrag

import (
	"multirag/internal/entity"
	"testing"
)

func TestAgenticOutlineRelationAndTemplateBoundaries(t *testing.T) {
	scope := Scope{KB: &entity.Knowledgebase{ID: "kb", TenantID: "t"}, Documents: []string{"doc"}}
	entityRow := product{ID: "node", Tenant: "t", Dataset: "kb", Document: "kb", Scope: "dataset", Merged: 1, Available: 1, Kind: "knowledge_graph", Variant: "structure", Templates: []string{"template"}, Sources: []string{"doc"}, Chunks: []string{"id"}, Name: "Atlas", Text: `{"aliases":["World"]}`}
	edge := entityRow
	edge.ID = "edge"
	edge.Name = ""
	edge.From = "Moon"
	edge.To = "Atlas"
	edge.Text = "relation"
	other := edge
	other.Templates = []string{"other"}
	otherSource := edge
	otherSource.Sources = []string{"else"}
	mind := entityRow
	mind.Kind = "mind_map"
	mind.Variant = "mindmap"
	if !entityRow.accepts(Ontology, scope) || entityRow.accepts(Mindmap, scope) || !mind.accepts(Mindmap, scope) || mind.accepts(Ontology, scope) || otherSource.accepts(Ontology, scope) {
		t.Fatal("invalid scope")
	}
	rows := candidates([]product{entityRow, edge, other, otherSource}, "World")
	if len(rows) != 2 || rows[0].ID != "node" || rows[1].ID != "edge" {
		t.Fatal(rows)
	}
	if got := candidates([]product{entityRow, edge}, "unrelated"); len(got) > 0 {
		t.Fatal(got)
	}
	for _, change := range []func(*product){func(p *product) { p.Tenant = "other" }, func(p *product) { p.Dataset = "other" }, func(p *product) { p.Available = 0 }, func(p *product) { p.Merged = 0 }, func(p *product) { p.Templates = nil }, func(p *product) { p.Chunks = nil }, func(p *product) { p.Sources = nil }} {
		row := entityRow
		change(&row)
		if row.accepts(Ontology, scope) {
			t.Error(row)
		}
	}
}
