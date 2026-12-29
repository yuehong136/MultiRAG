//go:build integration

package serenedb

import (
	"context"
	"errors"
	"fmt"
	"os"
	"sync"
	"testing"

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
