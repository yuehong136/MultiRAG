package document

import (
	"encoding/json"
	"errors"
	"reflect"
	"testing"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/ingestion/component/chunker"
	"multirag/internal/ingestion/pipeline"
	"multirag/internal/testsupport/ingestiondb"
)

func TestDocumentRaptorPatch(t *testing.T) {
	for _, raw := range []any{nil, false, map[string]any{"tree_order": 4}, map[string]any{"max_token": 511}, map[string]any{"threshold": 0.1}, map[string]any{"clustering_ratio": "0"}} {
		_, err := documentPipelineSwitch(nil, &entity.Knowledgebase{}, &entity.Document{}, &UpdateDatasetDocumentRequest{ParserConfig: map[string]any{"raptor": raw}})
		if err == nil {
			t.Fatalf("invalid RAPTOR settings were accepted: %#v", raw)
		}
	}
	if _, err := documentPipelineSwitch(nil, &entity.Knowledgebase{}, &entity.Document{}, &UpdateDatasetDocumentRequest{ParserConfig: map[string]any{"raptor": map[string]any{"do_raptor": true, "clustering_threshold": 0.0, "clustering_ratio": 1.0}}}); err != nil {
		t.Fatal(err)
	}
}

func TestDocumentPipelinePatch(t *testing.T) {
	db := ingestiondb.Open(t)
	if err := db.AutoMigrate(&entity.UserCanvas{}); err != nil {
		t.Fatal(err)
	}
	node := func(name string, params map[string]any) map[string]any {
		return map[string]any{"obj": map[string]any{"component_name": name, "params": params}}
	}
	family := func(value any) map[string]any { return map[string]any{"pdf": value} }
	legacy := func(value any) map[string]any { return map[string]any{"setups": family(value)} }
	dsl := entity.JSONMap{"dsl": map[string]any{"components": map[string]any{
		"File":    node("File", map[string]any{}),
		"read":    node("Parser", legacy(map[string]any{"output_format": "json", "remove_toc": true, "suffix": []any{"pdf"}})),
		"split":   node("TokenChunker", map[string]any{"delimiter_mode": "delimiter", "delimiters": []any{"!!"}, "chunk_token_size": 512}),
		"extract": node("Extractor", map[string]any{}),
	}}}
	target, other := "target", "other"
	for _, id := range []string{target, other} {
		if err := db.Create(&entity.UserCanvas{ID: id, UserID: "owner", CanvasCategory: "dataflow_canvas", DSL: dsl}).Error; err != nil {
			t.Fatal(err)
		}
	}
	kb := &entity.Knowledgebase{TenantID: "owner", PipelineID: &target, ParserConfig: entity.JSONMap{"read": legacy(map[string]any{"output_format": "text", "remove_toc": true})}}
	doc := &entity.Document{PipelineID: &target, ParserConfig: entity.JSONMap{"raptor": map[string]any{"do_raptor": true}, "retired": true}}
	edit := func(flow *string, patch map[string]any) (entity.JSONMap, error) {
		var mode *int
		if flow != nil {
			mode = new(2)
		}
		return documentPipelineSwitch(db, kb, doc, &UpdateDatasetDocumentRequest{ParseType: mode, PipelineID: flow, ParserConfig: patch})
	}
	changes := map[string]any{
		"read":     family(map[string]any{"remove_toc": false}),
		"split":    map[string]any{"chunk_token_size": 99, "overlapped_percent": 0, "children_delimiters": []any{"@@"}},
		"metadata": map[string]any{"type": "object"},
		"extract":  map[string]any{"auto_keywords": 0, "llm_id": ""},
	}
	before := common.DeepMergeMaps(nil, changes)
	cfg, err := edit(nil, changes)
	if err != nil {
		t.Fatal(err)
	}
	expected := family(map[string]any{"output_format": "json", "remove_toc": false, "suffix": []any{"pdf"}})
	if !reflect.DeepEqual(cfg["read"], expected) || !reflect.DeepEqual(changes, before) || cfg["retired"] != true || !reflect.DeepEqual(cfg["raptor"], doc.ParserConfig["raptor"]) || !reflect.DeepEqual(cfg["extract"], changes["extract"]) {
		t.Fatal("lost runtime defaults, changed request or replaced global settings", cfg)
	}
	raw, err := json.Marshal(dsl)
	if err != nil {
		t.Fatal(err)
	}
	resolved, err := pipeline.ResolveDocumentParameters(string(raw), cfg, "")
	if err != nil || !reflect.DeepEqual(resolved.Overrides["read"], expected) {
		t.Fatal("runtime", err, resolved.Overrides)
	}
	params := common.ExtractPipelineDefaults(dsl)["split"].(map[string]any)
	c, err := chunker.NewTokenChunker(common.DeepMergeMaps(params, resolved.Overrides["split"].(map[string]any)))
	if err != nil {
		t.Fatal(err)
	}
	result, err := c.Invoke(t.Context(), nil, map[string]any{"name": "fixture.txt", "output_format": "text", "text": "abc@@xyz"})
	if err != nil {
		t.Fatal(err)
	}
	if chunks := result["chunks"].([]map[string]any); len(chunks) != 2 || chunks[0]["text"] != "abc@@" || chunks[1]["text"] != "xyz" {
		t.Fatal("child delimiter was not applied", chunks)
	}
	doc.ParserConfig = cfg
	doc.ParserConfig["read"] = legacy(map[string]any{"remove_toc": false})
	cfg, err = edit(&target, map[string]any{"read": family(map[string]any{"suffix": []any{}})})
	if err != nil || !reflect.DeepEqual(cfg["read"], family(map[string]any{"remove_toc": false, "suffix": []any{}})) {
		t.Fatal("same-graph family must replace defaults", err, cfg)
	}
	doc.PipelineID = &other
	cfg, err = edit(&target, changes)
	if err != nil || !reflect.DeepEqual(cfg["read"], family(map[string]any{"output_format": "text", "remove_toc": false})) {
		t.Fatal("did not edit the selected dataset snapshot", err, cfg)
	}
	cfg, err = edit(&target, map[string]any{"read": legacy(map[string]any{"suffix": []any{}})})
	if err != nil || !reflect.DeepEqual(cfg["read"], family(map[string]any{"output_format": "text", "remove_toc": true, "suffix": []any{}})) {
		t.Fatal("legacy setups", err, cfg)
	}
	cfg, err = edit(&target, map[string]any{"read": legacy(map[string]any{"pages": []any{[]any{4, 4}, []any{1, 2}, []any{2, 2}}})})
	if err != nil || !reflect.DeepEqual(cfg["read"], family(map[string]any{"output_format": "text", "remove_toc": true, "pages": [][]int{{1, 2}, {4, 4}}})) {
		t.Fatal(err, cfg)
	}
	for _, bad := range []map[string]any{
		{"read": family(map[string]any{"pages": [][]int{{2, 1}}})},
		{"File": map[string]any{}}, {"old": map[string]any{}}, {"read": false}, {"split": map[string]any{"missing": 3}}, {"read": map[string]any{"outputs": nil}}, {"read": map[string]any{"setups": map[string]any{"outputs": false}}}, {"extract": map[string]any{"llm_id": 1}},
	} {
		if _, err := edit(&target, bad); !errors.Is(err, errDocumentPipelineConfig) {
			t.Fatalf("accepted %v: %v", bad, err)
		}
	}
	kb.TenantID = "other"
	if _, err := edit(nil, changes); !errors.Is(err, ErrPipelineUnavailable) {
		t.Fatal("cross-tenant edit", err)
	}
}
