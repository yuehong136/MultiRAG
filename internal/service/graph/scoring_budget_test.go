package graph

import (
	"testing"
	"unicode/utf8"
)

func TestTrimContentToTokenLimit(t *testing.T) {
	got := TrimContentToTokenLimit("abc中文😀", 2)
	if !utf8.ValidString(got) || NumTokensFromString(got) > 2 || got == "" {
		t.Fatal(got)
	}
}
