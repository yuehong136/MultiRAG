package infinity

import (
	"slices"
	"strings"
	"testing"
)

func TestCompilationEncodingAndFilters(t *testing.T) {
	fields := []string{"source_chunk_ids", "source_doc_ids", "compilation_template_ids", "doc_ids_kwd", "entity_names_kwd", "outlinks_kwd", "related_kb_pages_kwd", "rechunked_from_chunk_ids"}
	for _, field := range fields {
		for _, kind := range []string{"Json", "Varchar"} {
			items := []string{"A", "AA", "新 文", "O'Reilly", "a_b%", "A"}
			payload, err := encodeCompilationList(items, kind)
			if err != nil || !slices.Equal(decodeCompilationList(payload), items) {
				t.Fatal(field, kind, payload, err)
			}
			values := map[string]columnInfo{field: {Type: kind}}
			row := transformChunkFields(map[string]any{field: []any{}, "img_id": nil, "rank_int": 0, "tag_kwd": []string{}, "enabled": false}, nil)
			if err := encodeCompilationFields(row, values); err != nil {
				t.Fatal(err)
			}
			if _, ok := row["img_id"]; ok || row["rank_int"] != 0 || row["enabled"] != false || row["tag_kwd"] != "" || (row[field] == "[]") != (kind == "Json") {
				t.Fatal("invalid optional fields", row)
			}
			for _, item := range items {
				clause, err := strictFilterFromCondition(map[string]any{field: item}, values)
				if err != nil || strings.Contains(clause, "json_contains") != (kind == "Json") {
					t.Fatal(field, kind, clause, err)
				}
			}
			for _, bad := range []any{nil, []any{}, 1, []any{"x", nil}} {
				if _, err := strictFilterFromCondition(map[string]any{field: bad}, values); err == nil {
					t.Fatal("filter broadened", bad)
				}
			}
		}
	}
	if _, err := strictFilterFromCondition(map[string]any{"source_doc_ids": "x"}, map[string]columnInfo{}); err == nil {
		t.Fatal("accepted absent column")
	}
	if _, err := encodeCompilationList([]string{"bad###value"}, "varchar"); err == nil {
		t.Fatal("ambiguous delimiter accepted")
	}
	if fieldKeyword("parent_kwd") || compilationList("source_id") || compilationList("tag_kwd") {
		t.Fatal("changed unrelated field semantics")
	}
}
