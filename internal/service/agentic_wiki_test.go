package service

import (
	"context"
	"errors"
	"fmt"
	"reflect"
	"testing"

	"multirag/internal/agenticrag"
	"multirag/internal/entity"
)

func TestWikiReferencesRankPublishedPagesOnly(t *testing.T) {
	scope := agenticrag.Scope{KB: &entity.Knowledgebase{EmbdID: "model"}, Documents: []string{"allowed"}}
	page := func(id, body string, vector []float32) map[string]any {
		row := map[string]any{"id": id, "compile_kwd": "wiki_page", "kc_kind": "page", "kc_slug": id, "content_with_weight": body, "source_doc_ids": []string{"allowed"}, "source_chunk_ids": []string{id}}
		if len(vector) > 0 {
			row["q_2_vec"] = vector
		}
		return row
	}
	var rows []map[string]any
	for i := 0; i < 80; i++ {
		rows = append(rows, page(fmt.Sprintf("other%d", i), "other", nil))
	}
	private := page("private", "harbor", []float32{1, 0})
	private["source_doc_ids"] = []string{"allowed", "other"}
	draft := page("draft", "harbor", nil)
	draft["compile_kwd"] = "wiki_page_draft"
	section := page("section", "harbor", nil)
	section["kc_kind"] = "section"
	missing := page("missing", "harbor", nil)
	delete(missing, "source_chunk_ids")
	body := page("body", "harbor bulletin", nil)
	semantic := page("semantic", "pier", []float32{1, 0})
	both := page("both", "port", []float32{0.9, 0.1})
	both["kc_title"] = "Harbor"
	rows = append(rows, private, draft, section, missing, body, semantic, both)
	embed := func(ctx context.Context, query string) ([]float32, error) {
		if query != "harbor" {
			t.Error("unexpected query", query)
		}
		return []float32{1, 0}, ctx.Err()
	}
	check := func(want []string) {
		t.Helper()
		refs, err := wikiReferences(t.Context(), scope, rows, "harbor", embed)
		if err != nil {
			t.Fatal(err)
		}
		var got []string
		for _, ref := range refs {
			got = append(got, ref.Chunks...)
		}
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("got %v want %v", got, want)
		}
	}
	check([]string{"both", "semantic", "body"})
	refused := errors.New("encoder unavailable")
	if _, err := wikiReferences(t.Context(), scope, rows, "harbor", func(context.Context, string) ([]float32, error) { return nil, refused }); !errors.Is(err, refused) {
		t.Fatal(err)
	}
	scope.KB.EmbdID = ""
	check([]string{"both", "body"})
	scope.Documents = []string{}
	check(nil)
}
