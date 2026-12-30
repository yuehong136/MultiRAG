package component

import (
	"strings"
	"testing"

	"multirag/internal/ingestion/component/chunker"
	"multirag/internal/ingestion/component/schema"
)

func TestParserChecksMergedFamilies(t *testing.T) {
	for _, tc := range []struct {
		name   string
		params map[string]any
		want   string
	}{
		{"omitted method uses defaults", nil, ""},
		{"empty method", map[string]any{"pdf": map[string]any{"parse_method": ""}}, "parse method abnormal. does not support empty value"},
		{"whitespace method", map[string]any{"pdf": map[string]any{"parse_method": "   "}}, "parse method abnormal. does not support empty value"},
		{"non-string method", map[string]any{"pdf": map[string]any{"parse_method": 42}}, "parse method abnormal. expected a string"},
		{"pdf language", map[string]any{"pdf": map[string]any{"parse_method": "private-model", "lang": ""}}, "PDF VLM language does not support empty value"},
		{"legacy layout", map[string]any{"setups": map[string]any{"pdf": map[string]any{"layout_recognizer": "private-model", "lang": nil}}}, "PDF VLM language does not support empty value"},
		{"image language", map[string]any{"picture": map[string]any{"parse_method": "private-model", "lang": " "}}, "image VLM language does not support empty value"},
		{"wrong image language type", map[string]any{"image": map[string]any{"parse_method": "private-model", "lang": 123}}, "image VLM language does not support empty value"},
		{"image OCR", map[string]any{"image": map[string]any{"parse_method": "ocr", "lang": ""}}, ""},
		{"legacy MinerU", map[string]any{"pdf": map[string]any{"layout_recognizer": "x@MinerU:remote", "lang": ""}}, ""},
		{"configured vision", map[string]any{"image": map[string]any{"parse_method": "private-model", "lang": "en"}, "pdf": map[string]any{"parse_method": "private-model", "lang": "zh"}}, ""},
		{"direct family replaces saved", map[string]any{"setups": map[string]any{"pdf": map[string]any{"parse_method": ""}}, "pdf": map[string]any{}}, ""},
		{"direct cannot borrow saved method", map[string]any{"setups": map[string]any{"pdf": map[string]any{"parse_method": "docling"}}, "pdf": map[string]any{"parse_method": ""}}, "parse method abnormal. does not support empty value"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			parser, err := NewParserComponent(tc.params)
			if tc.want == "" {
				if err != nil || parser == nil {
					t.Fatalf("parser=%v err=%v", parser, err)
				}
			} else if err == nil || parser != nil || err.Error() != "parser: "+tc.want || strings.Contains(err.Error(), "private-model") {
				t.Fatalf("want exact parser error for %q without model name, got %v", tc.want, err)
			}
		})
	}
}

func TestParserNamedPDFMethodsDoNotRequireVLMLanguage(t *testing.T) {
	for _, method := range []string{"deepdoc", "PLAIN_TEXT", "Plain Text", "MinerU", "docling", "opendataloader", "TCADP Parser", "tcadp", "paddleocr", "somark", "x@PaddleOCR", "x@OpenDataLoader", "x@SoMark", "x@MinerU"} {
		if _, err := NewParserComponent(map[string]any{"pdf": map[string]any{"parse_method": method, "lang": ""}}); err != nil {
			t.Errorf("%s: %v", method, err)
		}
	}
}

func TestParserPreservesDownstreamDelimiters(t *testing.T) {
	for _, format := range []string{"json", "text"} {
		setup := defaultSetups()
		setup["text&code"]["output_format"] = format
		c := &ParserComponent{Param: schema.ParserParam{}.Defaults(), Setups: setup}
		source := "ENDoneENDENDtwo\r\n\r\nENDthreeEND"
		out, err := c.Invoke(t.Context(), nil, map[string]any{"name": "doc.txt", "file_type": "txt", "binary": source})
		if err != nil || out["output_format"] != format {
			t.Fatalf("%s: %v output %v", format, err, out["output_format"])
		}
		split, err := chunker.NewTokenChunker(map[string]any{"delimiter_mode": "delimiter", "delimiters": []string{"`END`"}})
		if err != nil {
			t.Fatal(err)
		}
		result, err := split.Invoke(t.Context(), nil, out)
		rows, ok := result["chunks"].([]map[string]any)
		if err != nil || !ok || len(rows) != 3 {
			t.Fatalf("%s: %v chunks %v", format, err, result)
		}
		for i, want := range []string{"one", "two", "three"} {
			if rows[i]["text"] != want {
				t.Errorf("%s[%d] %v want %q", format, i, rows[i]["text"], want)
			}
		}
	}
}
