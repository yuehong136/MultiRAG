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
	expected := []string{"audio", "book", "email", "general", "laws", "manual", "one", "paper", "picture", "presentation", "qa", "resume", "table", "tag"}
	if !slices.Equal(r.Refs(), expected) || !r.IsValid("naive") {
		t.Fatal(r.Refs())
	}
	for i, entry := range r.List() {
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
		entry.DSL[0] = 0
		if !json.Valid(r.List()[i].DSL) {
			t.Fatal("caller mutated registry")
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
