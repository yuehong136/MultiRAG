package service

import (
	"reflect"
	"testing"

	"multirag/internal/entity"
)

func TestParseRelatedQuestions(t *testing.T) {
	for _, test := range []struct {
		input string
		want  []string
	}{
		{"", []string{}}, {"no suggestions", []string{}},
		{"  1. first  \n10. tenth\nnot numbered\n2. ", []string{"first", "tenth"}},
		{"<think>\n1. hidden forever", []string{}},
	} {
		if got := parseRelatedQuestions(ExtractVisibleAnswer(test.input)); !reflect.DeepEqual(got, test.want) {
			t.Errorf("parse %q = %v, want %v", test.input, got, test.want)
		}
	}
}

func TestSearchGenerationPreservesDisabledValues(t *testing.T) {
	for _, param := range searchParameters {
		flag := param.key + "_enabled"
		before := entity.JSONMap{param.key: 0.0, "max_tokens": 256, "parameter": "custom", "custom_enabled": true}
		saved, err := searchSettings(map[string]any{flag: false}, before)
		if err != nil || saved[param.key] != 0.0 || saved[flag] != false || len(before) != 4 {
			t.Fatal(saved, before, err)
		}
		config := entity.JSONMap{"llm_setting": saved}
		related, err := relatedQuestionsConfig(config)
		if err != nil || related[param.key] != param.fallback || related["max_tokens"] != 256 || len(related) != 5 {
			t.Fatal(related, err)
		}
		summary, err := summarySettings(config)
		if err != nil || summary[param.key] != param.fallback || summary["thinking"] != false || len(summary) != 6 {
			t.Fatal(summary, err)
		}
		enabled, err := searchSettings(map[string]any{flag: true}, saved)
		if err != nil || saved[flag] != false || saved[param.key] != 0.0 || len(saved) != 11 {
			t.Fatal(saved, err)
		}
		restored, err := relatedQuestionsConfig(entity.JSONMap{"llm_setting": enabled})
		if err != nil || restored[param.key] != 0.0 {
			t.Fatal(restored, err)
		}
	}
}
