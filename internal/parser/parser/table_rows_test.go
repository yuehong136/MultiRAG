package parser

import (
	"encoding/json"
	"math"
	"reflect"
	"testing"
)

func TestTableRowsHeaderRolesAndPhysicalKeys(t *testing.T) {
	input := [][]any{
		{}, {" ", nil}, {"\uFEFFname", "name", "name_2", "name", "name_4"},
		{"Alice", "Engineer", "Team A", "Paris", "North"},
		{},
		{"Alice", "Designer", "Team A", "Paris", "North"},
		{nil, "private"},
		{"\t", " ", nil},
	}
	want := []map[string]any{
		{"text": "- name: Alice\n- name_2: Team A\n- name_5: Paris\n- name_4: North", "doc_type_kwd": "text", "chunk_data": map[string]any{"name_3": "Engineer", "name_2": "Team A", "name_4": "North"}, "__table_row_key__": "0:3"},
		{"text": "- name: Alice\n- name_2: Team A\n- name_5: Paris\n- name_4: North", "doc_type_kwd": "text", "chunk_data": map[string]any{"name_3": "Designer", "name_2": "Team A", "name_4": "North"}, "__table_row_key__": "0:5"},
		{"text": "Row 6", "doc_type_kwd": "text", "chunk_data": map[string]any{"name_3": "private"}, "__table_row_key__": "0:6"},
	}
	for _, mode := range []string{"manual", "auto", ""} {
		t.Run(mode, func(t *testing.T) {
			setup := map[string]any{
				"column_mode":  mode,
				"column_roles": map[string]any{"name": "indexing", "name_3": "metadata", "name_5": "vectorize", "name_4": "both"},
				"column_names": []any{"name_4", "name_3"},
			}
			got, err := tableRows(input, 0, setup)
			if err != nil || !reflect.DeepEqual(got, want) {
				t.Fatalf("table rows = %#v, %v", got, err)
			}
		})
	}
}

func TestTableRowsSparseSheetsPreserveScalars(t *testing.T) {
	input := [][]any{
		{"code", "", "number", "active", "empty", "amount", "note", "Column_9"},
		{"001", nil, 0, false, " ", 1.25, "  a,b  ", nil, "tail"},
		{"0", "false"},
		{math.NaN(), []any{1}, map[string]any{}, math.Inf(1), nil, json.Number("bad")},
	}
	want := []map[string]any{
		{"text": "- code: 001\n- number: 0\n- active: false\n- amount: 1.25\n- note:   a,b  \n- Column_9_2: tail",
			"doc_type_kwd": "text", "chunk_data": map[string]any{"code": "001", "number": 0, "active": false, "amount": 1.25, "note": "  a,b  ", "Column_9_2": "tail"}, "__table_row_key__": "2:1"},
		{"text": "- code: 0\n- Column_2: false", "doc_type_kwd": "text", "chunk_data": map[string]any{"code": "0", "Column_2": "false"}, "__table_row_key__": "2:2"},
	}
	got, err := tableRows(input, 2, nil)
	if err != nil || !reflect.DeepEqual(got, want) {
		t.Fatalf("sheet 2: %#v, %v", got, err)
	}
	got, err = tableRows([][]any{{"title"}, {"Alice"}}, 3, map[string]any{"column_roles": map[string]string{"title": "vectorize"}})
	if err != nil || !reflect.DeepEqual(got, []map[string]any{{"text": "- title: Alice", "doc_type_kwd": "text", "chunk_data": map[string]any{}, "__table_row_key__": "3:1"}}) {
		t.Fatalf("sheet 3: %#v, %v", got, err)
	}
}

func TestTableRowsEmptyAndInvalidSetup(t *testing.T) {
	for _, input := range [][][]any{nil, {nil, {""}, {}}, {{"name"}}} {
		rows, err := tableRows(input, 0, nil)
		if err != nil || rows == nil || len(rows) != 0 {
			t.Fatalf("empty result = %#v, %v", rows, err)
		}
	}
	for _, setup := range []map[string]any{
		{"column_mode": "unknown"},
		{"column_roles": "metadata"},
		{"column_roles": map[string]any{"name": "unknown"}},
		{"column_roles": map[string]any{"name": nil}},
	} {
		if rows, err := tableRows([][]any{{"name"}, {"private"}}, 0, setup); err == nil || len(rows) != 0 {
			t.Fatalf("invalid setup yielded rows = %#v, %v", rows, err)
		}
	}
}
