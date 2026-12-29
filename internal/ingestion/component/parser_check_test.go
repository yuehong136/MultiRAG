package component

import (
	"strings"
	"testing"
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
