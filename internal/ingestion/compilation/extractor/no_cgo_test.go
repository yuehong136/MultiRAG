//go:build !cgo

package extractor

import (
	"errors"
	"testing"
)

func TestUnavailableNativeInference(t *testing.T) {
	_, extract := NewExtractor("en").Extract("John works for Microsoft.", true)
	_, entities := NewExtractor("en").ExtractEntities("John works for Microsoft.")
	_, deps := ParseTokensWithParser("", "", []string{"John"})
	_, parser := RunParser("", "", `["John"]`)
	_, tagger := RunTagger("", "", `["John"]`)
	for name, err := range map[string]error{"extract": extract, "entities": entities, "deps": deps, "parser": parser, "tagger": tagger} {
		if !errors.Is(err, ErrNoCGO) {
			t.Errorf("%s: expected explicit missing CGO error, got %v", name, err)
		}
	}
}
