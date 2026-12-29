package chunker

import (
	"testing"
)

func TestTokenDelimiterWire(t *testing.T) {
	for _, tc := range []struct {
		name                 string
		delimiters, children []string
		want                 []string
		parent               string
	}{
		{"ordinary punctuation", []string{"|"}, nil, []string{"a|", "b||", "c"}, ""},
		{"longest literal", []string{"`|``||`", "."}, nil, []string{"a", "b", "c"}, ""},
		{"children", []string{"."}, []string{"|", "||"}, []string{"a|", "b||", "c"}, "a|b||c"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			c, err := NewTokenChunker(map[string]any{"delimiter_mode": "delimiter", "delimiters": tc.delimiters, "children_delimiters": tc.children})
			if err != nil {
				t.Fatal(err)
			}
			out, err := c.Invoke(t.Context(), nil, map[string]any{"name": "note.md", "output_format": "markdown", "markdown": "a|b||c"})
			chunks, ok := out["chunks"].([]map[string]any)
			if err != nil || !ok || len(chunks) != len(tc.want) || out["_ERROR"] != nil {
				t.Fatalf("chunks: %v, %v", out, err)
			}
			for i, row := range chunks {
				if row["text"] != tc.want[i] {
					t.Errorf("segment %d: %v", i, row)
				}
				if tc.parent != "" {
					if row["mom"] != tc.parent {
						t.Errorf("missing parent: %v", row)
					}
				} else if row["doc_type_kwd"] != "text" || row["ck_type"] != "text" {
					t.Errorf("untyped segment: %v", row)
				}
			}
		})
	}
}

func TestCustomDelimiterPreservesTable(t *testing.T) {
	c, err := NewTokenChunker(map[string]any{"delimiters": []string{"`|`"}})
	if err != nil {
		t.Fatal(err)
	}
	out, err := c.Invoke(t.Context(), nil, map[string]any{"name": "doc", "output_format": "json", "json": []map[string]any{
		{"text": "|||"}, {"text": "a|b"}, {"text": "<td>a|b</td>", "doc_type_kwd": "table"},
	}})
	chunks, ok := out["chunks"].([]map[string]any)
	if err != nil || !ok || len(chunks) != 3 || chunks[0]["text"] != "a" || chunks[1]["text"] != "b" || chunks[2]["text"] != "<td>a|b</td>" || chunks[2]["doc_type_kwd"] != "table" {
		t.Fatalf("chunks: %v, %v", out, err)
	}
}

func TestWrappedDelimiterRemovesBoundary(t *testing.T) {
	c, err := NewTokenChunker(map[string]any{"delimiter_mode": "delimiter", "delimiters": []string{"`666`"}})
	if err != nil {
		t.Fatal(err)
	}
	for text, want := range map[string][]string{
		"alpha section\n666\nbeta section": {"alpha section", "beta section"},
		"666甲666666乙666":                   {"甲", "乙"},
		"unchanged":                        {"unchanged"},
	} {
		out, err := c.Invoke(t.Context(), nil, map[string]any{"name": "doc.txt", "output_format": "text", "text": text})
		chunks, ok := out["chunks"].([]map[string]any)
		if err != nil || !ok || len(chunks) != len(want) || out["_ERROR"] != nil {
			t.Fatalf("chunks: %v, %v", out, err)
		}
		for i, row := range chunks {
			if row["text"] != want[i] {
				t.Errorf("%q[%d] = %q, want %q", text, i, row["text"], want[i])
			}
		}
	}
}
