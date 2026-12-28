package common

import (
	"reflect"
	"testing"
)

func TestExtractPipelineDefaults(t *testing.T) {
	node := func(name string, params any) any {
		return map[string]any{"obj": map[string]any{"component_name": name, "params": params}}
	}
	family := map[string]any{"output_format": "chunks", "separators": []any{",", ";"}, "remove_toc": true}
	graph := map[string]any{"components": map[string]any{
		"File":        node("File", map[string]any{"path": "not a default"}),
		"Parser:1":    node("Parser", map[string]any{"pdf": family, "outputs": map[string]any{"content": 1}}),
		"Extractor:1": node("Extractor", map[string]any{"llm_id": "template"}),
		"EXTRACTOR_2": node("Extractor", map[string]any{}),
		"bad":         node("Other", "not an object"), "untyped": nil,
	}}
	for _, dsl := range []map[string]any{graph, {"dsl": graph}} {
		defaults := ExtractPipelineDefaults(dsl)
		if len(defaults) != 3 || defaults["File"] != nil || defaults["Parser:1"].(map[string]any)["outputs"] != nil {
			t.Fatal(defaults)
		}
		patch := map[string]any{"Parser:1": map[string]any{"pdf": map[string]any{"remove_toc": false}}, "unrelated": map[string]any{"n": 0}}
		cfg := DeepMergeMaps(defaults, patch)
		if !InjectExtractorLLMID(cfg, "tenant") || cfg["Extractor:1"].(map[string]any)["llm_id"] != "template" || cfg["EXTRACTOR_2"].(map[string]any)["llm_id"] != "tenant" || len(cfg["unrelated"].(map[string]any)) != 1 {
			t.Fatal(cfg)
		}
		pdf := cfg["Parser:1"].(map[string]any)["pdf"].(map[string]any)
		if pdf["remove_toc"] != false || pdf["output_format"] != "chunks" {
			t.Fatal(pdf)
		}
		pdf["separators"].([]any)[0] = "!"
		cfg["unrelated"].(map[string]any)["n"] = 12
		if !reflect.DeepEqual(ExtractPipelineDefaults(graph), defaults) || family["separators"].([]any)[0] != "," || patch["unrelated"].(map[string]any)["n"] != 0 {
			t.Fatal("aliasing", defaults, graph, patch)
		}
	}
	if ExtractPipelineDefaults(nil) != nil || ExtractPipelineDefaults(map[string]any{"components": map[string]any{"File": node("File", map[string]any{})}}) != nil || InjectExtractorLLMID(nil, "missing") || InjectExtractorLLMID(ExtractPipelineDefaults(graph), "") {
		t.Fatal("unexpected defaults")
	}
}

func TestDatasetGraphSettingsAreOptIn(t *testing.T) {
	for _, method := range []string{"naive", "general", "qa", "manual", "book", "paper", "laws", "presentation"} {
		defaults := GetParserConfig(method, nil)
		if defaults["raptor"] != nil || defaults["graphrag"] != nil || defaults["table_context_size"] != 0 {
			t.Fatal(method, defaults)
		}
		override := map[string]any{"raptor": map[string]any{"use_raptor": true}, "chunk_token_num": 81}
		cfg := GetParserConfig(method, override)
		if !reflect.DeepEqual(cfg["raptor"], override["raptor"]) || cfg["chunk_token_num"] != 81 {
			t.Fatal(method, cfg)
		}
	}
}

func TestExtractPipelineDefaultsLegacyFamilies(t *testing.T) {
	params := map[string]any{"setups": map[string]any{"pdf": map[string]any{"old": 1}, "doc": map[string]any{"delimiters": []any{"a", "b"}}}, "pdf": map[string]any{"new": true}}
	dsl := map[string]any{"components": map[string]any{"Parser:1": map[string]any{"obj": map[string]any{"component_name": "Parser", "params": params}}}}
	cfg := ExtractPipelineDefaults(dsl)["Parser:1"].(map[string]any)
	if cfg["setups"] != nil || cfg["doc"] == nil || !reflect.DeepEqual(cfg["pdf"], params["pdf"]) || params["setups"] == nil {
		t.Fatal(cfg, params)
	}
}

func TestMergePipelineParameters(t *testing.T) {
	node := func(pdf any) map[string]any { return map[string]any{"pdf": pdf} }
	setups := func(pdf any) map[string]any { return map[string]any{"setups": node(pdf)} }
	pdf := map[string]any{"parse_method": "plain_text", "output_format": "text", "remove_toc": false}
	defaults := map[string]any{
		"parse": map[string]any{"pdf": pdf, "doc": map[string]any{"other": true}},
		"other": node(pdf),
	}
	parsers := map[string]bool{"parse": true}
	change := map[string]any{"remove_toc": true}
	full := node(map[string]any{"parse_method": "plain_text", "output_format": "text", "remove_toc": true})
	partial := map[string]any{"output_format": "json"}
	merged := node(map[string]any{"output_format": "json", "remove_toc": true})
	for _, tc := range []struct {
		name              string
		saved, edit, want map[string]any
	}{
		{"missing", nil, node(change), full},
		{"partial", node(partial), node(change), merged},
		{"empty", node(map[string]any{}), node(change), node(change)},
		{"false", node(false), node(change), node(change)},
		{"old families", setups(partial), node(change), merged},
		{"incoming families", node(partial), setups(change), merged},
		{"direct saved wins", DeepMergeMaps(setups(pdf), node(partial)), node(change), merged},
		{"direct patch wins", nil, DeepMergeMaps(setups(partial), node(change)), full},
	} {
		t.Run(tc.name, func(t *testing.T) {
			saved := map[string]any{"other": setups(partial)}
			if tc.saved != nil {
				saved["parse"] = tc.saved
			}
			patch := map[string]any{"parse": tc.edit}
			before := deepCopyMap(map[string]any{"saved": saved, "patch": patch, "defaults": defaults})
			got := MergePipelineParameters(saved, patch, defaults, parsers)
			if !reflect.DeepEqual(got, map[string]any{"other": setups(partial), "parse": tc.want}) {
				t.Fatalf("merged = %#v, want parse %#v", got, tc.want)
			}
			got["parse"].(map[string]any)["pdf"].(map[string]any)["changed"] = true
			if !reflect.DeepEqual(before, map[string]any{"saved": saved, "patch": patch, "defaults": defaults}) {
				t.Fatal("mutated saved settings, request or shared defaults")
			}
		})
	}
}

