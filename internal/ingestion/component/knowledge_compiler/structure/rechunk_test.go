package structure

import (
	"context"
	"errors"
	"slices"
	"strings"
	"testing"
	"time"

	base "multirag/internal/common"
	"multirag/internal/ingestion/component/knowledge_compiler/common"
)

func TestSemanticBudget(t *testing.T) {
	for length, want := range map[int]int{0: 2048, 8192: 2048, 20480: 2048, 30000: 3000, 40960: 4096, 999999: 4096} {
		if got := structureBudget("knowledge_graph", length); got != want {
			t.Fatalf("length %d gives %d, want %d", length, got, want)
		}
		if got := structureBudget("timeline", length); got != 4096 {
			t.Fatal(got)
		}
	}
}

func TestSemanticSourcesBoundedContiguousAndComplete(t *testing.T) {
	rows := []common.Chunk{{ID: "t1", Text: "first", Ordinal: 0}, {ID: "t2", Text: "second", Ordinal: 1}, {ID: "t3", Text: "image", Ordinal: 2, Atomic: true, Meta: map[string]any{"img_id": "asset"}}, {ID: "t4", Text: "fourth", Ordinal: 3}, {ID: "t5", Text: "fifth", Ordinal: 4}, {ID: "t6", Text: "sixth", Ordinal: 5}, {ID: "t8", Text: "missing", Ordinal: 7}}
	raw := []any{
		"malformed",
		map[string]any{"id": "c1", "source_chunk_ids": []any{"t4", "t2-t1", "t1", "unknown"}, "text": "fake"},
		map[string]any{"id": "c1", "source_chunk_ids": "t2-t5"},
		map[string]any{"id": "c3", "source_chunk_ids": []any{"t6-t9999999999", "t9223372036854775807-t1"}},
	}
	groups, aliases := groupSources(raw, rows, "doc")
	expected := []string{"first\n\nsecond", "image", "fourth", "fifth", "sixth", "missing"}
	if len(groups) != len(expected) {
		t.Fatalf("unexpected groups %#v", groups)
	}
	for i, group := range groups {
		if group.Text != expected[i] || group.ID != base.ChunkID("doc", expected[i]) || group.Meta["text"] != expected[i] {
			t.Fatal(group)
		}
	}
	if groups[1].Meta["img_id"] != "asset" || rows[2].Meta["id"] != nil {
		t.Fatal("metadata changed")
	}
	if !slices.Equal(aliases["c1"], []string{groups[0].ID, groups[2].ID}) || !slices.Equal(aliases["c3"], []string{groups[4].ID, groups[5].ID}) {
		t.Fatal(aliases)
	}
	unchanged, _ := groupSources(nil, rows, "doc")
	if len(unchanged) != len(rows) {
		t.Fatal(unchanged)
	}
}

type semanticChat func(context.Context, common.ChatRequest) (*common.ChatResponse, error)

func (f semanticChat) Chat(ctx context.Context, req common.ChatRequest) (*common.ChatResponse, error) {
	return f(ctx, req)
}

func TestSemanticRunCancelsStalledEarlierBatch(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	blocked := make(chan struct{})
	drained := make(chan struct{})
	failed := errors.New("late grouping failed")
	chat := semanticChat(func(ctx context.Context, req common.ChatRequest) (*common.ChatResponse, error) {
		if strings.Contains(req.UserPrompt, "[CHUNK_ID: t1]") {
			close(blocked)
			defer close(drained)
			<-ctx.Done()
			return nil, ctx.Err()
		}
		select {
		case <-blocked:
			return nil, failed
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	})
	cfg := map[string]any{"kind": "knowledge_graph", "rechunk": true}
	deps := common.Deps{Chat: chat, LLMMaxLength: 8192, Embed: hashEmbedder{dim: 8}}
	rows := []common.Chunk{{ID: "t1", Text: strings.Repeat("a", 10000)}, {ID: "t2", Ordinal: 1, Text: "second"}}
	result, err := Run(ctx, deps, common.Param{MaxWorkers: 2}, common.Inputs{DocID: "doc", Chunks: rows, VariantSpecific: map[string]any{"parser_config": cfg}})
	if !errors.Is(err, failed) || len(result.Products) > 0 {
		t.Fatal(err)
	}
	select {
	case <-drained:
	default:
		t.Fatal("stalled extraction leaked")
	}
}
