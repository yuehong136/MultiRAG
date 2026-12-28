package common

import (
	"context"
	"errors"
	"math"
	"reflect"
	"strings"
	"sync"
	"testing"
)

func vec(a, b, c float32) []float32 { return []float32{a, b, c} }

func TestMemStoreTopK(t *testing.T) {
	m := NewMemStore()
	m.Add(Product{ID: "a", Vector: vec(1, 0, 0)})
	m.Add(Product{ID: "b", Vector: vec(0, 1, 0)})
	m.Add(Product{ID: "c", Vector: vec(0, 0, 1)})

	// query aligned with "a" → exact match
	hits := m.TopK(vec(1, 0, 0), 3, 0.0)
	if len(hits) != 3 {
		t.Fatalf("expected 3 hits, got %d", len(hits))
	}
	if hits[0].ID != "a" || hits[0].Score < 0.999 {
		t.Fatalf("expected top hit a with score ~1, got %s %.3f", hits[0].ID, hits[0].Score)
	}

	// threshold filters out orthogonal vectors
	hits = m.TopK(vec(1, 0, 0), 3, 0.5)
	if len(hits) != 1 || hits[0].ID != "a" {
		t.Fatalf("threshold=0.5 should keep only a, got %v", hits)
	}

	// k caps results
	hits = m.TopK(vec(0.6, 0.6, 0.6), 2, 0.0)
	if len(hits) != 2 {
		t.Fatalf("k=2 should cap to 2, got %d", len(hits))
	}
}

func TestMemStoreUpsertDelete(t *testing.T) {
	m := NewMemStore()
	m.Add(Product{ID: "x", Vector: vec(1, 0, 0)})
	m.Add(Product{ID: "y", Vector: vec(0, 1, 0)})
	m.Upsert(Product{ID: "x", Vector: vec(0, 0, 1)})
	if got := m.TopK(vec(0, 0, 1), 1, 0.99); len(got) != 1 || got[0].ID != "x" {
		t.Fatalf("upsert did not replace x vector: %v", got)
	}
	m.Delete("x")
	if m.Len() != 1 {
		t.Fatalf("delete failed, len=%d", m.Len())
	}
	if got := m.Snapshot(); len(got) != 1 || got[0].ID != "y" {
		t.Fatalf("snapshot wrong after delete: %v", got)
	}
}

func TestStableRowID(t *testing.T) {
	a := StableRowID("t1", "d1", "structure", "hello")
	b := StableRowID("t1", "d1", "structure", "hello")
	c := StableRowID("t1", "d1", "structure", "world")
	if a != b {
		t.Fatalf("same parts must yield same id: %s vs %s", a, b)
	}
	if a == c {
		t.Fatalf("different content must yield different id")
	}
	// part order must not collide
	if StableRowID("ab", "c") == StableRowID("a", "bc") {
		t.Fatalf("part-ordering collided")
	}
}

func TestLocalize(t *testing.T) {
	if got := Localize("plain", "zh"); got != "plain" {
		t.Fatalf("string passthrough: %q", got)
	}
	// Lists render as numbered lines (mirrors Python's _struct_localize).
	if got := Localize([]string{"en-only"}, "zh"); got != "1. en-only" {
		t.Fatalf("slice numbered join: %q", got)
	}
	if got := Localize([]any{"a", "b"}, "en"); got != "1. a\n2. b" {
		t.Fatalf("any-slice numbered join: %q", got)
	}
	m := map[string]string{"en": "E", "zh": "中"}
	if got := Localize(m, "zh"); got != "中" {
		t.Fatalf("map lang pick: %q", got)
	}
	if got := Localize(m, "fr"); got != "E" {
		t.Fatalf("map fallback en: %q", got)
	}
	// lang == "en" with no "en" key yields "" (no arbitrary-language fallback,
	// matching Python).
	if got := Localize(map[string]string{"zh": "中"}, "en"); got != "" {
		t.Fatalf("no arbitrary fallback: %q", got)
	}
	// Nested map values localize recursively (list under lang key).
	if got := Localize(map[string]any{"en": []any{"x", "y"}}, "zh"); got != "1. x\n2. y" {
		t.Fatalf("nested en fallback: %q", got)
	}
}

func TestGuardrails(t *testing.T) {
	g := CapacityGuardrails{MaxItems: 2, OnExceed: ExceedError}
	o := Outputs{Products: make([]Product, 3)}
	if !g.Exceeded(o) {
		t.Fatalf("expected breach on MaxItems=2 with 3 products")
	}
	if err := checkGuardrails(g, o); err != ErrCapacityExceeded {
		t.Fatalf("expected ErrCapacityExceeded, got %v", err)
	}

	// flush path: a sink receives the buffer and it is reset
	flushed := false
	sink := sinkFunc(func(_ context.Context, items []Product) error {
		flushed = true
		if len(items) != 3 {
			t.Fatalf("sink got %d items", len(items))
		}
		return nil
	})
	err := o.EnforceGuardrails(CapacityGuardrails{MaxItems: 2, OnExceed: ExceedFlush}, sink, context.Background())
	if err != nil || !o.Flushed || !flushed {
		t.Fatalf("flush path failed: flushed=%v err=%v", flushed, err)
	}
	if len(o.Products) != 0 {
		t.Fatalf("buffer should be reset after flush, got %d", len(o.Products))
	}
}

