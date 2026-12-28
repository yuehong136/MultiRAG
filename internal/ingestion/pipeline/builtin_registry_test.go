package pipeline

import (
	"bytes"
	"encoding/json"
	"reflect"
	"slices"
	"testing"
	"testing/fstest"

	"multirag/agent/templates"
)

func TestBuiltinRegistry(t *testing.T) {
	r, err := DefaultRegistry()
	if err != nil {
		t.Fatal(err)
	}
	expected := []string{"audio", "book", "email", "general", "laws", "manual", "one", "paper", "picture", "presentation", "qa", "resume", "table"}
	if !slices.Equal(r.Refs(), expected) || !r.IsValid("naive") {
		t.Fatal(r.Refs())
	}
	if r.IsValid("knowledge_compiler") {
		t.Fatal("standalone compiler example advertised as a builtin parser")
	}
	catalog := r.List()
	if catalog.Total != len(expected) || len(catalog.BuiltinPipelines) != catalog.Total {
		t.Fatalf("invalid total: %+v", catalog)
	}
	for i, meta := range catalog.BuiltinPipelines {
		tpl, ok := r.Get(meta.ParserID)
		if !ok || tpl.BuiltinPipelineMeta != meta {
			t.Fatalf("missing or inconsistent %s", meta.ParserID)
		}
		entry := *tpl
		raw, err := templates.Ingestion.ReadFile(entry.Filename)
		if err != nil {
			t.Fatal(err)
		}
		var original struct {
			Title map[string]string
			DSL   json.RawMessage
		}
		if err := json.Unmarshal(raw, &original); err != nil || entry.ParserID != expected[i] || entry.Title != original.Title["en"] || !bytes.Equal(entry.DSL, original.DSL) {
			t.Fatalf("invalid catalog item %s: %v", entry.ParserID, err)
		}
		assertPipelineFamilies(t, entry)
		entry.DSL[0] = 0
		again, ok := r.Get(entry.ParserID)
		if !ok || !json.Valid(again.DSL) {
			t.Fatal("caller mutated registry")
		}
	}
	catalog.BuiltinPipelines[0].Title = ""
	if r.List().BuiltinPipelines[0].Title == "" {
		t.Fatal("caller mutated catalog")
	}
	for _, id := range []string{"unknown", "other-tenant-canvas", "", "../manual"} {
		if entry, ok := r.Get(id); ok || entry != nil {
			t.Errorf("unexpected template %q", id)
		}
	}
	general, err := LoadBuiltinDSL("general")
	if err != nil {
		t.Fatal(err)
	}
	old, err := LoadBuiltinDSL("naive")
	if err != nil || !reflect.DeepEqual(old, general) {
		t.Fatal("alias mismatch", err)
	}
	delete(old, "components")
	if general["components"] == nil {
		t.Fatal("shared template")
	}
	for _, id := range []string{"", "NAIVE", "knowledge_graph", "../manual", "unknown"} {
		if _, err := LoadBuiltinDSL(id); err == nil || r.IsValid(id) {
			t.Fatalf("accepted %q", id)
		}
	}
}

func TestBuiltinRegistryRejectsMissingOrBrokenDSL(t *testing.T) {
	for _, fixture := range []string{"", "{", "{}", "{\"dsl\":{}}", `{"dsl":{"components":{}}}`} {
		files := fstest.MapFS{}
		if fixture != "" {
			files["ingestion_pipeline_general.json"] = &fstest.MapFile{Data: []byte(fixture)}
		}
		if _, err := newRegistry(files); err == nil {
			t.Errorf("accepted %s", fixture)
		}
	}
}

func assertPipelineFamilies(t *testing.T, entry BuiltinPipeline) {
	t.Helper()
	var dsl struct {
		Components map[string]struct {
			Obj struct {
				Name   string `json:"component_name"`
				Params map[string]any
			}
			Upstream, Downstream []string
		}
	}
	if err := json.Unmarshal(entry.DSL, &dsl); err != nil {
		t.Fatal(err)
	}
	const auto = "Extractor:AutoExtractDefault"
	n, exists := dsl.Components[auto]
	want := !slices.Contains([]string{"qa", "resume", "table"}, entry.ParserID)
	if exists != want {
		t.Fatalf("unexpected automatic extractor in %s: %t", entry.ParserID, exists)
	}
	if entry.ParserID == "resume" {
		resume := dsl.Components["Extractor:ThreeDrinksAct"].Obj
		if resume.Name != "Extractor" || resume.Params["auto_tags"] != float64(0) || resume.Params["field_name"] == "" {
			t.Fatalf("resume extractor: %v", resume)
		}
	}
	if exists {
		p := n.Obj.Params
		if n.Obj.Name != "Extractor" || p["auto_questions"] != float64(0) || p["auto_keywords"] != float64(0) || p["auto_tags"] != float64(0) || p["field_name"] != "" || p["llm_id"] != "" {
			t.Fatalf("extractor enabled in %s: %v", entry.ParserID, p)
		}
		if len(n.Upstream) != 1 || len(n.Downstream) != 1 || !slices.Equal(dsl.Components[n.Upstream[0]].Downstream, []string{auto}) || !slices.Equal(dsl.Components[n.Downstream[0]].Upstream, []string{auto}) || dsl.Components[n.Downstream[0]].Obj.Name != "Tokenizer" {
			t.Fatalf("invalid wiring in %s", entry.ParserID)
		}
	}
	foundParser := false
	for _, node := range dsl.Components {
		if node.Obj.Name != "Parser" {
			continue
		}
		foundParser = true
		if _, ok := node.Obj.Params["setups"]; ok || len(node.Obj.Params) < 2 {
			t.Fatalf("missing parser families in %s", entry.ParserID)
		}
	}
	if !foundParser {
		t.Fatalf("no parser in %s", entry.ParserID)
	}
}

func TestLawsAndResumeBuiltinDefaults(t *testing.T) {
	load := func(method, id string) map[string]any {
		t.Helper()
		dsl, err := LoadBuiltinDSL(method)
		if err != nil {
			t.Fatal(err)
		}
		return dsl["components"].(map[string]any)[id].(map[string]any)["obj"].(map[string]any)["params"].(map[string]any)
	}
	const parser = "Parser:HipSignsRhyme"
	all := load("naive", parser)["pdf"].(map[string]any)
	if got, _ := json.Marshal(all["pages"]); string(got) != "[[1,100000]]" {
		t.Fatalf("default pages=%s", got)
	}
	pdf := load("laws", parser)["pdf"].(map[string]any)
	if pdf["remove_toc"] != true {
		t.Error("laws PDF must omit its table of contents")
	}
	pdf["remove_toc"] = false
	if load("laws", parser)["pdf"].(map[string]any)["remove_toc"] != true {
		t.Error("PDF override changed the registered template")
	}
	resume := load("resume", "TitleChunker:FlatMiceFix")
	if _, ok := resume["root_chunk_as_heading"]; ok || resume["method"] != "hierarchy" {
		t.Errorf("unexpected resume hierarchy: %v", resume)
	}
}
