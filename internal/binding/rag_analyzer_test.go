package rag_analyzer

import (
	"os"
	"path/filepath"
	"testing"
)

func TestAnalyzerRejectsEmptyPOSTable(t *testing.T) {
	root := t.TempDir()
	dict := filepath.Join(root, "rag")
	if err := os.Mkdir(dict, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dict, "huqie.txt"), []byte("word 10 n\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dict, "pos-id.def"), []byte("\r\n\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	analyzer, err := NewAnalyzer(root)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(analyzer.Close)
	if err := analyzer.Load(); err == nil || err.Error() != "failed to load analyzer, error code: -3" {
		t.Fatalf("expected POS table load failure, got %v", err)
	}
}
