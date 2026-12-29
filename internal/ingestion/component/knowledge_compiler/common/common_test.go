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
	if _, err := ResolveTemplates(ctx, nil, "tenant", Selector{GroupID: "group"}); !errors.Is(err, context.Canceled) {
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

func TestCompilerSelectorContract(t *testing.T) {
	for field, want := range map[string]Selector{
		"compilation_template_group_id": {GroupID: "id"},
		"compilation_template_id":       {TemplateID: "id"},
		"builtin_compiler_id":           {BuiltinCompilerID: "id"},
	} {
		p, err := ParseParam(map[string]any{field: " id "})
		if err != nil || p.Selector != want || p.Variant != "" {
			t.Fatalf("%s %#v %v", field, p, err)
		}
		for _, invalid := range []any{nil, "", " ", []string{"id"}, []any{"id"}, true, 7} {
			if _, err := ParseParam(map[string]any{field: invalid}); err == nil {
				t.Fatalf("accepted %s=%v", field, invalid)
			}
		}
	}
	for _, legacy := range []string{"variant", "compilation_template_group_ids", "compilation_template_ids", "template_ids", "template_group_ids", "group_ids", "compilation_template_group_id", "builtin_compiler_id"} {
		if _, err := ParseParam(map[string]any{"compilation_template_id": "id", legacy: "tree"}); err == nil {
			t.Fatalf("accepted conflicting %s", legacy)
		}
	}
	if _, err := ParseParam(nil); err == nil {
		t.Fatal("executed blank draft")
	}
	if _, err := ParseSelector(nil, false); err != nil {
		t.Fatal(err)
	}
}

func TestBuiltinCompilerSelection(t *testing.T) {
	for _, kind := range []string{"tree", "wiki", "knowledge_graph", "session_graph", "session_essence", "timeline", "mind_map", "page_index"} {
		selector := Selector{BuiltinCompilerID: kind}
		templates, err := ResolveTemplates(t.Context(), nil, "tenant", selector)
		if err != nil || len(templates) != 1 || templates[0].ID != kind || templates[0].Kind != kind {
			t.Fatalf("%s %+v %v", kind, templates, err)
		}
		templates[0].ParserConfig["kind"] = "corrupt"
		fresh, err := ResolveTemplates(t.Context(), nil, "tenant", selector)
		if err != nil || fresh[0].ParserConfig["kind"] == "corrupt" {
			t.Fatal("built-in configuration leaked", kind, err)
		}
	}
	for _, id := range []string{"../tree", "tree.yaml", "missing", "raptor"} {
		if _, err := ResolveTemplates(t.Context(), nil, "tenant", Selector{BuiltinCompilerID: id}); err == nil {
			t.Fatalf("invalid builtin %s", id)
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
}

func TestVectorFromChunkMap(t *testing.T) {
	for _, v := range []any{[]float32{1, 2}, []float64{1, 2}, []any{float64(1), float64(2)}} {
		vec, err := VectorFromChunkMap(map[string]any{"q_2_vec": v}, 2)
		if err != nil || len(vec) != 2 || vec[1] != 2 {
			t.Fatal(vec, err)
		}
	}
	if v, err := VectorFromChunkMap(map[string]any{"score": 1}, 2); err != nil || v != nil {
		t.Fatal(v, err)
	}
	for _, row := range []map[string]any{
		{"q_3_vec": []float32{1, 2, 3}}, {"q_2_vec": []any{"x", float64(2)}}, {"q_2_vec": []float32{1}}, {"q_2_vec": []float64{math.NaN(), 1}}, {"q_2_vec": []float64{math.MaxFloat64, 1}}, {"q_2_vec": []float32{1, 2}, "q_1_vec": []float32{1}},
	} {
		if vec, err := VectorFromChunkMap(row, 2); err == nil || len(vec) > 0 {
			t.Fatal(row)
		}
	}
}
