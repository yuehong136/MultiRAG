package compilationtemplates

import "testing"

func TestWikiMode(t *testing.T) {
	data, err := Lookup("wiki")
	if err != nil {
		t.Fatal(err)
	}
	config := data["config"].(map[string]any)
	if _, old := config["plan"]; old || config["mode"] != "entity" {
		t.Fatal("Wiki must default to entity mode")
	}
}
