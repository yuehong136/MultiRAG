package compilationtemplates

import (
	"reflect"
	"strings"
	"testing"
	"testing/fstest"
)

func TestCompilationDefinitions(t *testing.T) {
	fixture := fstest.MapFS{
		"a.yaml":          {Data: []byte("kind: a\ndisplay_name: A\nconfig: {}")},
		"b.yaml":          {Data: []byte("kind: b\ndisplay_name: B\nconfig: {}")},
		"wiki/guide.yaml": {Data: []byte("topic: Guide\ninstruction: Write\nexample: Paper\nignored: private")},
		"a.txt":           {Data: []byte("kind: invalid")},
	}
	items, err := builtins(fixture)
	if err != nil || len(items) != 2 || items[0]["id"] != "a" {
		t.Fatal("invalid fixture", err)
	}
	if _, err := lookup(fixture, "a.txt"); err == nil {
		t.Fatal("not a YAML template")
	}
	if _, err := Lookup("../wiki"); err == nil {
		t.Fatal("path lookup allowed")
	}
	guides, err := wikiPresets(fixture)
	if err != nil || len(guides) != 1 || len(guides[0]) != 4 || guides[0]["example"] != "Paper" {
		t.Fatal("preset projection", guides, err)
	}
	for _, broken := range []string{"[", "kind: wrong\ndisplay_name: C\nconfig: {}", "kind: b\ndisplay_name: A\nconfig: {}", "kind: b\nkind: b\ndisplay_name: B\nconfig: {}"} {
		fixture["b.yaml"] = &fstest.MapFile{Data: []byte(broken)}
		if partial, err := builtins(fixture); err == nil || partial != nil || !strings.Contains(err.Error(), "b.yaml") {
			t.Fatalf("expected a file-specific error and no partial result, got %v %v", partial, err)
		}
	}
	fixture["wiki/guide.yaml"] = &fstest.MapFile{Data: []byte("[")}
	if partial, err := wikiPresets(fixture); err == nil || partial != nil || !strings.Contains(err.Error(), "wiki/guide.yaml") {
		t.Fatalf("expected a file-specific preset error and no partial result, got %v %v", partial, err)
	}
}

func TestBuiltinIDsAndDefinitionsSurviveRepeatedLoads(t *testing.T) {
	first, err := Builtins()
	if err != nil || len(first) == 0 {
		t.Fatal(err)
	}
	ids := map[string]bool{}
	for _, item := range first {
		id, ok := item["id"].(string)
		if !ok || id == "" || len(id) > 32 || ids[id] || item["kind"] != id {
			t.Fatalf("invalid catalog ID %q", id)
		}
		ids[id] = true
		original, err := Lookup(id)
		if err != nil {
			t.Fatal(err)
		}
		item["config"].(map[string]any)["private_edit"] = true
		if _, ok := original["config"].(map[string]any)["private_edit"]; ok {
			t.Fatal("catalog shares caller state", id)
		}
	}
	for _, required := range []string{"session_essence", "knowledge_graph", "wiki"} {
		if !ids[required] {
			t.Fatal("built-in disappeared", required)
		}
	}
	second, err := Builtins()
	if err != nil || len(first) != len(second) {
		t.Fatal(err)
	}
	for i, item := range second {
		delete(first[i]["config"].(map[string]any), "private_edit")
		if !reflect.DeepEqual(first[i], item) {
			t.Fatalf("catalog mutated on reload: %s", item["id"])
		}
	}
}
