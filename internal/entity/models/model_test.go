package models

import (
	"encoding/json"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func TestSupportedSiliconFlowExactIDMetadata(t *testing.T) {
	var raw, providerOnly, exact, versioned Model
	for target, text := range map[*Model]string{
		&raw:          `{"name":"org/raw","max_tokens":0,"max_dimension":0,"model_types":[],"thinking":{"default_value":false,"clear_thinking":false}}`,
		&providerOnly: `{"name":"provider-only","max_tokens":32,"model_types":["chat"]}`,
		&exact:        `{"name":"org/raw@literal","max_tokens":7}`,
		&versioned:    `{"name":"org/raw@revision","max_tokens":16}`,
	} {
		if err := json.Unmarshal([]byte(text), target); err != nil {
			t.Fatal(err)
		}
	}
	pm := &ProviderManager{
		Providers: []Provider{{Name: "SiliconFlow", Models: []*Model{&providerOnly}}, {Name: "other", Models: []*Model{&raw}}},
		modelIndex: map[string]*Model{
			"org/raw": &raw, "org/raw@literal": &exact, "org/raw@revision": &versioned,
		},
	}
	names := []string{"org/raw", "provider-only", "org/raw@literal", "org/raw@revision", "org/raw@owner", "provider-only@owner", "org/raw@revision@owner", "unknown@owner", "org/raw@", "@owner"}
	before := append([]string{}, names...)
	rows := pm.DescribeSupportedModels("sILICONfLOW", names)
	encoded, err := json.Marshal(rows)
	want := `[{"name":"org/raw","max_tokens":0,"max_dimension":0,"model_types":[],"thinking":{"default_value":false,"clear_thinking":false}},{"name":"provider-only","max_tokens":32,"model_types":["chat"]},{"name":"org/raw@literal","max_tokens":7},{"name":"org/raw@revision","max_tokens":16},{"name":"org/raw@owner"},{"name":"provider-only@owner"},{"name":"org/raw@revision@owner"},{"name":"unknown@owner"},{"name":"org/raw@"},{"name":"@owner"}]`
	if err != nil || string(encoded) != want || !reflect.DeepEqual(names, before) {
		t.Fatalf("metadata/identity/order = %s, %v; want %s", encoded, err, want)
	}
	*rows[0].MaxTokens, *rows[0].MaxDimension = 99, 99
	rows[0].Thinking.DefaultValue = true
	*rows[1].ModelTypes = append(*rows[1].ModelTypes, "changed")
	again, _ := json.Marshal(pm.DescribeSupportedModels("SiliconFlow", names))
	if string(again) != want {
		t.Fatal("exact ID lookup changed catalog metadata", string(again))
	}
	other := pm.DescribeSupportedModels("other", []string{"org/raw@owner", "provider-only@owner"})
	if other[0].MaxTokens != nil || other[1].MaxTokens != nil {
		t.Fatal("metadata leaked across providers")
	}
}

func TestSiliconFlowProviderConfigLoadsLatestProModels(t *testing.T) {
	pm, err := NewProviderManager("../../../configs/models")
	if err != nil {
		t.Fatal(err)
	}
	provider := pm.FindProvider("SiliconFlow")
	if provider == nil || len(provider.Models) != 13 {
		t.Fatal("expected the 13 SiliconFlow catalog entries")
	}
	model, err := pm.GetModelByName("SILICONFLOW", "BAAI/bge-m3")
	if err != nil {
		t.Fatal(err)
	}
	if model.Name != "BAAI/bge-m3" || model.MaxTokens != 8192 || !model.ModelTypeMap["embedding"] ||
		model.MaxDimension == nil || *model.MaxDimension != 1024 || !reflect.DeepEqual(model.Dimensions, []int{}) {
		t.Fatalf("unexpected bge-m3 definition: %+v", model)
	}
	const qwen = "Qwen/Qwen3.5-4B"
	var ids []string
	for _, entry := range provider.Models {
		if strings.EqualFold(entry.Name, qwen) {
			ids = append(ids, entry.Name)
		}
	}
	if len(ids) != 1 || ids[0] != qwen {
		t.Fatalf("expected one callable %s ID, got %v", qwen, ids)
	}
	model, err = pm.GetModelByName("SILICONFLOW", qwen)
	if err != nil || !reflect.DeepEqual(model.ModelTypes, []string{"chat", "vision"}) || model.Tools == nil || !model.Tools.Support {
		t.Fatalf("unexpected Qwen capabilities: %+v, %v", model, err)
	}
}

func TestProviderRankSortIsStableAndDoesNotReorderRegistry(t *testing.T) {
	pm, err := NewProviderManager("../../../configs/models")
	if err != nil {
		t.Fatal(err)
	}
	original := pm.Providers[0].Name
	listed, err := pm.ListProviders()
	if err != nil || len(listed) < 17 || listed[0]["name"] != "OpenAI" || listed[0]["rank"] != 999 || listed[1]["rank"] != 998 {
		t.Fatal("unexpected ranked catalog", err)
	}
	if original != pm.Providers[0].Name {
		t.Fatal("catalog was mutated")
	}
	for i, item := range listed[1:] {
		prev := listed[i]
		if prev["rank"].(int) < item["rank"].(int) || prev["rank"] == item["rank"] && prev["name"].(string) > item["name"].(string) {
			t.Fatalf("incorrect order at %d", i)
		}
	}
}

func TestCatalogLimitsDoNotLeakAcrossProvidersOrRequests(t *testing.T) {
	pm, err := NewProviderManager(filepath.Join("..", "..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	if err := pm.LoadAllModels(filepath.Join("..", "..", "..", "configs", "all_models.json")); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		provider, name string
		window, output int
	}{
		{"Anthropic", "claude-sonnet-4-5-20250929", 200000, 64000},
		{"GiteeAI", "qwen3-8b", 131072, 32768},
		{"Moonshot", "kimi-k3", 1000000, 131072},
		{"ZHIPU-AI", "glm-5.2", 1000000, 128000},
		{"PPIO", "deepseek/deepseek-v4-pro", 1048576, 393216},
		{"SiliconFlow", "Pro/deepseek-ai/DeepSeek-V4-Pro", 1048576, 393216},
		{"SiliconFlow", "Pro/zai-org/GLM-5.1", 200000, 128000},
		{"SiliconFlow", "Qwen/Qwen3.5-4B", 262144, 32768},
	} {
		metadata, err := pm.GetModelByName(tc.provider, tc.name)
		if err != nil {
			t.Fatal(err)
		}
		for _, row := range []map[string]any{metadata.CatalogSummary(), metadata.CatalogDetail()} {
			if row["context_length"] != tc.window || row["max_output"] != tc.output {
				t.Fatalf("%s %#v", tc.provider, row)
			}
			for _, old := range []string{"max_tokens", "max_completion_tokens", "content_length"} {
				if _, found := row[old]; found {
					t.Fatal("retired catalog key", old)
				}
			}
		}
		snapshot := pm.DescribeSupportedModels(tc.provider, []string{tc.name})[0]
		if snapshot.MaxTokens == nil || *snapshot.MaxTokens != tc.window || snapshot.MaxOutput == nil || *snapshot.MaxOutput != tc.output {
			t.Fatalf("%s %#v", tc.provider, snapshot)
		}
		*snapshot.MaxOutput = 1
		if *metadata.MaxOutput != tc.output {
			t.Fatal("shared catalog mutated")
		}
	}
	var withZero, missing Model
	if err := json.Unmarshal([]byte(`{"name":"zero","max_tokens":0,"max_completion_tokens":0}`), &withZero); err != nil {
		t.Fatal(err)
	}
	if withZero.CatalogDetail()["max_output"] != 0 || withZero.CatalogDetail()["context_length"] != 0 || missing.CatalogDetail()["context_length"] != nil || missing.CatalogDetail()["max_output"] != nil {
		t.Fatal("unknown and zero limits conflated")
	}
}

func TestCompatibleIndependentContextAndOutput(t *testing.T) {
	rows, err := readCompatibleRows(t.Context(), strings.NewReader(`{"data":[{"id":"chat-a","max_tokens":300,"max_model_len":8000,"context_length":4096,"max_completion_tokens":128},{"id":"chat-b","max_completion_tokens":64},{"id":"chat-c","max_completion_tokens":0,"context_length":0},{"id":"embed-d","max_completion_tokens":512}]}`), false)
	if err != nil || len(rows) != 4 {
		t.Fatal(err)
	}
	for i, expected := range []struct{ window, output int }{{4096, 128}, {8192, 64}, {0, 0}, {8192, -1}} {
		row := rows[i]
		if row.MaxTokens == nil || *row.MaxTokens != expected.window || expected.output < 0 && row.MaxOutput != nil || expected.output >= 0 && (row.MaxOutput == nil || *row.MaxOutput != expected.output) {
			t.Fatalf("row %d %#v", i, row)
		}
	}
	for _, bad := range []string{`-1`, `2147483648`, `true`, `"1024"`} {
		rows, err = readCompatibleRows(t.Context(), strings.NewReader(`{"data":[{"id":"chat","context_length":4096,"max_completion_tokens":`+bad+`}]}`), false)
		if err == nil || rows != nil {
			t.Fatal("accepted invalid output", bad)
		}
	}
}
