package indexdoc

import (
	"encoding/json"
	"math"
	"reflect"
	"testing"
	"time"
)

func TestAggregateTableDocMetadataRoles(t *testing.T) {
	rows := []map[string]any{
		{"text": "first", "metadata": map[string]any{"country": "editor"}, "chunk_data": map[string]any{
			"title": "private", "country": "Brazil", "score": 0, "notes": "Keep, entire; cell", "other": "hidden",
		}},
		{"text": "second", "chunk_data": map[string]any{"country": "Japan", "score": false, "notes": ""}},
		{"text": "third", "chunk_data": map[string]any{"country": "Brazil", "score": "0", "notes": " \t"}},
		{"text": "fourth", "chunk_data": map[string]any{"score": 0, "notes": nil}},
	}
	config := map[string]any{
		"table_column_mode":  "manual",
		"table_column_roles": map[string]string{"title": "indexing", "country": "metadata", "score": "both"},
		"table_column_names": []string{"title", "country", "score", "notes", "country", "empty"},
	}
	metadata, err := ProcessChunksForPipeline(rows, "doc", "kb", "rows.csv", time.Unix(1, 0))
	if err != nil {
		t.Fatal(err)
	}
	before, err := json.Marshal(rows)
	if err != nil {
		t.Fatal(err)
	}
	got := AggregateTableDocMetadata(rows, config)
	want := map[string]any{
		"country": []any{"Brazil", "Japan"},
		"score":   []any{0, false, "0"},
		"notes":   []any{"Keep, entire; cell"},
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("metadata = %#v, want %#v", got, want)
	}
	after, err := json.Marshal(rows)
	if err != nil || string(before) != string(after) || metadata["country"] != "editor" {
		t.Fatal("aggregation changed explicit metadata or index cells")
	}
}

func TestAggregateTableDocMetadataSelection(t *testing.T) {
	rows := []map[string]any{
		nil, {}, {"chunk_data": "not a row"},
		{"chunk_data": map[string]any{"A": "text", "B": "selection", "C": "other", "": "no header"}},
	}
	sheet := map[string]any{"spreadsheet": map[string]any{
		"column_mode": "auto", "column_names": []any{"A", "B", 3, ""}, "column_roles": map[string]any{"A": "vectorize", "C": "both"},
	}}
	for _, tc := range []struct {
		name   string
		config map[string]any
		field  string
	}{
		{"nested spreadsheet", map[string]any{"Parser:one": sheet, "Tokenizer:one": sheet}, "B"},
		{"flat wins", map[string]any{"table_column_names": []any{"C"}, "Parser:one": sheet}, "C"},
		{"no column list", map[string]any{"table_column_roles": map[string]any{"A": "metadata", "B": "indexing", "C": "invalid"}}, "A"},
		{"explicit reset", map[string]any{"table_column_names": []any{}, "Parser:one": sheet}, ""},
		{"ambiguous parser", map[string]any{"Parser:one": sheet, "Parser:two": map[string]any{"spreadsheet": map[string]any{"column_names": []any{"A"}}}}, ""},
		{"no parser", nil, ""},
		{"wrong component", map[string]any{"Tokenizer:one": sheet}, ""},
		{"unknown mode", map[string]any{"table_column_mode": "all", "table_column_names": []any{"A"}}, ""},
		{"invalid roles", map[string]any{"table_column_roles": "invalid", "table_column_names": []any{"A"}}, ""},
		{"invalid names", map[string]any{"table_column_roles": map[string]any{"A": "both"}, "table_column_names": "A"}, ""},
		{"unknown role", map[string]any{"table_column_roles": map[string]any{"A": nil}, "table_column_names": []any{"A"}}, ""},
		{"empty names", map[string]any{"table_column_roles": map[string]any{"A": "both"}, "table_column_names": []any{"", nil}}, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := AggregateTableDocMetadata(rows, tc.config)
			if tc.field == "" {
				if len(got) != 0 {
					t.Fatalf("unexpected selection: %#v", got)
				}
				return
			}
			item := rows[3]["chunk_data"].(map[string]any)[tc.field]
			if !reflect.DeepEqual(got, map[string]any{tc.field: []any{item}}) {
				t.Fatalf("unexpected columns: %#v", got)
			}
		})
	}
}

func TestAggregateTableDocMetadataScalarCells(t *testing.T) {
	var rows []map[string]any
	for _, value := range []any{nil, []string{"tag"}, map[string]any{"ignored": "object"}, math.NaN(), math.Inf(1), json.Number("not-a-number"), false, 0, "0", 1.25, 1.25, true, "  raw  "} {
		rows = append(rows, map[string]any{"chunk_data": map[string]any{"value": value}})
	}
	got := AggregateTableDocMetadata(rows, map[string]any{"table_column_names": []any{"value"}})
	if !reflect.DeepEqual(got["value"], []any{false, 0, "0", 1.25, true, "  raw  "}) {
		t.Fatalf("unexpected values: %#v", got)
	}
}
