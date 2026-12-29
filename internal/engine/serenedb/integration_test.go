//go:build integration

package serenedb

import (
	"context"
	"errors"
	"fmt"
	"math"
	"os"
	"slices"
	"sync"
	"testing"
	"time"

	"multirag/internal/server/config"
)

func liveEngine(t *testing.T) *Engine {
	t.Helper()
	dsn := os.Getenv("SERENEDB_TEST_DSN")
	if dsn == "" {
		t.Skip("requires a dedicated SERENEDB_TEST_DSN")
	}
	t.Setenv("SERENEDB_DSN", dsn)
	e, err := NewEngine(config.SereneDBConfig{})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := e.Close(); err != nil {
			t.Error(err)
		}
	})
	return e
}

func TestSereneDBConnections(t *testing.T) {
	e := liveEngine(t)
	if !e.SupportsPageRank() || e.Type() != "serenedb" || e.db.Stats().MaxOpenConnections != 8 {
		t.Fatal("engine configuration")
	}
	ctx := t.Context()
	var group sync.WaitGroup
	for n := range 12 {
		group.Go(func() {
			rows, err := e.queryMaps(ctx, "SELECT $1::VARCHAR AS id, ARRAY[1,2,3,4]::FLOAT[4] AS q_4_vec, ARRAY['a','b'] AS important_kwd, '{\"x\":2}'::JSON AS chunk_data", fmt.Sprint(n))
			if err != nil || len(rows) != 1 || rows[0]["id"] != fmt.Sprint(n) {
				t.Errorf("query %d: %v %v", n, err, rows)
				return
			}
			if len(rows[0]["q_4_vec"].([]float64)) != 4 || len(rows[0]["important_kwd"].([]string)) != 2 || rows[0]["chunk_data"].(map[string]any)["x"] != 2.0 {
				t.Error("decoded columns")
			}
		})
	}
	group.Wait()
	cancelled, cancel := context.WithCancel(ctx)
	cancel()
	if !errors.Is(e.Ping(cancelled), context.Canceled) {
		t.Fatal("cancellation lost")
	}
	if err := e.Close(); err != nil || e.Ping(ctx) == nil {
		t.Fatal("closed pool accepted query")
	}
}

func liveTable(t *testing.T, e *Engine) string {
	t.Helper()
	table := fmt.Sprintf("multirag_kb_%x", time.Now().UnixNano())
	t.Cleanup(func() {
		if err := e.exec(context.Background(), "DROP TABLE IF EXISTS "+table); err != nil {
			t.Error(err)
		}
		if exists, err := e.tableExists(context.Background(), table); err != nil || exists {
			t.Error("cleanup", err)
		}
	})
	return table
}

func TestSereneDBChunkLifecycle(t *testing.T) {
	e := liveEngine(t)
	ctx := t.Context()
	table := liveTable(t, e)
	rows := []map[string]any{
		{"id": "a", "doc_id": "d", "content_ltks": "alpha", "extra": map[string]any{"z": 1}, "custom": "中文", "tag_kwd": []string{"a", "b"}, "position_int": [][]int{{1, 2}}, "scope_kwd": "doc"},
		{"id": "b", "doc_id": "d", "q_4_vec": []float64{2, 0, 0, 0}, "content_with_weight": "quoted ' and \\", "available_int": 0},
	}
	if _, err := e.InsertChunks(ctx, rows, table, "k"); err != nil {
		t.Fatal("insert", err)
	}
	if _, err := e.InsertChunks(ctx, rows, table, "k"); err != nil {
		t.Fatal("retry", err)
	}
	if _, ok := rows[0]["kb_id"]; ok {
		t.Fatal("modified input")
	}
	if err := e.CreateChunkStore(ctx, table, "k", 5, ""); err == nil {
		t.Fatal("accepted mismatched dimension")
	}
	if err := e.CreateChunkStore(ctx, table, "k2", 4, ""); err != nil {
		t.Fatal(err)
	}
	if _, err := e.InsertChunks(ctx, []map[string]any{{"id": "neighbor", "doc_id": "d"}}, table, "k2"); err != nil {
		t.Fatal(err)
	}
	if n, err := e.DocumentChunkCount(ctx, table, "k", "d"); err != nil || n != 2 {
		t.Fatal("count", n, err)
	}
	if row, err := e.GetChunk(ctx, table, "b", []string{"k"}); err != nil || row != nil {
		t.Fatal("unavailable leaked", row, err)
	}
	if row, err := e.GetChunkForManagement(ctx, table, "b", []string{"k2"}); err != nil || row != nil {
		t.Fatal("wrong scope", row, err)
	}
	read := func(id string) map[string]any {
		t.Helper()
		raw, err := e.GetChunkForManagement(ctx, table, id, []string{"k"})
		if err != nil || raw == nil {
			t.Fatal("get", err)
		}
		return raw.(map[string]any)
	}
	a, b := read("a"), read("b")
	if a["z"] != 1.0 || a["custom"] != "中文" || a["scope_kwd"] != "doc" || b["q_4_vec_n"] != nil || b["q_4_vec"].([]float64)[0] != 2 {
		t.Fatal("wire decode", a, b)
	}
	for _, bad := range []map[string]any{
		{"id": "neighbor"}, {"id": "bad", "kb_id": "k2"}, {"id": "bad", "q_4_vec": []float64{1}}, {"id": "bad", "q_4_vec": []float64{0, 0, math.Inf(1), 2}}, {"id": "bad", "chunk_data": "invalid"},
	} {
		if _, err := e.InsertChunks(ctx, []map[string]any{{"id": "partial", "doc_id": "d"}, bad}, table, "k"); err == nil {
			t.Fatal("unsafe write")
		}
	}
	if n, err := e.DocumentChunkCount(ctx, table, "k", "d"); err != nil || n != 2 {
		t.Fatal("partial rollback", n, err)
	}
	if err := e.UpdateChunks(ctx, map[string]any{"id": "b"}, map[string]any{"available_int": 1, "q_4_vec": []float32{0, 4, 0, 0}}, table, "k"); err != nil {
		t.Fatal(err)
	}
	var v float64
	if err := e.db.QueryRowContext(ctx, "SELECT q_4_vec_n[2] FROM "+table+" WHERE id='b'").Scan(&v); err != nil || v != 1 {
		t.Fatal("shadow", v, err)
	}
	for _, op := range []string{"add", "remove"} {
		if err := e.UpdateChunks(ctx, map[string]any{"tag_kwd": "b"}, map[string]any{op: map[string]any{"tag_kwd": "new"}}, table, "k"); err != nil {
			t.Fatal(err)
		}
	}
	if !slices.Equal(read("a")["tag_kwd"].([]string), []string{"a", "b"}) {
		t.Fatal("array operations")
	}
	for _, bad := range []map[string]any{{}, {"id": []string{}}, {"unknown": 1}, {"must_not": map[string]any{"exists": "id", "extra": true}}} {
		if _, err := e.DeleteChunks(ctx, bad, table, "k"); err == nil {
			t.Fatal("unsafe delete")
		}
	}
	if count, err := e.DeleteChunks(ctx, map[string]any{"id": []string{"a", "neighbor"}}, table, "k"); err != nil || count != 1 {
		t.Fatal(count, err)
	}
	if err := e.DropChunkStore(ctx, table, "k"); err != nil {
		t.Fatal(err)
	}
	if n, err := e.DocumentChunkCount(ctx, table, "k2", "d"); err != nil || n != 1 {
		t.Fatal("neighbor deleted", n, err)
	}
}
