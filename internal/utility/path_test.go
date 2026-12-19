package utility

import (
	"path/filepath"
	"testing"
)

func TestProjectRootPriority(t *testing.T) {
	for _, key := range []string{"MULTIRAG_CONF_DIR", "RAG_PROJECT_BASE", "RAG_DEPLOY_BASE"} {
		t.Setenv(key, "")
	}
	root, err := filepath.Abs("../..")
	if err != nil || GetProjectRoot() != root {
		t.Fatalf("source root %q, want %q (%v)", GetProjectRoot(), root, err)
	}
	for _, key := range []string{"RAG_DEPLOY_BASE", "RAG_PROJECT_BASE", "MULTIRAG_CONF_DIR"} {
		dir := t.TempDir()
		t.Setenv(key, dir)
		if got := GetProjectRoot(); got != dir {
			t.Fatalf("%s: got %q, want %q", key, got, dir)
		}
	}
}
