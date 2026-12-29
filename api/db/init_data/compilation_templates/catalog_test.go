package compilationtemplates

import (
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
		if _, err := builtins(fixture); err == nil {
			t.Fatal("malformed or duplicate definition accepted")
		}
	}
	fixture["wiki/guide.yaml"] = &fstest.MapFile{Data: []byte("[")}
	if _, err := wikiPresets(fixture); err == nil {
		t.Fatal("broken preset accepted")
	}
}