func TestEnforceGuardrails(t *testing.T) {
	// Error policy: returns ErrCapacityExceeded, leaves products untouched.
	o := Outputs{Products: make([]Product, 5)}
	err := o.EnforceGuardrails(CapacityGuardrails{MaxItems: 2, OnExceed: ExceedError}, nil, context.Background())
	if err != ErrCapacityExceeded {
		t.Fatalf("EnforceGuardrails(error) = %v, want ErrCapacityExceeded", err)
	}
	if len(o.Products) != 5 {
		t.Errorf("error policy must not drop products, got len=%d", len(o.Products))
	}

	// Flush policy with sink: emits and resets.
	var captured []Product
	sink := sinkFunc(func(_ context.Context, items []Product) error {
		captured = append(captured, items...)
		return nil
	})
	o = Outputs{Products: make([]Product, 5)}
	err = o.EnforceGuardrails(CapacityGuardrails{MaxItems: 2, OnExceed: ExceedFlush}, sink, context.Background())
	if err != nil {
		t.Fatalf("EnforceGuardrails(flush+sink) err = %v", err)
	}
	if !o.Flushed {
		t.Error("Flushed flag not set after flush")
	}
	if len(o.Products) != 0 {
		t.Errorf("products not reset after flush, len=%d", len(o.Products))
	}
	if len(captured) != 5 {
		t.Errorf("sink got %d items, want 5", len(captured))
	}

	// Flush policy WITHOUT sink: degrades to no-op (preserves the buffer
	// for downstream merging; the caller decides whether to continue).
	o = Outputs{Products: make([]Product, 5)}
	err = o.EnforceGuardrails(CapacityGuardrails{MaxItems: 2, OnExceed: ExceedFlush}, nil, context.Background())
	if err != nil {
		t.Fatalf("EnforceGuardrails(flush+nil sink) err = %v", err)
	}
	if o.Flushed {
		t.Error("Flushed should stay false when no sink is available")
	}
	if len(o.Products) != 5 {
		t.Errorf("nil-sink flush should preserve products, got len=%d", len(o.Products))
	}

	// Under-limit: both error and flush policies must be no-ops.
	for _, on := range []ExceedAction{ExceedError, ExceedFlush} {
		o := Outputs{Products: make([]Product, 2)}
		err := o.EnforceGuardrails(CapacityGuardrails{MaxItems: 5, OnExceed: on}, sink, context.Background())
		if err != nil {
			t.Errorf("under-limit EnforceGuardrails(%s) err = %v", on, err)
		}
		if o.Flushed {
			t.Errorf("under-limit Flushed should be false (on=%s)", on)
		}
	}
}

func TestPackBatches(t *testing.T) {
	chunks := []Chunk{
		{ID: "1", Text: "aaaa"},
		{ID: "2", Text: "bbbb"},
		{ID: "3", Text: "cccccccccccc"}, // oversized
		{ID: "4", Text: "dddd"},
	}
	// EstimateTokens ≈ len/4 → 1,1,3,1. budget 2 → [1,2],[3],[4]
	batches := PackBatches(chunks, 2, nil)
	if len(batches) != 3 {
		t.Fatalf("expected 3 batches, got %d: %v", len(batches), batches)
	}
	if len(batches[1]) != 1 || batches[1][0].ID != "3" {
		t.Fatalf("oversized chunk must be alone: %v", batches[1])
	}

	// zero budget → single batch
	if got := PackBatches(chunks, 0, nil); len(got) != 1 || len(got[0]) != 4 {
		t.Fatalf("zero budget should be one batch of all: %v", got)
	}
}

// checkGuardrails mirrors the error-path the variant Run applies before return.
func checkGuardrails(g CapacityGuardrails, o Outputs) error {
	if g.OnExceed == ExceedError && g.Exceeded(o) {
		return ErrCapacityExceeded
	}
	return nil
}

type sinkFunc func(ctx context.Context, items []Product) error

func (f sinkFunc) Emit(ctx context.Context, items []Product) error { return f(ctx, items) }

type testChat func(context.Context, ChatRequest) (*ChatResponse, error)

func (f testChat) Chat(ctx context.Context, req ChatRequest) (*ChatResponse, error) {
	return f(ctx, req)
}

