package service

import (
	"reflect"
	"testing"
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
