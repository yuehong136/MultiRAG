package infinity

import (
	"context"
	"errors"
	"net"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/google/uuid"
	"multirag/internal/common"
	"multirag/internal/testsupport"
)

func testInfinityPoolLifecycle(t *testing.T) {
	t.Setenv("INFINITY_POOL_MAX_SIZE", "1")
	cfg, _ := infinityScratchConfig(t)
	c, err := NewInfinityClient(&cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer c.close()
	first, release, err := c.checkoutConn(t.Context(), "hold")
	if err != nil {
		t.Fatal(err)
	}
	defer release()
	wait, cancel := context.WithTimeout(t.Context(), 50*time.Millisecond)
	defer cancel()
	err = c.checkHealth(wait)
	var saturated *poolExhaustedError
	if !errors.Is(err, context.DeadlineExceeded) || !errors.As(err, &saturated) || saturated.Code() != common.CodeConnectionPoolExhausted {
		t.Fatal("missing exhaustion cause", err)
	}
	var wg sync.WaitGroup
	for range 8 {
		wg.Go(release)
	}
	wg.Wait()
	if stats := c.pool.Stats(); stats.AvailableConnections != 1 || stats.InUseConnections != 0 {
		t.Fatal(stats)
	}
	c.dbName = "missing_" + strings.ReplaceAll(uuid.NewString(), "-", "")[:12]
	if _, done, err := c.checkoutDatabase(t.Context(), "absent database"); err == nil {
		done()
		t.Fatal("nonexistent database opened")
	}
	if c.pool.Stats().InUseConnections != 0 {
		t.Fatal("lookup error leaked connection")
	}
	c.dbName = cfg.DBName
	second, finish, err := c.checkoutConn(t.Context(), "reused")
	if err != nil {
		t.Fatal(err)
	}
	defer finish()
	if first != second {
		t.Error("healthy idle session was discarded")
	}
	closed := make(chan error, 1)
	waiting := make(chan error, 1)
	go func() { waiting <- c.checkHealth(t.Context()) }()
	go func() { closed <- c.close() }()
	select {
	case err := <-waiting:
		if !errors.Is(err, net.ErrClosed) {
			t.Error(err)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("shutdown did not interrupt wait")
	}
	if !second.IsConnected() {
		t.Fatal("shutdown disconnected a borrowed session")
	}
	if _, err := second.GetDatabase(cfg.DBName); err != nil {
		t.Fatal(err)
	}
	finish()
	if err := <-closed; err != nil {
		t.Fatal(err)
	}
	if stats := c.pool.Stats(); !stats.Closed || stats.TotalConnections != 0 {
		t.Fatal(stats)
	}
}

func testSingleSlotProvisioning(t *testing.T) {
	t.Setenv("INFINITY_POOL_MAX_SIZE", "1")
	cfg, path := infinityScratchConfig(t)
	cfg.DocMetaMappingFileName = "doc_meta_infinity_mapping.json"
	e, err := NewEngine(&cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer e.Close()
	reader, err := openMemoryConnection(t.Context(), &cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer reader.Disconnect()
	db, err := reader.GetDatabase(cfg.DBName)
	if err != nil {
		t.Fatal(err)
	}
	journal := testsupport.NewCase(t)
	tenant := "slot" + strings.ReplaceAll(uuid.NewString(), "-", "")[:14]
	base, kb := "multirag_"+tenant, "docs"
	chunks, meta := buildChunkTableName(base, kb), buildMetadataTableName(tenant)
	ctx, cancel := context.WithTimeout(t.Context(), 25*time.Second)
	defer cancel()
	for _, name := range []string{chunks, meta} {
		if _, err := db.GetTable(name); !isMissingTable(err) {
			t.Fatal("table precondition", name, err)
		}
		journal.Event("reserve-infinity-table", map[string]any{"endpoint": cfg.URI, "database": cfg.DBName, "table": name, "config_file": path})
		defer func() {
			var dropErr error
			if name == chunks {
				dropErr = e.DropChunkStore(t.Context(), base, kb)
			} else {
				dropErr = e.DropMetadataStore(t.Context(), tenant)
			}
			_, err := db.GetTable(name)
			journal.Event("cleanup-infinity-table", map[string]any{"endpoint": cfg.URI, "database": cfg.DBName, "table": name, "absent": isMissingTable(err)})
			if dropErr != nil || !isMissingTable(err) {
				t.Error("cleanup failed", name, err, dropErr)
			}
		}()
	}
	rows := []map[string]any{{"id": "chunk", "doc_id": "doc", "kb_id": kb, "q_8_vec": []float32{1, 0, 0, 0, 0, 0, 0, 0}}}
	if _, err := e.InsertChunks(ctx, rows, base, kb); err != nil {
		t.Fatal(err)
	}
	data := []map[string]any{{"id": "doc", "kb_id": kb, "meta_fields": map[string]any{"source": "single"}}}
	if err := e.CreateMetadataStore(ctx, tenant); err != nil {
		t.Fatal(err)
	}
	if _, err := e.InsertMetadata(ctx, data, tenant); err != nil {
		t.Fatal(err)
	}
	for name, id := range map[string]string{meta: "doc", chunks: "chunk"} {
		table, err := db.GetTable(name)
		if err != nil {
			t.Fatal(err)
		}
		result, err := (sdkMemoryTable{table}).query([]string{"id", "kb_id"}, "id = '"+id+"'")
		if err != nil || result == nil || len(result.Data["kb_id"]) != 1 || result.Data["kb_id"][0] != kb {
			t.Fatal("readback", name, result, err)
		}
	}
	scoped, err := e.OpenDocumentStatusStore()
	if err != nil {
		t.Fatal(err)
	}
	if count, err := scoped.DocumentChunkCount(ctx, base, kb, "doc"); err != nil || count != 1 {
		t.Error(count, err)
	}
	if err := scoped.Close(); err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	for range 8 {
		wg.Go(func() {
			if ok, err := e.ChunkStoreExists(ctx, base, kb); err != nil || !ok {
				t.Error(ok, err)
			}
			if ok, err := e.MetadataStoreExists(ctx, tenant); err != nil || !ok {
				t.Error(ok, err)
			}
			if err := e.Ping(ctx); err != nil {
				t.Error(err)
			}
		})
	}
	wg.Wait()
	if stats := e.client.pool.Stats(); stats.TotalConnections != 1 || stats.AvailableConnections != 1 {
		t.Fatal(stats)
	}
}
