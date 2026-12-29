package component

import "testing"

func TestHTMLTOCDispatchUsesSourceLanguage(t *testing.T) {
	const body = "<body><h1>Table of Contents</h1><p>Chapter One</p><p>Chapter Two</p><h2>Chapter One</h2><p>First paragraph.</p></body>"
	for _, enabled := range []bool{false, true} {
		c, err := NewParserComponent(map[string]any{"html": map[string]any{"output_format": "json", "remove_toc": enabled, "lang": "Chinese"}})
		if err != nil {
			t.Fatal(err)
		}
		out, err := c.Invoke(t.Context(), nil, map[string]any{"name": "book.html", "binary": []byte(body)})
		if err != nil {
			t.Fatal(err)
		}
		items := out["json"].([]map[string]any)
		if enabled {
			if len(items) != 2 || items[0]["text"] != "Chapter One" || items[0]["ck_type"] != "heading" || items[1]["text"] != "First paragraph." {
				t.Fatal(items)
			}
		} else if len(items) != 5 || items[2]["text"] != "Chapter Two" {
			t.Fatal(items)
		}
	}
}
