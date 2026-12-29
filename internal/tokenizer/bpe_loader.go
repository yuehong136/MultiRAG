package tokenizer

import (
	"bytes"
	"crypto/sha256"
	"encoding/base64"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"strconv"
	"strings"

	"github.com/pkoukk/tiktoken-go"
)

const (
	cl100kURL  = "https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken"
	cl100kFile = "cl100k_base.tiktoken"
	// The tiktoken cache key identifies the URL. SHA-256 verifies the bytes.
	cl100kCacheName = "9b5ad71b2ce5302211f9c61530b329a4922fc6a4"
	cl100kSHA256    = "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7"
)

func init() {
	// Register before any caller can start tiktoken's network-backed loader.
	tiktoken.SetBpeLoader(localBPELoader{})
}

type localBPELoader struct{}

func (localBPELoader) LoadTiktokenBpe(url string) (map[string]int, error) {
	if url != cl100kURL {
		return nil, errors.New("unsupported offline BPE vocabulary")
	}
	cwd, _ := os.Getwd()
	exe, _ := os.Executable()
	return loadBPE(bpeCandidatePaths(cwd, exe))
}

func bpeCandidatePaths(cwd, exe string) []string {
	var paths []string
	seen := make(map[string]bool)
	add := func(path string) {
		if abs, err := filepath.Abs(path); err == nil {
			path = abs
		}
		if !seen[path] {
			paths = append(paths, path)
			seen[path] = true
		}
	}
	for _, key := range []string{"TIKTOKEN_CACHE_DIR", "DATA_GYM_CACHE_DIR"} {
		if dir := os.Getenv(key); dir != "" {
			add(filepath.Join(dir, cl100kCacheName))
		}
	}
	project := func(dir string) {
		add(filepath.Join(dir, cl100kCacheName))
		add(filepath.Join(dir, cl100kFile))
		add(filepath.Join(dir, "ragflow_deps", cl100kFile))
	}
	for _, key := range []string{"RAG_PROJECT_BASE", "RAG_DEPLOY_BASE"} {
		if dir := os.Getenv(key); dir != "" {
			project(dir)
			break
		}
	}
	ancestors := func(dir string) {
		for dir != "" {
			project(dir)
			parent := filepath.Dir(dir)
			if parent == dir {
				break
			}
			dir = parent
		}
	}
	ancestors(cwd)
	if exe != "" {
		if resolved, err := filepath.EvalSymlinks(exe); err == nil {
			exe = resolved
		}
		ancestors(filepath.Dir(exe))
	}
	return paths
}

func loadBPE(paths []string) (map[string]int, error) {
	for _, path := range paths {
		info, err := os.Lstat(path)
		if errors.Is(err, fs.ErrNotExist) {
			continue
		}
		if err == nil && info.Mode()&os.ModeSymlink != 0 {
			info, err = os.Stat(path)
		}
		if err != nil {
			return nil, fmt.Errorf("inspect cl100k_base vocabulary: %w", err)
		}
		if !info.Mode().IsRegular() || info.Size() > 2<<20 {
			return nil, fmt.Errorf("invalid cl100k_base file at %s", path)
		}
		data, err := os.ReadFile(path)
		if err != nil {
			return nil, fmt.Errorf("read cl100k_base vocabulary: %w", err)
		}
		if fmt.Sprintf("%x", sha256.Sum256(data)) != cl100kSHA256 {
			return nil, fmt.Errorf("cl100k_base SHA-256 mismatch in %s", path)
		}
		ranks, err := parseBPETable(data)
		if err != nil {
			return nil, fmt.Errorf("parse cl100k_base vocabulary %s: %w", path, err)
		}
		return ranks, nil
	}
	return nil, fmt.Errorf("missing cl100k_base: set TIKTOKEN_CACHE_DIR or run scripts/provision_tokenizer.py --download; checked %s", strings.Join(paths, ", "))
}

func parseBPETable(data []byte) (map[string]int, error) {
	ranks := make(map[string]int, 100256)
	for raw := range bytes.Lines(data) {
		key, value, ok := bytes.Cut(bytes.TrimSpace(raw), []byte(" "))
		if !ok || len(key) == 0 {
			return nil, fmt.Errorf("invalid BPE entry at line %d", len(ranks)+1)
		}
		token, err := base64.StdEncoding.Strict().DecodeString(string(key))
		if err != nil {
			return nil, fmt.Errorf("decode BPE token at line %d: %w", len(ranks)+1, err)
		}
		rank, err := strconv.Atoi(string(value))
		if err != nil || rank != len(ranks) {
			return nil, fmt.Errorf("invalid BPE rank at line %d", len(ranks)+1)
		}
		if _, duplicate := ranks[string(token)]; duplicate {
			return nil, fmt.Errorf("duplicate BPE token at line %d", len(ranks)+1)
		}
		ranks[string(token)] = rank
	}
	if len(ranks) == 0 {
		return nil, errors.New("empty BPE table")
	}
	return ranks, nil
}
