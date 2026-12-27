package component

import (
	"context"
	"reflect"
	"testing"

	"multirag/internal/utility"
)

func TestTableDispatchDelimitedStructuredOutput(t *testing.T) {
	p, err := NewParserComponent(map[string]any{"spreadsheet": map[string]any{
		"column_mode": "manual", "output_format": "json", "column_roles": map[string]any{"item": "indexing", "item_3": "metadata"},
	}})
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct{ name, hint, body string }{
		{"rows.csv", "spreadsheet", "\nitem,item,item_2\nkeep,secret,001\n"},
		{"rows.tsv", "tsv", "\nitem\titem\titem_2\nkeep\tsecret\t001\n"},
		{"rows.TSV", "", "\nitem\titem\titem_2\nkeep\tsecret\t001\n"},
	} {
		out, err := p.Invoke(context.Background(), nil, map[string]any{"name": tc.name, "file_type": tc.hint, "binary": []byte(tc.body)})
		if err != nil {
			t.Fatal(err)
		}
		want := []map[string]any{{"text": "- item: keep\n- item_2: 001", "doc_type_kwd": "text", "chunk_data": map[string]any{"item_3": "secret", "item_2": "001"}, "__table_row_key__": "0:2"}}
		if out["output_format"] != "json" || !reflect.DeepEqual(out["json"], want) {
			t.Fatalf("%s parser output: %#v", tc.name, out)
		}
	}
}

func TestTableDispatchKeepsUnrelatedModes(t *testing.T) {
	setups := defaultSetups()
	inputs := map[string]any{"name": "rows.tsv"}
	for _, cfg := range []map[string]any{
		{"output_format": "html", "column_mode": "auto"},
		{"output_format": "json"},
		{"output_format": "json", "column_mode": "auto", "parse_method": "TCADP parser"},
	} {
		setups["spreadsheet"] = cfg
		if got := resolveParserFileType(inputs, "rows.tsv", setups); got != fileTypeFromInputs(inputs) {
			t.Fatalf("ordinary TSV changed to %q", got)
		}
	}
	setups["spreadsheet"] = map[string]any{"output_format": "json", "column_mode": "auto"}
	if got := resolveParserFileType(map[string]any{"file_type": "spreadsheet"}, "rows.xls", setups); got != utility.FileTypeXLS {
		t.Fatalf("legacy XLS was reclassified as %q", got)
	}
}
