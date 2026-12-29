package models

import (
	"encoding/json"
	"reflect"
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
