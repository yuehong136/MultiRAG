package pipeline

import (
	"reflect"
	"testing"
)

func TestNormalizeParserConfigPages(t *testing.T) {
	legacy := map[string]any{"pages": []any{[]any{2, 2}, []any{1, 1}}}
	pdf := map[string]any{"parse_method": "plain_text", "pages": []any{[]any{4.0, 4.0}, []any{1, 2}, []any{2, 2}}}
	old := map[string]any{"pages": "overridden"}
	untouched := map[string]any{"pages": "unrelated"}
	empty := map[string]any{"pages": []any{}}
	selected := map[string]any{"pdf": pdf, "doc": empty, "setups": map[string]any{"pdf": old, "slides": legacy}}
	config := map[string]any{"renamed": selected, "metadata": map[string]any{"field": untouched}, "pages": []any{1, 2}}
	parsers := map[string]bool{"renamed": true, "metadata": false}
	if err := NormalizeParserConfigPages(config, parsers); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(pdf["pages"], [][]int{{1, 2}, {4, 4}}) || !reflect.DeepEqual(legacy["pages"], [][]int{{1, 2}}) || old["pages"] != "overridden" || untouched["pages"] != "unrelated" || !reflect.DeepEqual(empty["pages"], []any{}) || !reflect.DeepEqual(config["pages"], []any{1, 2}) {
		t.Fatal(config)
	}
	pdf["parse_method"] = "Docling"
	if err := NormalizeParserConfigPages(config, parsers); err == nil {
		t.Fatal("would upload a complete file for a subset")
	}
	pdf["pages"] = [][]int{{1, 100000}}
	if err := NormalizeParserConfigPages(config, parsers); err != nil {
		t.Fatal(err)
	}
	legacy["pages"] = [][]int{{1, 3}, {4, 1}}
	if err := NormalizeParserConfigPages(config, parsers); err == nil {
		t.Fatal("dropped malformed second range")
	}
}

func TestNamedWholeFileMethodsRejectCustomPages(t *testing.T) {
	for _, setup := range []map[string]any{
		{"parse_method": "docs@MinerU"},
		{"parse_method": "OCR@PaddleOCR"},
		{"parse_method": "alias@SoMark"},
		{"parse_method": "test@rev@OpenDataLoader"},
		{"layout_recognizer": "docs@MinerU", "parse_method": "DeepDOC"},
		{"layout_recognizer": "MinerU-v2"},
	} {
		cfg := map[string]any{"read": map[string]any{"pdf": setup}}
		parsers := map[string]bool{"read": true}
		setup["pages"] = [][]int{{1, 2}, {4, 4}}
		if err := NormalizeParserConfigPages(cfg, parsers); err == nil {
			t.Errorf("accepted subset for whole-file parser %v", setup)
		}
		setup["pages"] = [][]int{{1, 100000}}
		if err := NormalizeParserConfigPages(cfg, parsers); err != nil {
			t.Error(err)
		}
	}
	if err := normalizeSetupPages("pdf", map[string]any{"pages": [][]int{{1, 2}}, "parse_method": "vision@rev@openai"}); err != nil {
		t.Error(err)
	}
}