func TestCompileJSONAndCancellation(t *testing.T) {
	called := 0
	chat := testChat(func(_ context.Context, req ChatRequest) (*ChatResponse, error) {
		called++
		if !req.JSONMode {
			t.Fatal("missing JSON mode")
		}
		return &ChatResponse{Content: req.UserPrompt}, nil
	})
	result, err := GenJSON(t.Context(), chat, ChatRequest{UserPrompt: "reply: \n" + strings.Repeat("\u0060", 3) + "json\n{\"text\":\"\\\"\"}\n" + strings.Repeat("\u0060", 3)})
	if err != nil || result["text"] != "\"" {
		t.Fatal(result, err)
	}
	for _, bad := range []string{"secret provider body", "null", "[]"} {
		if _, err := GenJSON(t.Context(), chat, ChatRequest{UserPrompt: bad}); err == nil || strings.Contains(err.Error(), bad) {
			t.Fatal(err)
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := GenJSON(ctx, chat, ChatRequest{}); !errors.Is(err, context.Canceled) || called != 4 {
		t.Fatal(err, called)
	}
	if _, err := ResolveDeps(ctx, nil, "tenant", "model", "embed"); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if _, err := ResolveGroupTemplates(ctx, nil, "tenant", []string{"group"}); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}

func TestMemStoreStableSnapshotsAndDimensions(t *testing.T) {
	m := NewMemStore()
	row := Product{ID: "a", Meta: map[string]any{"source_chunk_ids": []any{"one"}}, Vector: vec(1, 0, 0)}
	m.Add(row)
	m.Add(row)
	m.Add(Product{ID: "b", Vector: vec(1, 0, 0)})
	m.Add(Product{ID: "short", Vector: []float32{1}})
	m.Add(Product{ID: "empty"})
	row.Vector[0] = 0
	snap := m.Snapshot()
	m.MergeSourceChunkIDs("a", []string{"", "one", "two", "two"})
	if len(snap) != 4 || !reflect.DeepEqual(snap[0].Meta["source_chunk_ids"], []any{"one"}) || snap[0].Vector[0] != 1 {
		t.Fatal(snap)
	}
	if got := m.Snapshot()[0].Meta["source_chunk_ids"]; !reflect.DeepEqual(got, []string{"one", "two"}) {
		t.Fatal(got)
	}
	hits := m.TopK(vec(1, 0, 0), 0, 0)
	if len(hits) != 2 || hits[0].ID != "a" || hits[1].ID != "b" || len(m.TopK(nil, 1, 0)) != 0 {
		t.Fatal(hits)
	}
	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Go(func() {
			for j := 0; j < 25; j++ {
				m.MergeSourceChunkIDs("a", []string{"new"})
				s := m.Snapshot()
				_ = s[0].Meta["source_chunk_ids"]
				_ = m.TopK(vec(1, 0, 0), 2, 0.5)
			}
		})
	}
	wg.Wait()
	m.Delete("a")
	if hits = m.TopK(vec(1, 0, 0), 0, 0); len(hits) != 1 || hits[0].ID != "b" {
		t.Fatal(hits)
	}
}

func TestCompiledGroupAndVariantParameters(t *testing.T) {
	for in, want := range map[string]Variant{"mind_map": VariantMindmap, "dataset_nav": VariantDatasetnav, "Structure": VariantStructure, "RAPTOR": VariantRaptor, "Wiki": VariantWiki} {
		p, err := ParseParam(map[string]any{"variant": in})
		if err != nil || p.Variant != want {
			t.Fatal(in, err)
		}
	}
	p, err := ParseParam(map[string]any{"compilation_template_group_ids": []any{"alpha", "beta"}})
	if err != nil || p.Variant != "" || len(p.GroupIDs) != 2 {
		t.Fatal(p, err)
	}
	for _, v := range []any{nil, []any{}, []any{"alpha", 5}, []any{"", "alpha"}, []string{" "}} {
		if _, err := ParseParam(map[string]any{"compilation_template_group_ids": v}); err == nil {
			t.Fatalf("accepted invalid template groups: %#v", v)
		}
	}
}

type vectorReply [][]float32

func (v vectorReply) Dimensions() int                                       { return 0 }
func (v vectorReply) Encode(context.Context, []string) ([][]float32, error) { return v, nil }

func TestMalformedAndCancelledResponses(t *testing.T) {
	for _, v := range []vectorReply{nil, {{1}, nil}, {{1}, {2, 3}}, {{1}, {float32(math.Inf(1))}}, {{1}, {float32(math.NaN())}}} {
		if out, err := Encode(t.Context(), v, []string{"a", "b"}); err == nil || out != nil {
			t.Fatal("accepted invalid batch", v)
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	chat := testChat(func(context.Context, ChatRequest) (*ChatResponse, error) {
		cancel()
		return &ChatResponse{Content: "late"}, nil
	})
	if out, err := Generate(ctx, chat, ChatRequest{}); out != nil || !errors.Is(err, context.Canceled) {
		t.Fatal("accepted late response", out, err)
	}
	sink := NewProductSink(ctx, CapacityGuardrails{}, nil)
	if err := sink.Add(Product{ID: "late"}); !errors.Is(err, context.Canceled) || sink.TotalItems() != 0 {
		t.Fatal("accepted cancelled output", err)
	}
}
