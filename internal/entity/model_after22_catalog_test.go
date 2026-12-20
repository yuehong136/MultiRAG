package entity

import (
	modelModule "multirag/internal/entity/models"
	"multirag/internal/testsupport"

	"path/filepath"
	"reflect"
	"slices"
	"testing"
)

func TestAfter22CatalogCanonicalAndCapabilities(t *testing.T) {
	manager, err := modelModule.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	if err := manager.LoadAllModels(filepath.Join("..", "..", "configs", "all_models.json")); err != nil {
		t.Fatal(err)
	}
	if got := len(manager.ListAllModels()); got != testsupport.ShippedModelCount {
		t.Fatalf("shipped model count = %d, want %d", got, testsupport.ShippedModelCount)
	}
	for _, name := range []string{"gemini-2.5-pro", "meta-llama/llama-2-7b", "amazon.titan-embed-text-v1", "azure/gpt-4o", "models/gemini-3.5-flash", "BAAI-Bge-Base-1.5"} {
		row, err := manager.GetModelByNameOrAlias(name)
		if err != nil || row == nil {
			t.Fatal(name, err)
		}
	}
	for _, tc := range []struct {
		lookup, canonical string
		limit, dimension  int
		choices           []int
	}{
		{"ai21/jamba-large-1.7", "ai21/jamba-large-1.7", 256000, 0, nil},
		{"trinity-mini", "arcee-ai/trinity-mini", 131072, 0, nil},
		{"bge-m3", "BAAI/bge-m3", 8192, 1024, []int{}},
		{"llama-nemotron-embed-1b-v2", "nvidia/llama-nemotron-embed-1b-v2", 0, 2048, []int{384, 512, 768, 1024, 2048}},
	} {
		row, err := manager.GetModelByNameOrAlias(tc.lookup)
		if err != nil || row.Name != tc.canonical || row.MaxTokens != tc.limit || !reflect.DeepEqual(row.Dimensions, tc.choices) {
			t.Fatalf("catalog metadata for %q: %#v, %v", tc.lookup, row, err)
		}
		if tc.dimension == 0 && row.MaxDimension != nil || tc.dimension != 0 && (row.MaxDimension == nil || *row.MaxDimension != tc.dimension) {
			t.Fatalf("catalog dimension for %q: %v", tc.lookup, row.MaxDimension)
		}
	}
	for _, name := range []string{"PaddleOCR-VL-1.6", "PP-OCRv6"} {
		global, err := manager.GetModelByNameOrAlias(name)
		if err != nil || !slices.Contains(global.ModelTypes, "ocr") || global.MaxTokens != 16384 {
			t.Fatalf("PaddleOCR catalog metadata for %q: %#v, %v", name, global, err)
		}
		cloud, err := manager.GetModelByName("PaddleOCR", name)
		if err != nil || !slices.Contains(cloud.ModelTypes, "ocr") || cloud.MaxTokens != 16384 {
			t.Fatalf("PaddleOCR provider metadata for %q: %#v, %v", name, cloud, err)
		}
	}
	row, err := manager.GetModelByName("GiteeAI", "jina-clip-v2")
	if err != nil || !row.ModelTypeMap["embedding"] {
		t.Fatal("Gitee clip metadata absent", row, err)
	}
}
