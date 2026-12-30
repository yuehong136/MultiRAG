package tokenizer

import (
	"errors"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
)

func TestBPECandidatePaths(t *testing.T) {
	dir := t.TempDir()
	project := filepath.Join(dir, "repo")
	cwd := filepath.Join(project, "nested", "package")
	for name, value := range map[string]string{"TIKTOKEN_CACHE_DIR": filepath.Join(dir, "cache"), "DATA_GYM_CACHE_DIR": filepath.Join(dir, "gym"), "RAG_PROJECT_BASE": project, "RAG_DEPLOY_BASE": filepath.Join(dir, "other")} {
		t.Setenv(name, value)
	}
	bin := filepath.Join(dir, "app", "bin", "worker")
	if err := os.MkdirAll(filepath.Dir(bin), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(bin, []byte("stub"), 0600); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(dir, "link")
	if err := os.Symlink(bin, link); err != nil {
		t.Fatal(err)
	}
	paths := bpeCandidatePaths(cwd, link)
	prefix := []string{
		filepath.Join(dir, "cache", cl100kCacheName),
		filepath.Join(dir, "gym", cl100kCacheName),
		filepath.Join(project, cl100kCacheName),
		filepath.Join(project, cl100kFile),
		filepath.Join(project, "ragflow_deps", cl100kFile),
		filepath.Join(cwd, cl100kCacheName),
	}
	if len(paths) < len(prefix) || !slices.Equal(paths[:len(prefix)], prefix) {
		t.Fatalf("unexpected paths %v", paths)
	}
	realBin, err := filepath.EvalSymlinks(bin)
	if err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{filepath.Join(filepath.Dir(filepath.Dir(realBin)), cl100kFile), filepath.Join(project, "nested", "ragflow_deps", cl100kFile)} {
		if !slices.Contains(paths, path) {
			t.Fatalf("missing candidate %q", path)
		}
	}
	for i, path := range paths {
		if slices.Contains(paths[:i], path) {
			t.Fatalf("duplicate candidate %q", path)
		}
	}
	t.Setenv("RAG_PROJECT_BASE", "")
	if !slices.Contains(bpeCandidatePaths("", ""), filepath.Join(dir, "other", cl100kFile)) {
		t.Fatal("deployment root ignored")
	}
}

func TestOfflineBPERefusesInvalidCandidates(t *testing.T) {
	dir := t.TempDir()
	candidate := filepath.Join(dir, cl100kCacheName)
	backup := filepath.Join(dir, cl100kFile)
	paths := []string{candidate, backup}
	if _, err := loadBPE(paths); err == nil || !strings.Contains(err.Error(), "TIKTOKEN_CACHE_DIR") || !strings.Contains(err.Error(), candidate) || !strings.Contains(err.Error(), backup) {
		t.Fatalf("missing vocabulary diagnosis = %v", err)
	}
	if err := os.Mkdir(candidate, 0700); err != nil {
		t.Fatal(err)
	}
	if _, err := loadBPE(paths); err == nil || !strings.Contains(err.Error(), candidate) || strings.Contains(err.Error(), "missing") {
		t.Fatalf("directory accepted or misreported: %v", err)
	}
	if err := os.Remove(candidate); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(backup, candidate); err != nil {
		t.Fatal(err)
	}
	if _, err := loadBPE(paths); err == nil || !strings.Contains(err.Error(), candidate) || strings.Contains(err.Error(), "missing") {
		t.Fatalf("dangling link hidden: %v", err)
	}
	for _, data := range []string{"", "bad", "! 0", "YQ== abc", "YQ== -1", "YQ== 1", "YQ== 0\nYQ== 1", "YQ== 0\nYg== 0"} {
		if _, err := parseBPETable([]byte(data)); err == nil {
			t.Errorf("accepted malformed table %q", data)
		}
	}
}

type blockedBPETransport struct{ requests atomic.Int32 }

func (b *blockedBPETransport) RoundTrip(*http.Request) (*http.Response, error) {
	b.requests.Add(1)
	return nil, errors.New("unexpected network access")
}

func TestOfflineBPEFirstUse(t *testing.T) {
	const child = "MULTIRAG_TEST_BPE_CHILD"
	mode := os.Getenv(child)
	if mode == "" {
		exe, err := os.Executable()
		if err != nil {
			t.Fatal(err)
		}
		for _, scenario := range []string{"valid", "corrupt"} {
			t.Run(scenario, func(t *testing.T) {
				proc := exec.CommandContext(t.Context(), exe, "-test.run=^TestOfflineBPEFirstUse$", "-test.v")
				proc.Env = append(os.Environ(), child+"="+scenario)
				if out, err := proc.CombinedOutput(); err != nil || !strings.Contains(string(out), "PASS") {
					t.Fatalf("initialization failed: %v\n%s", err, out)
				}
			})
		}
		return
	}
	denied := &blockedBPETransport{}
	http.DefaultTransport = denied
	defer func() {
		if n := denied.requests.Load(); n != 0 {
			t.Fatalf("%d HTTP requests", n)
		}
	}()
	for _, url := range []string{"https://example.invalid/model", cl100kFile, "file:///tmp/table"} {
		if _, err := (localBPELoader{}).LoadTiktokenBpe(url); err == nil {
			t.Fatal("unexpected table URL accepted")
		}
	}
	if mode == "corrupt" {
		cache := t.TempDir()
		path := filepath.Join(cache, cl100kCacheName)
		if err := os.WriteFile(path, []byte("corrupt"), 0600); err != nil {
			t.Fatal(err)
		}
		t.Setenv("TIKTOKEN_CACHE_DIR", cache)
		if err := Init(nil); err == nil || !strings.Contains(err.Error(), path) || !strings.Contains(err.Error(), "SHA-256") {
			t.Fatalf("startup did not reject corrupt cache: %v", err)
		}
		for _, fn := range []func(){
			func() { NumTokensFromString("hello") },
			func() { TrimContentToTokenLimit("hello", 1) },
			func() { SplitByTokenLimit("hello", 1) },
		} {
			func() {
				defer func() {
					if err := recover(); err == nil || !strings.Contains(fmt.Sprint(err), path) {
						t.Fatalf("silent fallback: %v", err)
					}
				}()
				fn()
			}()
		}
		if data, err := os.ReadFile(path); err != nil || string(data) != "corrupt" {
			t.Fatal("runtime rewrote cache", err)
		}
		return
	}
	var workers sync.WaitGroup
	for range 16 {
		workers.Go(func() {
			if got := NumTokensFromString("Hello 世界 🌍"); got != 8 {
				t.Errorf("first use count = %d", got)
			}
		})
	}
	workers.Wait()
}

func TestBPEReadsEachOfflineLayout(t *testing.T) {
	var data []byte
	cwd, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	for _, path := range bpeCandidatePaths(cwd, exe) {
		data, err = os.ReadFile(path)
		if !errors.Is(err, os.ErrNotExist) {
			break
		}
	}
	if err != nil || len(data) == 0 {
		t.Fatalf("cl100k_base is required: %v", err)
	}
	root := t.TempDir()
	t.Setenv("RAG_PROJECT_BASE", root)
	t.Setenv("DATA_GYM_CACHE_DIR", filepath.Join(root, "gym"))
	t.Setenv("TIKTOKEN_CACHE_DIR", filepath.Join(root, "cache"))
	paths := bpeCandidatePaths("", "")
	if len(paths) != 5 {
		t.Fatal(paths)
	}
	for i := len(paths) - 1; i >= 0; i-- {
		path := paths[i]
		if err = os.MkdirAll(filepath.Dir(path), 0700); err != nil {
			t.Fatal(err)
		}
		if err = os.WriteFile(path, data, 0400); err != nil {
			t.Fatal(err)
		}
		// Only this path is valid. Any lower priority file is corrupt.
		if ranks, loadErr := loadBPE(paths); loadErr != nil || len(ranks) != 100256 || ranks["hello"] != 15339 {
			t.Fatalf("loading %s failed: %v", path, loadErr)
		}
		if err = os.Remove(path); err != nil {
			t.Fatal(err)
		}
		if err = os.WriteFile(path, []byte("invalid"), 0600); err != nil {
			t.Fatal(err)
		}
		if _, loadErr := loadBPE(paths); loadErr == nil || !strings.Contains(loadErr.Error(), path) {
			t.Fatalf("expected first error for %s, got %v", path, loadErr)
		}
	}
}
