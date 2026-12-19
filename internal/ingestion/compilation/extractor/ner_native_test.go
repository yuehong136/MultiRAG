//go:build cgo && integration

package extractor

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestNativeNamedEntities(t *testing.T) {
	e := NewExtractor("en")
	e.IncludeTokens = true
	for _, spec := range enTests {
		t.Run(spec.name, func(t *testing.T) {
			result, err := e.Extract(spec.text, true)
			if err != nil {
				t.Fatal(err)
			}
			got := map[[2]string]bool{}
			for _, ent := range result.Entities {
				if string([]rune(spec.text)[ent.StartChar:ent.EndChar]) != ent.Text {
					t.Fatalf("incorrect span: %+v", ent)
				}
				got[[2]string{ent.Text, ent.Label}] = true
			}
			for _, pair := range spec.wantEntities {
				if !got[pair] {
					t.Errorf("missing %v in %+v", pair, result.Entities)
				}
			}
			rels := map[relSpec]bool{}
			for _, r := range result.Relations {
				rels[relSpec{r.Subject.Text, r.Predicate, r.Object.Text}] = true
			}
			for _, rel := range spec.wantRels {
				if !rels[rel] {
					t.Errorf("missing %v in %+v", rel, result.Relations)
				}
			}
			if result.Metadata["n_tokens"].(int) == 0 {
				t.Fatal("missing tokens")
			}
			if spec.name == "no_entities" && (len(got) != 0 || len(rels) != 0) {
				t.Fatalf("unexpected entities: %+v", result)
			}
		})
	}
	e.ConfidenceThreshold = 0.99
	empty, err := e.ExtractEntities("John works for Microsoft.")
	if err != nil || len(empty) != 0 {
		t.Fatalf("threshold %v %v", empty, err)
	}
}

func TestNativeChineseText(t *testing.T) {
	t.Setenv("SPACY_MODEL_DIR", "")
	text := "马云在杭州创立了阿里巴巴。"
	got, err := NewExtractor("zh").Extract(text, true)
	if err != nil {
		t.Fatal(err)
	}
	want := []Entity{{Text: "马云", Label: "PERSON", StartChar: 0, EndChar: 2}, {Text: "杭州", Label: "GPE", StartChar: 3, EndChar: 5}, {Text: "阿里巴巴", Label: "ORG", StartChar: 8, EndChar: 12}}
	if len(got.Entities) != len(want) || len(got.Relations) != 3 {
		t.Fatalf("Chinese extraction: %+v", got)
	}
	for i, e := range got.Entities {
		if e.Text != want[i].Text || e.Label != want[i].Label || e.StartChar != want[i].StartChar || e.EndChar != want[i].EndChar {
			t.Errorf("span %d: %+v", i, e)
		}
	}
}

func TestNativeParserAndTagger(t *testing.T) {
	// The pinned resource includes shared token vectors for Japanese.
	// An explicit complete English model also exercises the English parse.
	t.Run("bundled", func(t *testing.T) {
		t.Setenv("SPACY_MODEL_DIR", "")
		dir := NewExtractor("ja").findModelDir()
		tokens := []string{"私", "は", "学生", "です", "。"}
		deps, err := ParseTokensWithParser(filepath.Join(dir, "ner"), filepath.Join(dir, "parser"), tokens)
		if err != nil || len(deps) != len(tokens) {
			t.Fatalf("parse: %v, %v", deps, err)
		}
		for i, dep := range deps {
			if dep.Text != tokens[i] || dep.Index != i || dep.Head < 0 || dep.Head >= len(tokens) || dep.Dep == "" {
				t.Fatalf("bad parse: %+v", dep)
			}
		}
		b, err := json.Marshal(tokens)
		if err != nil {
			t.Fatal(err)
		}
		raw, err := RunTagger(filepath.Join(dir, "ner"), filepath.Join(dir, "tagger"), string(b))
		if err != nil {
			t.Fatal(err)
		}
		var tags []struct{ Text, Tag string }
		if err = json.Unmarshal([]byte(raw), &tags); err != nil || len(tags) != len(tokens) {
			t.Fatalf("tags: %s, %v", raw, err)
		}
		for i, tok := range tags {
			if tok.Text != tokens[i] || tok.Tag == "" {
				t.Fatalf("tag %d: %+v", i, tok)
			}
		}
	})
	if dir := os.Getenv("SPACY_MODEL_DIR"); dir != "" {
		t.Run("configured", func(t *testing.T) {
			src := []string{"John", "works", "for", "Microsoft", "."}
			deps, err := ParseTokensWithParser(filepath.Join(dir, "ner"), filepath.Join(dir, "parser"), src)
			if err != nil || len(deps) != len(src) || deps[0].Head != 1 || deps[0].Dep != "nsubj" || deps[1].Dep != "ROOT" || deps[3].Dep != "pobj" {
				t.Fatalf("English parse: %+v %v", deps, err)
			}
		})
	}
}
