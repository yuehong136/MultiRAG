package document

import (
	"reflect"
	"testing"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/ingestion/pipeline"
	coresvc "multirag/internal/service"
)

func TestPipelineSelectionModes(t *testing.T) {
	builtin, canvas, bad := 1, 2, 7
	id, flow, empty := "book", "123456789abcdef0123456789abcdef0", ""
	for _, tc := range []struct {
		mode                     *int
		parser, pipeline         *string
		wantParser, wantPipeline *string
		invalid                  bool
	}{
		{nil, nil, nil, nil, nil, false},
		{nil, &id, nil, nil, nil, true},
		{nil, nil, &flow, nil, nil, true},
		{&builtin, nil, nil, nil, nil, true},
		{&builtin, &empty, &flow, nil, nil, true},
		{nil, &id, &flow, nil, nil, true},
		{&builtin, &id, &flow, &id, nil, false},
		{&canvas, &id, &flow, nil, &flow, false},
		{&canvas, &id, &empty, nil, nil, true},
		{&canvas, nil, nil, nil, nil, true},
		{&bad, &id, nil, nil, nil, true},
	} {
		p, c, err := coresvc.SelectDatasetParser(tc.mode, tc.parser, tc.pipeline)
		if (err != nil) != tc.invalid || !reflect.DeepEqual(p, tc.wantParser) || !reflect.DeepEqual(c, tc.wantPipeline) {
			t.Fatalf("selection %+v: %v %v %v", tc, p, c, err)
		}
	}
}

func TestComponentParametersApplyOnlyToSelectedBuiltin(t *testing.T) {
	const parser = "Parser:HipSignsRhyme"
	const split = "TokenChunker:SixApplesFall"
	existing, err := pipeline.LoadBuiltinDSL("naive")
	if err != nil {
		t.Fatal(err)
	}
	patch := map[string]any{
		parser:        map[string]any{"pdf": map[string]any{"parse_method": "plain_text"}, "outputs": true, "no_such_param": 1},
		"Parser:gone": map[string]any{"secret": "value"},
		"File":        map[string]any{"location": "forged"},
		split:         map[string]any{"chunk_token_size": 87},
	}
	cfg, err := coresvc.BuiltinParserConfig("naive", nil, patch)
	if err != nil {
		t.Fatal(err)
	}
	p := cfg[parser].(map[string]any)
	if p["outputs"] != nil || p["no_such_param"] != nil || p["doc"] == nil || cfg["Parser:gone"] != nil || cfg["File"] != nil || cfg["chunk_token_num"] != 87 {
		t.Fatal("wrong effective configuration", cfg)
	}
	dsl, err := BuiltinDocumentDSL(&entity.Document{ParserID: "naive", ParserConfig: cfg})
	if err != nil {
		t.Fatal(err)
	}
	settings := common.ExtractPipelineDefaults(dsl)
	if settings[parser].(map[string]any)["pdf"].(map[string]any)["parse_method"] != "plain_text" || settings[split].(map[string]any)["chunk_token_size"] != 87 {
		t.Fatal("stored parameters did not reach the runtime", settings)
	}
	p["pdf"].(map[string]any)["parse_method"] = "changed"
	fresh, err := pipeline.LoadBuiltinDSL("general")
	if err != nil || !reflect.DeepEqual(fresh, existing) || patch[parser].(map[string]any)["pdf"].(map[string]any)["parse_method"] != "plain_text" {
		t.Fatal("shared parameters mutated", err)
	}
}
