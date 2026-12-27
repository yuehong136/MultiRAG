package infinity

import (
	"context"
	"fmt"
	"math"
	"strings"
	"testing"

	"github.com/google/uuid"
	infinity "github.com/infiniflow/infinity-go-sdk"

	"multirag/internal/common"
	"multirag/internal/testsupport"
)

func TestChunkFeedbackInfinityScratch(t *testing.T) {
	cfg, path := infinityScratchConfig(t)
	cfg.MappingFileName = "infinity_mapping.json"
	j := testsupport.NewCase(t)
	t.Chdir("../../..")
	t.Run("pool lifecycle", testInfinityPoolLifecycle)
	t.Run("single slot provisioning", testSingleSlotProvisioning)
	ctx := t.Context()
	engine, err := NewEngine(&cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { engine.Close() })
	reader, err := NewEngine(&cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { reader.Close() })
	vector := []float32{1, 0, 0, 0, 0, 0, 0, 0}
	base := "multirag_" + strings.ReplaceAll(uuid.NewString(), "-", "")[:16]
	for _, dataset := range []string{"alpha", "beta"} {
		name := buildChunkTableName(base, dataset)
		j.Event("reserve-infinity-table", map[string]any{"endpoint": cfg.URI, "database": cfg.DBName, "table": name, "config_file": path, "schema": "configs/infinity_mapping.json"})
		if exists, err := reader.ChunkStoreExists(ctx, base, dataset); err != nil || exists {
			t.Fatal("table precondition", exists, err)
		}
		t.Cleanup(func() {
			cleanup := context.WithoutCancel(ctx)
			if err := engine.DropChunkStore(cleanup, base, dataset); err != nil {
				t.Error(err)
			}
			exists, err := reader.ChunkStoreExists(cleanup, base, dataset)
			j.Event("cleanup-infinity-table", map[string]any{"endpoint": cfg.URI, "database": cfg.DBName, "table": name, "absent": !exists && err == nil})
			if exists || err != nil {
				t.Error("table survived cleanup", exists, err)
			}
		})
		if err := engine.CreateChunkStore(ctx, base, dataset, 8, "naive"); err != nil {
			t.Fatal(err)
		}
		rows := []map[string]any{{"id": "hit", "kb_id": dataset, "q_8_vec": vector}}
		if _, err := engine.InsertChunks(ctx, rows, base, dataset); err != nil {
			t.Fatal(err)
		}
	}
	db, release, err := reader.client.checkoutDatabase(ctx, "independent feedback reader")
	if err != nil {
		t.Fatal(err)
	}
	defer release()
	read := func(dataset, id string, count int, want int64) {
		t.Helper()
		table, err := db.GetTable(buildChunkTableName(base, dataset))
		if err != nil {
			t.Fatal(err)
		}
		result, err := table.Output([]string{common.PAGERANK_FLD}).Filter(fmt.Sprintf("id = '%s'", id)).ToResult()
		if err != nil {
			t.Fatal(err)
		}
		values := result.(*infinity.QueryResult).Data[common.PAGERANK_FLD]
		if len(values) != count {
			t.Fatalf("%s/%s: want %d rows, got %+v", dataset, id, count, values)
		}
		for _, value := range values {
			if got, ok := infinityInteger(value); !ok || got != want {
				t.Fatalf("%s/%s: expected %d, got %T %+v", dataset, id, want, value, value)
			}
		}
	}
	read("alpha", "hit", 1, 0)
	for _, step := range []struct {
		delta float64
		want  int64
	}{{1, 1}, {1, 2}, {-1, 1}, {125, 100}, {1, 100}, {-120, 0}, {-1, 0}} {
		if err := engine.AdjustChunkPagerank(ctx, base, "hit", "alpha", step.delta, 0, 100); err != nil {
			t.Fatalf("delta %g: %v", step.delta, err)
		}
		read("alpha", "hit", 1, step.want)
	}
	read("beta", "hit", 1, 0)
	for _, args := range [][3]float64{{0.5, 0, 100}, {1, 0.25, 100}, {1, 0, 100.5}, {1, 100, 0}, {math.NaN(), 0, 100}, {math.Inf(1), 0, 100}} {
		if err := engine.AdjustChunkPagerank(ctx, base, "hit", "alpha", args[0], args[1], args[2]); err == nil {
			t.Errorf("invalid adjustment accepted: %v", args)
		}
	}
	canceled, cancel := context.WithCancel(ctx)
	cancel()
	if err := engine.AdjustChunkPagerank(canceled, base, "hit", "alpha", 1, 0, 100); err == nil {
		t.Error("canceled adjustment succeeded")
	}
	read("alpha", "hit", 1, 0)
	// A shared engine must serialize votes on the same logical key while
	// different datasets can use their own independent Thrift connections.
	results := make(chan error, 8)
	for range 4 {
		for _, dataset := range []string{"alpha", "beta"} {
			go func() { results <- engine.AdjustChunkPagerank(ctx, base, "hit", dataset, 1, 0, 100) }()
		}
	}
	for range 8 {
		if err := <-results; err != nil {
			t.Error(err)
		}
	}
	read("alpha", "hit", 1, 4)
	read("beta", "hit", 1, 4)
	// Bypass the normal writer to seed malformed data. Neither a duplicate
	// logical key nor a row stored in the wrong table may be adjusted.
	table, err := db.GetTable(buildChunkTableName(base, "alpha"))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := table.Insert([]map[string]any{
		{"id": "foreign", "kb_id": "beta", "q_8_vec": vector},
		{"id": "dup", "kb_id": "alpha", "q_8_vec": vector},
		{"id": "dup", "kb_id": "alpha", "q_8_vec": vector},
	}); err != nil {
		t.Fatal(err)
	}
	for _, id := range []string{"missing", "foreign", "dup"} {
		if err := engine.AdjustChunkPagerank(ctx, base, id, "alpha", 1, 0, 100); err == nil {
			t.Errorf("%s should not be adjusted", id)
		}
	}
	read("alpha", "foreign", 1, 0)
	read("alpha", "dup", 2, 0)
}
