package infinity

import (
	"context"
	"encoding/json"
	"net"
	"os"
	"strings"
	"testing"

	"github.com/google/uuid"
	"multirag/internal/common"
	serverconfig "multirag/internal/server/config"

	"multirag/internal/testsupport"
)

func TestRenameTagInfinity(t *testing.T) {
	path := os.Getenv("MULTIRAG_AFTERDCF_G_INFINITY_CONFIG")
	if path == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("isolated Infinity config required")
		}
		t.Skip("requires isolated Infinity Thrift service")
	}
	raw, err := os.ReadFile(path)
	var cfg serverconfig.InfinityConfig
	if err != nil || json.Unmarshal(raw, &cfg) != nil {
		t.Fatal("invalid Infinity config")
	}
	host, _, err := net.SplitHostPort(cfg.URI)
	if err != nil || (host != "127.0.0.1" && host != "localhost" && host != "::1") || cfg.DBName != "default_db" {
		t.Fatal("isolated Infinity required")
	}
	j := testsupport.NewCase(t)
	t.Chdir("../../..")
	if err := common.InitLogger("error", common.FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	ctx := t.Context()
	store, err := NewEngine(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { store.Close() })
	reader, err := NewEngine(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { reader.Close() })
	base := "multirag_" + strings.ReplaceAll(uuid.NewString(), "-", "")
	kb := "abc"
	j.Event("reserve-tag-table", map[string]any{"base": base, "dataset": kb})
	if exists, err := reader.ChunkStoreExists(ctx, base, kb); err != nil || exists {
		t.Fatal(exists, err)
	}
	t.Cleanup(func() {
		check := context.WithoutCancel(ctx)
		if err := store.DropChunkStore(check, base, kb); err != nil {
			t.Error(err)
		}
		exists, err := reader.ChunkStoreExists(check, base, kb)
		j.Event("cleanup-tag-table", map[string]any{"base": base, "dataset": kb, "absent": !exists && err == nil})
		if err != nil || exists {
			t.Error(exists, err)
		}
	})
	if err := store.CreateChunkStore(ctx, base, kb, 2, "naive"); err != nil {
		t.Fatal(err)
	}
	if _, err := store.InsertChunks(ctx, []map[string]any{{"id": "one", "kb_id": kb, "tag_kwd": []string{"old", "keep"}, "available_int": 1}, {"id": "two", "kb_id": kb, "tag_kwd": []string{"old", "new"}, "available_int": 1}, {"id": "three", "kb_id": kb, "tag_kwd": []string{"oldest"}, "available_int": 1}}, base, kb); err != nil {
		t.Fatal(err)
	}
	if err := store.UpdateChunks(ctx, map[string]any{"tag_kwd": "old", "kb_id": kb}, map[string]any{"remove": map[string]any{"tag_kwd": "old"}, "add": map[string]any{"tag_kwd": "new"}}, base, kb); err != nil {
		t.Fatal(err)
	}
	for id, want := range map[string]string{"one": "keep###new", "two": "new", "three": "oldest"} {
		row, err := reader.GetChunk(ctx, base, id, []string{kb})
		data, ok := row.(map[string]any)
		if err != nil || !ok || data["tag_kwd"] != want {
			t.Fatal(id, want, row, err)
		}
	}
}
