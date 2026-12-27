package infinity

import (
	"context"
	"github.com/google/uuid"
	"multirag/internal/engine/types"
	"multirag/internal/testsupport"
	"slices"
	"strings"
	"testing"
)

func TestHybridMinimumShouldMatchInfinityScratch(t *testing.T) {
	cfg, path := infinityScratchConfig(t)
	cfg.MappingFileName = "infinity_mapping.json"
	j := testsupport.NewCase(t)
	ctx := t.Context()
	t.Chdir("../../..")
	eng, err := NewEngine(&cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { eng.Close() })
	base := "multirag_" + strings.ReplaceAll(uuid.NewString(), "-", "")[:16]
	const dataset = "focused"
	table := buildChunkTableName(base, dataset)
	j.Event("reserve-infinity-table", map[string]any{"endpoint": cfg.URI, "database": cfg.DBName, "table": table, "config_file": path})
	if exists, err := eng.ChunkStoreExists(ctx, base, dataset); exists || err != nil {
		t.Fatal(err, exists)
	}
	t.Cleanup(func() {
		ctx := context.WithoutCancel(ctx)
		if err := eng.DropChunkStore(ctx, base, dataset); err != nil {
			t.Error(err)
		}
		exists, err := eng.ChunkStoreExists(ctx, base, dataset)
		j.Event("cleanup-infinity-table", map[string]any{"table": table, "absent": !exists && err == nil})
		if exists || err != nil {
			t.Error("table cleanup", err)
		}
	})
	if err := eng.CreateChunkStore(ctx, base, dataset, 8, "naive"); err != nil {
		t.Fatal(err)
	}
	const full = "annual risk report global weather update garden flower ocean jungle"
	for _, row := range []struct {
		id, doc, content string
		available        int
		vector           []float32
	}{
		{"all", "chosen", full, 1, []float32{1, 0, 0, 0, 0, 0, 0, 0}},
		{"one", "chosen", "annual", 1, []float32{0, 1, 0, 0, 0, 0, 0, 0}},
		{"disabled", "chosen", full, 0, []float32{1, 0, 0, 0, 0, 0, 0, 0}},
		{"unrelated", "outside", full, 1, []float32{1, 0, 0, 0, 0, 0, 0, 0}},
	} {
		doc := map[string]any{"id": row.id, "kb_id": dataset, "doc_id": row.doc, "available_int": row.available, "content_with_weight": row.content, "content_ltks": row.content, "q_8_vec": row.vector}
		if _, err := eng.InsertChunks(ctx, []map[string]any{doc}, base, dataset); err != nil {
			t.Fatal(err)
		}
	}
	for _, minimum := range []float64{0.3, 0, 0.1} {
		result, err := eng.Search(ctx, &types.SearchRequest{IndexNames: []string{base}, KbIDs: []string{dataset}, Filter: map[string]any{"doc_id": []string{"chosen"}, "available_int": 1}, SelectFields: []string{"id"}, Limit: 8,
			MatchExprs: []any{&types.MatchTextExpr{Fields: []string{"content_ltks"}, MatchingText: full, TopN: 8, ExtraOptions: map[string]any{"minimum_should_match": minimum}},
				&types.MatchDenseExpr{VectorColumnName: "q_8_vec", EmbeddingData: []float64{1, 0, 0, 0, 0, 0, 0, 0}, TopN: 8, ExtraOptions: map[string]any{"similarity": 0.95}},
				&types.FusionExpr{Method: "weighted_sum", TopN: 8, FusionParams: map[string]any{"weights": "0.3,0.7"}}}})
		if err != nil {
			t.Fatal(err)
		}
		ids := eng.GetDocIDs(result.Chunks)
		slices.Sort(ids)
		want := []string{"all"}
		if minimum <= 0.1 {
			want = append(want, "one")
		}
		if !slices.Equal(ids, want) {
			t.Fatalf("minimum %v got %v, want %v", minimum, ids, want)
		}
	}
}
