//go:build integration

package nlp

import (
	"database/sql"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
	"multirag/internal/engine/serenedb"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/server/config"
	"multirag/internal/testsupport/scratch"
	"multirag/internal/tokenizer"
)

func TestSereneDBRetrievalAndParentBinding(t *testing.T) {
	dsn := os.Getenv("SERENEDB_TEST_DSN")
	if dsn == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("requires a dedicated SERENEDB_TEST_DSN")
		}
		t.Skip("requires a dedicated SERENEDB_TEST_DSN")
	}
	t.Setenv("SERENEDB_DSN", dsn)
	if !tokenizer.IsInitialized() {
		if err := tokenizer.Init(&tokenizer.PoolConfig{MinSize: 1, MaxSize: 2}); err != nil {
			t.Fatal(err)
		}
		t.Cleanup(tokenizer.Close)
	}
	if err := InitQueryBuilder(""); err != nil {
		t.Fatal(err)
	}
	tenant := strings.ReplaceAll(uuid.NewString(), "-", "")
	table := "multirag_" + tenant
	reader, err := sql.Open("postgres", dsn)
	if err != nil {
		t.Fatal(err)
	}
	defer reader.Close()
	defer func() {
		if _, err := reader.Exec("DROP TABLE IF EXISTS " + table); err != nil {
			t.Error(err)
		}
	}()
	idx, err := serenedb.NewEngine(config.SereneDBConfig{})
	if err != nil {
		t.Fatal(err)
	}
	defer idx.Close()
	ctx := t.Context()
	sqlDB := scratch.New(t).DB
	if err := sqlDB.AutoMigrate(&entity.Knowledgebase{}, &entity.Document{}); err != nil {
		t.Fatal(err)
	}
	active := "1"
	for _, row := range []any{
		&entity.Knowledgebase{ID: "kb", Name: "papers", CreatedBy: tenant, TenantID: tenant, Status: &active, ParserConfig: entity.JSONMap{}},
		&entity.Document{ID: "doc", KbID: "kb", CreatedBy: tenant, Status: &active, ParserConfig: entity.JSONMap{}},
	} {
		if err := sqlDB.Create(row).Error; err != nil {
			t.Fatal(err)
		}
	}
	if err := idx.CreateChunkStore(ctx, table, "kb", 4, ""); err != nil {
		t.Fatal(err)
	}
	vec := []float64{1, 0, 0, 0}
	terms, err := tokenizer.Tokenize("orange")
	if err != nil || terms == "" {
		t.Fatal("tokenization failed", err)
	}
	rows := []map[string]any{
		{"id": "child", "mom_id": "parent", "doc_id": "doc", "available_int": 1, "content_ltks": terms, "content_with_weight": "orange", "q_4_vec": vec},
		{"id": "parent", "doc_id": "doc", "available_int": 0, "content_ltks": terms, "content_with_weight": "上下文", "q_4_vec": vec},
		{"id": "compiled", "doc_id": "doc", "available_int": 1, "content_ltks": terms, "compile_kwd": "wiki", "q_4_vec": vec},
	}
	if _, err := idx.InsertChunks(ctx, rows, table, "kb"); err != nil {
		t.Fatal(err)
	}
	if _, err := idx.InsertChunks(ctx, []map[string]any{{"id": "neighbor", "doc_id": "doc", "available_int": 1, "content_ltks": terms, "q_4_vec": vec}}, table, "other"); err != nil {
		t.Fatal(err)
	}
	svc := NewRetrievalService(idx).WithDB(sqlDB)
	model := models.NewEmbeddingModel(&retrievalEmbeddingDriver{vectors: [][]float64{vec}}, nil, nil)
	req := &RetrievalRequest{TenantIDs: []string{tenant}, KbIDs: []string{"kb"}, DocIDs: []string{"doc"}, Page: 1, PageSize: 10, Question: "orange", EmbeddingModel: model}
	var selected []map[string]any
	for _, mode := range []SourceMode{SourceSparse, SourceDense, SourceHybrid} {
		req.SourceMode = mode
		deadline := time.Now().Add(4 * time.Second)
		for {
			got, err := svc.Retrieval(ctx, req)
			if err != nil {
				t.Fatal(mode, err)
			}
			if len(got.Chunks) != 0 {
				if len(got.Chunks) != 1 || got.Chunks[0]["chunk_id"] != "child" {
					t.Fatal(mode, got.Chunks)
				}
				selected = got.Chunks
				break
			}
			if time.Now().After(deadline) {
				raw, e := svc.Search(ctx, &RetrievalSearchRequest{TenantIDs: req.TenantIDs, KbIDs: req.KbIDs, DocIDs: req.DocIDs, Question: req.Question, SourceMode: mode, EmbeddingModel: model})
				q, k := GetQueryBuilder().Question(req.Question, "", .3)
				t.Fatal("index did not converge", mode, "total", got.Total, "raw", raw, e, "matcher", q, k, "terms", terms)
			}
			time.Sleep(50 * time.Millisecond)
		}
	}
	selected[0]["similarity"] = .6
	selected[0]["term_similarity"] = .2
	selected[0]["vector_similarity"] = .9
	expand := func(want int) {
		t.Helper()
		got, err := RetrievalByChildrenChecked(ctx, selected, req.TenantIDs, idx)
		if err != nil || len(got) != want {
			t.Fatal(got, err)
		}
		if want > 0 && (got[0]["chunk_id"] != "parent" || got[0]["content_with_weight"] != "上下文" || got[0]["term_similarity"] != .2 || got[0]["vector_similarity"] != .9) {
			t.Fatal(got)
		}
	}
	expand(1)
	for _, p := range []string{"compiled", "neighbor"} {
		if value, err := idx.GetSourceParent(ctx, table, "kb", "doc", "child", p); err != nil || value != nil {
			t.Fatal(value, err)
		}
	}
	if err := idx.UpdateChunks(ctx, map[string]any{"doc_id": "doc"}, map[string]any{"available_int": 0}, table, "kb"); err != nil {
		t.Fatal(err)
	}
	expand(0)
	if err := idx.UpdateChunks(ctx, map[string]any{"doc_id": "doc"}, map[string]any{"available_int": 1}, table, "kb"); err != nil {
		t.Fatal(err)
	}
	expand(1)
	if err := sqlDB.Delete(&entity.Document{}, "id=?", "doc").Error; err != nil {
		t.Fatal(err)
	}
	got, err := svc.Retrieval(ctx, req)
	if err != nil || len(got.Chunks) != 0 {
		t.Fatal(got, err)
	}
	if n, err := idx.DeleteChunks(ctx, map[string]any{"id": "child"}, table, "kb"); err != nil || n != 1 {
		t.Fatal(n, err)
	}
	expand(0)
}
