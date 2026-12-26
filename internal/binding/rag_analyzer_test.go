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

// The POS table is deliberately smaller than the dictionary. Both a freshly
// built trie and a reopened one must keep known tags and accept unknown ones.
func TestAnalyzerUnknownDictionaryTag(t *testing.T) {
	root := t.TempDir()
	for _, dir := range []string{"rag", "wordnet", "opencc"} {
		if err := os.Mkdir(filepath.Join(root, dir), 0o700); err != nil {
			t.Fatal(err)
		}
	}
	for file, data := range map[string]string{
		"rag/huqie.txt":      "hello 10 eng\nworld 20 v\n",
		"rag/pos-id.def":     "n\nv\n",
		"wordnet/index.adj":  "",
		"wordnet/index.adv":  "",
		"wordnet/index.noun": "",
		"wordnet/index.verb": "",
		"opencc/zht2zhs.ini": "title=fixture\ndict0=TEXT test.txt\n",
		"opencc/test.txt":    "傳\t传\n",
	} {
		if err := os.WriteFile(filepath.Join(root, file), []byte(data), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	for _, phase := range []string{"build", "reload"} {
		t.Run(phase, func(t *testing.T) {
			analyzer, err := NewAnalyzer(root)
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(analyzer.Close)
			if err := analyzer.Load(); err != nil {
				t.Fatal(err)
			}
			if got := analyzer.GetTermTag("hello"); got != "n" {
				t.Fatalf("unknown POS fallback = %q", got)
			}
			if got := analyzer.GetTermTag("world"); got != "v" {
				t.Fatalf("known POS changed to %q", got)
			}
			if _, err := os.Stat(filepath.Join(root, "rag", "huqie.trie")); err != nil {
				t.Fatal(err)
			}
		})
	}
}
