package nlp

import (
	"context"
	"errors"
	"math"
	"slices"
	"testing"

	"multirag/internal/service/nav"
)

func TestNavigationInvalidInputAndEmptyScope(t *testing.T) {
	for _, vec := range [][]float32{nil, {0, 0}, {1}, {1, float32(math.NaN())}, {float32(math.Inf(-1)), 1}} {
		if _, err := navUnit(vec, 2); err == nil {
			t.Fatalf("accepted vector %v", vec)
		}
	}
	var s *NavService
	items, err := s.Search(t.Context(), "t", "d", "q", nil, []string{}, 2)
	if err != nil || len(items) != 0 {
		t.Fatal(items, err)
	}
	if _, err = s.Search(t.Context(), "t", "d", "q", nil, nil, 2); !errors.Is(err, nav.ErrUnavailable) {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err = s.Search(ctx, "t", "d", "q", nil, []string{}, 2); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}

func TestNavigationProjectionRequiresAuthorizedSourceAndFreshEmbedding(t *testing.T) {
	p := navProjection{service: &NavService{}, rows: navTree{}}
	p.snapshot.names = map[string]string{"doc": "name"}
	p.snapshot.tenant.ID = "t"
	p.snapshot.kb.ID = "d"
	in := nav.UpsertDocInput{TenantID: "t", DatasetID: "d", DocID: "doc", CompileKind: "tree", Summary: "section", TemplateIDs: []string{"tree"}}
	if err := p.UpsertDoc(t.Context(), in); !errors.Is(err, nav.ErrUnavailable) {
		t.Fatal(err)
	}
	in.Embedding = []float32{3, 4}
	for _, wrong := range []func(*nav.UpsertDocInput){
		func(i *nav.UpsertDocInput) { i.DocID = "foreign" },
		func(i *nav.UpsertDocInput) { i.DatasetID = "foreign" },
		func(i *nav.UpsertDocInput) { i.TenantID = "foreign" },
		func(i *nav.UpsertDocInput) { i.CompileKind = "dataset_nav" },
		func(i *nav.UpsertDocInput) { i.TemplateIDs = nil },
	} {
		other := in
		wrong(&other)
		if err := p.UpsertDoc(t.Context(), other); err == nil || len(p.rows) != 0 {
			t.Fatal(other, err, p.rows)
		}
	}
	if err := p.UpsertDoc(t.Context(), in); err != nil {
		t.Fatal(err)
	}
	if err := p.UpsertDoc(t.Context(), in); err == nil {
		t.Fatal("duplicate")
	}
	id := navID(navKind, "t", "d", "doc")
	if got := p.rows[id]; got.Name != "name" || !slices.Equal(got.Vector, []float32{.6, .8}) {
		t.Fatal(got)
	}
	p.previous, p.rows = p.rows, navTree{}
	p.snapshot.names["doc"] = "renamed"
	if err := p.UpsertDoc(t.Context(), in); err != nil || p.rows[id].Name != "renamed" {
		t.Fatal(p.rows[id], err)
	}
	p.rows = navTree{}
	in.Summary = "replacement"
	in.Embedding = nil
	if err := p.UpsertDoc(t.Context(), in); !errors.Is(err, nav.ErrUnavailable) {
		t.Fatal(err)
	}
}
