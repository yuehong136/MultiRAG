//go:build integration

package engine_test

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"testing"

	"multirag/internal/engine"
	"multirag/internal/engine/elasticsearch"
	"multirag/internal/engine/infinity"
	"multirag/internal/engine/types"
	"multirag/internal/server"
	"multirag/internal/service/nlp"
)

// Read-only fixture. The runner provisions two datasets, including a disabled
// chunk, and reads the unchanged source independently after this test.
func TestChatRetrievalSQLLive(t *testing.T) {
	kind := os.Getenv("MULTIRAG_CHAT_SQL_TEST_ENGINE")
	if kind == "" {
		t.Skip("requires an isolated chat retrieval fixture")
	}
	t.Chdir(filepath.Join("..", ".."))
	const base = "multirag_batch6beae"
	table := base
	kbs := []string{"blue"}
	nameCol := "docnm_kwd"
	var db engine.DocEngine
	var err error
	switch kind {
	case "elasticsearch":
		db, err = elasticsearch.NewEngine(&server.ElasticsearchConfig{Hosts: os.Getenv("MULTIRAG_CHAT_SQL_ES")})
	case "infinity":
		port, e := strconv.Atoi(os.Getenv("MULTIRAG_CHAT_SQL_PG_PORT"))
		if e != nil {
			t.Fatal(e)
		}
		db, err = infinity.NewEngine(&server.InfinityConfig{URI: os.Getenv("MULTIRAG_CHAT_SQL_THRIFT"), PostgresPort: port, DBName: "default_db"})
		table += "_blue"
		nameCol = "docnm"
	default:
		t.Fatalf("unknown fixture %s", kind)
	}
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	query := func(sql string) ([]map[string]interface{}, error) {
		return db.RunSQL(t.Context(), table, sql, kbs, "json")
	}
	rows, err := query(fmt.Sprintf("SELECT doc_id, docnm_kwd FROM %s ORDER BY doc_id", table))
	if err != nil || len(rows) != 1 || rows[0]["doc_id"] != "doc1" || rows[0][nameCol] != "tag | one" {
		t.Fatalf("scoped SQL rows = %#v, err = %v", rows, err)
	}
	t.Logf("%s scoped SQL and aliases: %#v", kind, rows)
	rows, err = query("SELECT doc_id FROM " + table + " WHERE doc_id = 'doc2' OR doc_id = 'doc3'")
	if err != nil || len(rows) != 0 {
		t.Fatal("hidden or neighboring dataset", rows, err)
	}
	rows, err = query("SELECT doc_id FROM " + table + " WHERE doc_id = 'absent'")
	if err != nil || len(rows) != 0 {
		t.Fatal("zero results", rows, err)
	}
	if rows, err = query("SELECT nonexistent_column FROM " + table); err == nil || len(rows) != 0 {
		t.Fatal("backend error", rows, err)
	}
	if rows, err = query("SELECT doc_id FROM multirag_other"); err == nil || len(rows) != 0 {
		t.Fatal("wrong table", rows, err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err = db.RunSQL(ctx, table, "SELECT doc_id FROM "+table, kbs, "json"); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancellation: %v", err)
	}
	reader := nlp.NewRetrievalService(db)
	vectors, err := reader.FetchChunkVectors(t.Context(), []string{"c1", "c2", "n1", "missing"}, []string{" batch6beae, "}, kbs, 2)
	if err != nil || len(vectors) != 4 || vectors["c1"][0] != 0.25 || vectors["c1"][1] != 0.75 {
		t.Fatalf("vectors %#v %v", vectors, err)
	}
	for _, id := range []string{"c2", "n1", "missing"} {
		if vec := vectors[id]; len(vec) != 2 || vec[0] != 0 || vec[1] != 0 {
			t.Fatalf("unexpected vector %s=%v", id, vec)
		}
	}
	meta, err := db.Search(t.Context(), &types.SearchRequest{IndexNames: []string{"multirag_doc_meta_batch6beae"}, KbIDs: kbs, SelectFields: []string{"id", "kb_id", "meta_fields"}, OrderBy: new(types.OrderByExpr).Asc("id"), Offset: 1, Limit: 1, IncludeUnavailable: true})
	if err != nil || meta == nil || len(meta.Chunks) != 1 || meta.Total != 2 || meta.Chunks[0]["id"] != "doc2" {
		t.Fatalf("metadata page %#v %v", meta, err)
	}
	fields, ok := meta.Chunks[0]["meta_fields"].(map[string]interface{})
	if !ok || fields["name"] != "doc2" {
		t.Fatalf("metadata fields %#v", meta.Chunks)
	}
	t.Logf("%s zero matches, backend error, cancellation, vectors %#v, metadata %#v", kind, vectors, meta)
}
