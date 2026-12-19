//go:build cgo

package extractor

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestNativeTokenizerEscapesAndRejectsNUL(t *testing.T) {
	text := "John said \"hello\". C:\\tmp"
	raw := tokenizeText(text, "en")
	var tokens []string
	if err := json.Unmarshal([]byte(raw), &tokens); err != nil || strings.Join(tokens, "") != strings.ReplaceAll(text, " ", "") {
		t.Fatalf("escaped tokens %q: %v", raw, err)
	}
	if _, err := NewExtractor("en").Extract("John\x00works", false); err == nil {
		t.Fatal("truncated input accepted")
	}
}

func TestMissingAndTruncatedModelFail(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("SPACY_MODEL_DIR", dir)
	e := NewExtractor("en")
	if _, err := e.Extract("John works for Microsoft.", true); err == nil {
		t.Fatal("missing model accepted")
	}
	if err := os.Mkdir(filepath.Join(dir, "ner"), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "ner/model.ckpt"), []byte("{}"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "ner/model.bin"), []byte{1, 2, 3}, 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := e.Extract("John works for Microsoft.", true); err == nil {
		t.Fatal("truncated binary accepted")
	}
	if _, err := RunParser(dir, dir, "["); err == nil {
		t.Fatal("invalid tokens accepted")
	}
}
