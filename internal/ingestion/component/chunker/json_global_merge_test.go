package chunker

import (
	"encoding/json"
	"slices"
	"testing"

	"multirag/internal/ingestion/component/schema"
	"multirag/internal/parser/chunk"
)

func TestStructuredMergeRespectsChaptersAndMedia(t *testing.T) {
	for _, tc := range []struct {
		format, mode string
		want         []string
	}{
		{"json", "delimiter", []string{"one", "two\nthree", "aENDb", "tailE", "NDpic", "fin"}},
		{"chunks", "delimiter", []string{"oneE", "N", "Dtwo", "three", "aENDb", "tailE", "NDpic", "fin"}},
		{"json", "token_size", []string{"oneE\nN\nDtwo\nthree", "aENDb", "tailE", "NDpic", "fin"}},
		{"chunks", "token_size", []string{"oneE", "N", "Dtwo", "three", "aENDb", "tailE", "NDpic", "fin"}},
	} {
		t.Run(tc.format+" "+tc.mode, func(t *testing.T) {
			rows := []map[string]any{
				{"text": "oneE"}, {"text": "N"}, {"text": "Dtwo"}, {"text": "three"},
				{"text": "aENDb", "doc_type_kwd": "table"},
				{"text": "tailE"}, {"text": "NDpic", "img_id": "img"}, {"text": "fin"},
			}
			delimiters := []string{"."}
			if tc.mode == "delimiter" {
				delimiters = []string{"`END`"}
			}
			c, err := NewTokenChunker(map[string]any{"delimiter_mode": tc.mode, "delimiters": delimiters, "chunk_token_size": 100})
			if err != nil {
				t.Fatal(err)
			}
			out, err := c.Invoke(t.Context(), nil, map[string]any{"name": "doc.txt", "output_format": tc.format, tc.format: rows})
			docs, ok := out["chunks"].([]map[string]any)
			if err != nil || !ok || out["_ERROR"] != nil {
				t.Fatalf("invoke: %v, out %v", err, out)
			}
			var got []string
			for _, doc := range docs {
				got = append(got, doc["text"].(string))
				if doc["text"] == "NDpic" && doc["img_id"] != "img" {
					t.Fatal("image id lost")
				}
			}
			if !slices.Equal(got, tc.want) {
				t.Fatalf("got %q, want %q", got, tc.want)
			}
		})
	}
}

func TestRecordPositionsAcrossFragments(t *testing.T) {
	rows := []schema.ChunkDoc{
		{Text: "head", CKType: "text", PDFPositions: json.RawMessage(`[[1]]`)},
		{Text: "左#", CKType: "text", PDFPositions: json.RawMessage(`[[2],[3]]`)},
		{Text: "#右##尾", CKType: "text", PDFPositions: json.RawMessage(`[[4],[5],[6],[7],[8]]`)},
	}
	for i := range rows {
		rows[i].Positions = rows[i].PDFPositions
	}
	got := splitRecords(rows, chunk.CompileDelimiterPatternList([]string{"`##`"}))
	if len(got) != 3 {
		t.Fatalf("got %v", got)
	}
	for i, want := range []string{"[[1],[2]]", "[[5]]", "[[8]]"} {
		if string(got[i].Positions) != want || string(got[i].PDFPositions) != want {
			t.Fatalf("record %d positions %s, %s", i, got[i].Positions, got[i].PDFPositions)
		}
	}
	if got[0].Text != "head\n左" || got[1].Text != "右" || got[2].Text != "尾" || rows[1].Text != "左#" {
		t.Fatalf("bad texts %v", got)
	}
}
