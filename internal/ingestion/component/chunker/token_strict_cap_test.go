package chunker

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
	"unicode/utf8"

	"multirag/internal/ingestion/component/schema"
)

func TestTokenChunkerHardCap(t *testing.T) {
	for _, sample := range []struct {
		budget int
		text   string
	}{
		{1, "甲🧪x"}, {4, strings.Repeat("甲📚", 40)}, {9, strings.Repeat("ABCDEFGHIJK", 250)},
		{17, strings.Repeat("alpha. beta!中。", 75)}, {31, strings.Repeat("very long ordinary text", 550)},
	} {
		c, err := NewTokenChunker(map[string]any{"delimiter_mode": "token_size", "chunk_token_size": sample.budget})
		if err != nil {
			t.Fatal(err)
		}
		for _, format := range []string{"text", "markdown", "json", "chunks"} {
			var input any = sample.text
			if format == "json" || format == "chunks" {
				input = []map[string]any{{"text": sample.text}}
			}
			out, err := c.Invoke(t.Context(), nil, map[string]any{"name": "source", "output_format": format, format: input})
			if err != nil || out["_ERROR"] != nil {
				t.Fatalf("%s: %v %v", format, err, out["_ERROR"])
			}
			rows := out["chunks"].([]map[string]any)
			var combined strings.Builder
			for _, row := range rows {
				body := row["text"].(string)
				if !utf8.ValidString(body) || body == "" || (tokenizeStr(body) > sample.budget && utf8.RuneCountInString(body) > 1) {
					t.Fatalf("%s budget %d: %q", format, sample.budget, body)
				}
				combined.WriteString(body)
			}
			if len(rows) < 2 || combined.String() != sample.text {
				t.Fatalf("%s %d: got %d rows, %d/%d bytes", format, sample.budget, len(rows), combined.Len(), len(sample.text))
			}
		}
	}
}

func TestTokenOverlapAndChildPositions(t *testing.T) {
	points := json.RawMessage(`[[1,1,1,2,3],[2,1,1,2,3],[3,1,1,2,3],[4,1,1,2,3]]`)
	source := strings.Repeat("one two three four five six seven eight ", 20)
	items := [][]schema.ChunkDoc{{{CKType: "text", Text: source, PDFPositions: points, Positions: points, ImgID: "page"}}}
	rows := mergeByTokenSizeFromJSON(items, 16, 25, nil)[0]
	if len(rows) < 5 || strings.Contains(string(rows[0].PDFPositions), "[4,") || strings.Contains(string(rows[len(rows)-1].PDFPositions), "[1,") {
		t.Fatalf("incorrect page range: %s -> %s", rows[0].PDFPositions, rows[len(rows)-1].PDFPositions)
	}
	for _, row := range rows {
		if intValue(row.TKNums) != tokenizeStr(row.Text) || intValue(row.TKNums) > 16 || len(row.PDFPositions) == 0 || string(row.Positions) != string(row.PDFPositions) || row.ImgID != "page" {
			t.Fatalf("lost coordinates/image or incorrect token count: %#v", row)
		}
	}
	if items[0][0].Text != source || string(items[0][0].PDFPositions) != string(points) {
		t.Fatal("input mutated")
	}
	c, err := NewTokenChunker(map[string]any{"children_delimiters": []string{"`||`"}})
	if err != nil {
		t.Fatal(err)
	}
	out, err := c.Invoke(t.Context(), nil, map[string]any{"name": "source", "output_format": "json", "json": []map[string]any{{"text": "甲甲||乙乙", "_pdf_positions": points}}})
	if err != nil {
		t.Fatal(err)
	}
	children := out["chunks"].([]map[string]any)
	if len(children) != 2 {
		t.Fatal(children)
	}
	for i, want := range []string{"甲甲", "乙乙"} {
		row := children[i]
		size, ok := schema.NumericFromAny(row["tk_nums"])
		if row["text"] != want || row["mom"] != "甲甲||乙乙" || !ok || size != float64(tokenizeStr(want)) {
			t.Errorf("child payload: %v", row)
		}
	}
}

func TestTokenMediaContextFromAdjacentParserRows(t *testing.T) {
	c, err := NewTokenChunker(map[string]any{"chunk_token_size": 5, "image_context_size": 12, "table_context_size": 12})
	if err != nil {
		t.Fatal(err)
	}
	for _, kind := range []string{"image", "table"} {
		items := []map[string]any{{"text": "before"}, {"text": "visible media caption far longer than the cutoff", "doc_type_kwd": kind}, {"text": "after"}}
		result, err := c.Invoke(t.Context(), nil, map[string]any{"name": "fixture", "output_format": "json", "json": items})
		if err != nil {
			t.Fatal(err)
		}
		rows := result["chunks"].([]map[string]any)
		if len(rows) != 3 || rows[1]["context_above"] != "before" || rows[1]["context_below"] != "after" || rows[1]["text"] != items[1]["text"] {
			t.Errorf("%s: lost media context: %v", kind, rows)
		}
	}
}

func TestTokenBudgetPrefersConfiguredBoundaries(t *testing.T) {
	sentences := make([]string, 30)
	for i := range sentences {
		sentences[i] = fmt.Sprintf("Sentence %02d alpha beta gamma delta epsilon zeta eta theta iota kappa%s.", i, strings.Repeat(" detail", i%5))
	}
	for _, tc := range []struct {
		sep    string
		delims []string
		intact bool
	}{
		{"\r\n", nil, true}, {"\n", []string{"\n"}, true}, {"END", []string{"END"}, true}, {"END", []string{"OTHER"}, false}, {"。", []string{}, true}, {"。", nil, false},
	} {
		text := strings.Join(sentences, tc.sep)
		if tokenizeStr(text) <= 128 {
			t.Fatal("test requires a live tokenizer and a multi-chunk input")
		}
		config := map[string]any{"delimiter_mode": "token_size", "chunk_token_size": 128}
		if tc.delims != nil {
			config["delimiters"] = tc.delims
		}
		c, err := NewTokenChunker(config)
		if err != nil {
			t.Fatal(err)
		}
		for _, format := range []string{"text", "markdown", "json", "chunks"} {
			var input any = text
			if format == "json" || format == "chunks" {
				input = []map[string]any{{"text": text}}
			}
			out, err := c.Invoke(t.Context(), nil, map[string]any{"name": "source.txt", "output_format": format, format: input})
			if err != nil || out["_ERROR"] != nil {
				t.Fatalf("%s: %v %v", format, err, out["_ERROR"])
			}
			var combined strings.Builder
			counts := make([]int, len(sentences))
			rows := out["chunks"].([]map[string]any)
			for _, row := range rows {
				body := row["text"].(string)
				if n := tokenizeStr(body); n <= 0 || n > 128 {
					t.Fatalf("invalid token count %d", n)
				}
				combined.WriteString(body)
				for i, sentence := range sentences {
					counts[i] += strings.Count(body, sentence)
				}
			}
			if len(rows) <= 1 || len(rows) >= len(sentences) || combined.String() != strings.ReplaceAll(text, "\r\n", "\n") {
				t.Fatalf("%s %q: lost text or wrong chunk count %d", format, tc.sep, len(rows))
			}
			intact := true
			for _, n := range counts {
				if n != 1 {
					intact = false
				}
			}
			if intact != tc.intact {
				t.Fatalf("%s delimiter %#v split full sentences unexpectedly: %v", format, tc.delims, counts)
			}
		}
	}
}