func TestInjectExtractorLLMIDFillsOnlyEmptyNodes(t *testing.T) {
	for _, selected := range []string{"aabbccddaabbccddaabbccddaabbccdd", "model@provider", "model@revision@instance@provider", "foreign-explicit"} {
		explicit := map[string]any{"llm_id": selected}
		empty := map[string]any{"llm_id": " "}
		other := map[string]any{}
		cfg := map[string]any{"Extractor:one": explicit, "EXTRACTOR_2": empty, "Parser:three": other}
		if !InjectExtractorLLMID(cfg, "tenant") || explicit["llm_id"] != selected || empty["llm_id"] != "tenant" || len(other) != 0 || InjectExtractorLLMID(cfg, "next") {
			t.Fatal(cfg)
		}
	}
}

func TestInjectExtractorEnableMetadata_Disabled(t *testing.T) {
	pc := map[string]interface{}{
		"Extractor:A": map[string]interface{}{},
	}
	if InjectExtractorEnableMetadata(pc) {
		t.Fatal("expected no update when enable_metadata is off")
	}
	if _, ok := pc["Extractor:A"].(map[string]interface{})["enable_metadata"]; ok {
		t.Fatal("enable_metadata should not be set")
	}
}

func TestInjectExtractorEnableMetadata_InjectsAndMerges(t *testing.T) {
	pc := map[string]interface{}{
		"enable_metadata": true,
		"metadata": []interface{}{
			map[string]interface{}{"key": "author", "type": "string", "description": "doc author", "enum": []interface{}{"Alice", "Bob"}},
		},
		"built_in_metadata": []interface{}{
			map[string]interface{}{"key": "year", "type": "number"},
		},
		"Extractor:A": map[string]interface{}{},
		"Parser:X":    map[string]interface{}{},
	}
	if !InjectExtractorEnableMetadata(pc) {
		t.Fatal("expected update")
	}
	ext := pc["Extractor:A"].(map[string]interface{})
	if got, _ := ext["enable_metadata"].(int); got != 1 {
		t.Fatalf("expected enable_metadata=1, got %v", ext["enable_metadata"])
	}
	fields, ok := ext["metadata"].([]any)
	if !ok || len(fields) != 2 {
		t.Fatalf("expected 2 merged metadata, got %#v", ext["metadata"])
	}
	if _, ok := pc["Parser:X"].(map[string]interface{})["enable_metadata"]; ok {
		t.Fatal("Parser node must not be touched")
	}
}

func TestInjectExtractorEnableMetadata_RespectsExplicitEnabled(t *testing.T) {
	// A node the user already turned ON keeps its own config (no clobber).
	pc := map[string]interface{}{
		"enable_metadata": true,
		"metadata":        []interface{}{map[string]interface{}{"key": "author"}},
		"Extractor:A":     map[string]interface{}{"enable_metadata": 1},
	}
	if InjectExtractorEnableMetadata(pc) {
		t.Fatal("expected no update when user explicitly enabled enable_metadata")
	}
}

func TestInjectExtractorEnableMetadata_OverridesDefaultZero(t *testing.T) {
	// Shipped DSLs default enable_metadata to 0; the dataset flag must still
	// turn them on (otherwise auto-metadata could never activate).
	pc := map[string]interface{}{
		"enable_metadata": true,
		"metadata":        []interface{}{map[string]interface{}{"key": "author"}},
		"Extractor:A":     map[string]interface{}{"enable_metadata": 0},
	}
	if !InjectExtractorEnableMetadata(pc) {
		t.Fatal("expected update: dataset flag must override default enable_metadata=0")
	}
	ext := pc["Extractor:A"].(map[string]interface{})
	if got, _ := ext["enable_metadata"].(int); got != 1 {
		t.Fatalf("expected enable_metadata=1 after override, got %v", ext["enable_metadata"])
	}
	if _, ok := ext["metadata"].([]any); !ok {
		t.Fatalf("expected metadata field schema injected, got %#v", ext["metadata"])
	}
}

func TestInjectExtractorEnableMetadata_NoFields(t *testing.T) {
	pc := map[string]interface{}{
		"enable_metadata": true,
		"Extractor:A":     map[string]interface{}{},
	}
	if InjectExtractorEnableMetadata(pc) {
		t.Fatal("expected no update when no fields configured")
	}
}
