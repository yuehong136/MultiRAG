package mindmap

import (
	"encoding/json"
	"strings"
	"testing"

	"multirag/internal/utility"
)

func TestRenderPrompt(t *testing.T) {
	got := renderPrompt("THE TEXT")
	if !strings.Contains(got, "-TEXT-\nTHE TEXT") {
		t.Fatalf("input_text not substituted: %q", got)
	}
	if strings.Contains(got, "{input_text}") {
		t.Fatalf("placeholder survived: %q", got)
	}
	// The verbatim prompt body must be present.
	if !strings.Contains(got, "Generate a title for user's 'TEXT'。") {
		t.Fatalf("prompt body drifted")
	}
}

func TestPackSections_Budget(t *testing.T) {
	// budget = max(4096*0.8, 4096-512) = 3584; with the len-based fake
	// tokenizer each section of 2000 tokens packs one per batch.
	tok := fakeTok{}
	sections := []string{strings.Repeat("a", 8000), strings.Repeat("b", 8000), "short"}
	got := packSections(sections, tok)
	if len(got) != 2 {
		t.Fatalf("batches = %d, want 2 (2000+2000 > 3584 splits)", len(got))
	}
	// An oversized section is never split: it forms its own batch.
	big := packSections([]string{strings.Repeat("x", 20000)}, tok)
	if len(big) != 1 {
		t.Fatalf("oversized section must stay whole: %d batches", len(big))
	}
}

type fakeTok struct{}

func (fakeTok) NumTokens(s string) int { return len(s) / 4 }

func TestTreeToProducts_ParentLinks(t *testing.T) {
	root := &utility.Node{ID: "root", Children: []*utility.Node{
		{ID: "A", Children: []*utility.Node{{ID: "A1"}, {ID: "A2"}}},
		{ID: "B"},
	}}
	products, err := treeToProducts("t1", "d1", root)
	if err != nil {
		t.Fatal(err)
	}
	if len(products) != 5 {
		t.Fatalf("products = %d, want 5 (root+A+A1+A2+B)", len(products))
	}
	if products[0].Meta["kind"] != "root" || products[0].ParentID != "" {
		t.Errorf("root product malformed: %+v", products[0].Meta)
	}
	if products[1].ParentID != products[0].ID {
		t.Errorf("A parent link = %q, want root id", products[1].ParentID)
	}
	var aID string
	for _, p := range products {
		if p.Meta["name"] == "A" {
			aID = p.ID
		}
	}
	for _, p := range products {
		if n, _ := p.Meta["name"].(string); n == "A1" || n == "A2" {
			if p.ParentID != aID {
				t.Errorf("%s parent = %q, want A id", n, p.ParentID)
			}
		}
	}
}

func TestSerializeNode_Shape(t *testing.T) {
	root := &utility.Node{ID: "Top \"quoted\"", Children: []*utility.Node{{ID: "child"}}}
	js, err := serializeNode(root)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.HasPrefix(js, `{"id":"Top \"quoted\""`) {
		t.Errorf("serializeNode = %q", js)
	}
}

func TestRepeatedLeafTextKeepsParentAndSiblingIdentity(t *testing.T) {
	node := &utility.Node{ID: "root", Children: []*utility.Node{
		{ID: "A", Children: []*utility.Node{{ID: "same"}, {ID: "same"}}},
		{ID: "B", Children: []*utility.Node{{ID: "same"}}},
	}}
	first, err := treeToProducts("t", "d", node)
	if err != nil {
		t.Fatal(err)
	}
	second, err := treeToProducts("t", "d", node)
	if err != nil {
		t.Fatal(err)
	}
	if len(first) != 6 || len(second) != len(first) {
		t.Fatal("missing tree nodes")
	}
	ids := map[string]bool{}
	for i, p := range first {
		if p.ID == "" || ids[p.ID] || p.ID != second[i].ID {
			t.Fatalf("duplicate or unstable id at %d", i)
		}
		ids[p.ID] = true
	}
	if first[3].ParentID != first[1].ID || first[4].ParentID != first[1].ID || first[5].ParentID != first[2].ID {
		t.Fatal("identical leaves moved between branches")
	}
}

func TestMindmapNodeEscapingAndOrder(t *testing.T) {
	title := "引用 \"斜杠\\\r\n\t\x00\x1f🌊"
	root := &utility.Node{ID: title, Children: []*utility.Node{{ID: "第一"}, {ID: title}}}
	products, err := treeToProducts("t1", "d1", root)
	if err != nil {
		t.Fatal(err)
	}
	var decoded jsonNode
	if err := json.Unmarshal([]byte(products[0].Content), &decoded); err != nil {
		t.Fatal(err)
	}
	if decoded.ID != title || len(decoded.Children) != 2 || decoded.Children[0].ID != "第一" || decoded.Children[1].ID != title || decoded.Children[1].Children == nil {
		t.Fatalf("mind map lost characters, order or empty arrays: %#v", decoded)
	}
}
