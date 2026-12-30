//go:build integration

package serenedb

import (
	"context"
	"errors"
	"fmt"
	"math"
	"os"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"multirag/internal/engine/types"
	"multirag/internal/server/config"
)

func liveEngine(t *testing.T) *Engine {
	t.Helper()
	dsn := os.Getenv("SERENEDB_TEST_DSN")
	if dsn == "" {
		if os.Getenv("REQUIRE_SERVICES") == "1" {
			t.Fatal("requires a dedicated SERENEDB_TEST_DSN")
		}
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
		if op == "add" && !slices.Equal(read("a")["tag_kwd"].([]string), []string{"a", "b", "new"}) {
			t.Fatal("list_append did not execute exactly once")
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

func TestSereneDBMetadata(t *testing.T) {
	e := liveEngine(t)
	ctx := t.Context()
	tenant := fmt.Sprintf("meta_%x", time.Now().UnixNano())
	table := buildMetadataTableName(tenant)
	t.Cleanup(func() {
		if err := e.DropMetadataStore(context.Background(), tenant); err != nil {
			t.Error(err)
		}
		if ok, err := e.MetadataStoreExists(context.Background(), tenant); err != nil || ok {
			t.Error("metadata cleanup", err)
		}
	})
	var data []map[string]any
	for i := range 1007 {
		data = append(data, map[string]any{"id": fmt.Sprintf("d%d", i), "kb_id": "k", "meta_fields": map[string]any{"old": i}})
	}
	if _, err := e.InsertMetadata(ctx, data, tenant); err != nil {
		t.Fatal(err)
	}
	if err := e.UpdateMetadata(ctx, "d0", "k", map[string]any{"dot.name": "中文"}, tenant); err != nil {
		t.Fatal(err)
	}
	if err := e.UpdateMetadata(ctx, "d0", "wrong", map[string]any{"extra": 1}, tenant); err == nil {
		t.Fatal("cross scope metadata replacement")
	}
	var group sync.WaitGroup
	for i := range 4 {
		group.Go(func() {
			if err := e.PatchMetadata(ctx, "d0", "k", map[string]any{fmt.Sprintf("field%d", i): i}, nil, tenant); err != nil {
				t.Error(err)
			}
		})
	}
	group.Wait()
	rows, err := e.queryMaps(ctx, "SELECT meta_fields FROM "+table+" WHERE id='d0'")
	if err != nil || len(rows) != 1 {
		t.Fatal(err)
	}
	fields, ok := rows[0]["meta_fields"].(map[string]any)
	if !ok || len(fields) != 5 || fields["dot.name"] != "中文" || fields["old"] != nil {
		t.Fatal("concurrent readback", fields)
	}
	req := &types.SearchRequest{IndexNames: []string{table}, KbIDs: []string{"k"}, Limit: 999}
	ids := map[string]bool{}
	err = e.ScanMetadata(ctx, req, func(batch []map[string]any) error {
		for _, doc := range batch {
			ids[doc["id"].(string)] = true
		}
		return nil
	})
	if err != nil || len(ids) != 1007 {
		t.Fatal(err, len(ids))
	}
	if err := e.DeleteMetadataKeys(ctx, "d0", "k", []string{"dot.name", "field0", "field1", "field2", "field3"}, tenant); err != nil {
		t.Fatal(err)
	}
	if err := e.PatchMetadata(ctx, "new", "k", map[string]any{"literal": "中文"}, nil, tenant); err != nil {
		t.Fatal(err)
	}
	if n, err := e.DeleteMetadata(ctx, map[string]any{"kb_id": "k", "id": []string{"d0", "new"}}, tenant); err != nil || n != 1 {
		t.Fatal(n, err)
	}
	c, cancel := context.WithCancel(ctx)
	defer cancel()
	err = e.ScanMetadata(c, req, func(batch []map[string]any) error { cancel(); return c.Err() })
	if !errors.Is(err, context.Canceled) {
		t.Fatal("cancellation lost", err)
	}
}

func TestSereneDBSearch(t *testing.T) {
	ctx := t.Context()
	e := liveEngine(t)
	table := liveTable(t, e)
	other := liveTable(t, e)
	unit := []float64{1, 0, 0, 0}
	data := []map[string]any{
		{"id": "a", "content_ltks": "alpha alpha", "content_with_weight": "alpha <script>测试", "q_4_vec": unit},
		{"id": "b", "content_ltks": "beta", "q_4_vec": []float64{0, 1, 0, 0}},
		{"id": "c", "content_ltks": "gamma", "q_4_vec": []float64{-1, 0, 0, 0}, "pagerank_fea": 99},
		{"id": "d", "content_ltks": "alpha"},
		{"id": "e", "content_ltks": "alpha", "q_4_vec": unit, "available_int": 0},
		{"id": "g", "content_ltks": "alpha", "q_4_vec": unit, "compile_kwd": "wiki"},
		{"id": "r", "content_ltks": "alpha", "q_4_vec": unit, "removed_kwd": "Y"},
	}
	for _, row := range data {
		row["doc_id"] = "doc"
		row["tag_kwd"] = []string{"a", "b"}
	}
	if _, err := e.InsertChunks(ctx, data, table, "k"); err != nil {
		t.Fatal(err)
	}
	if _, err := e.InsertChunks(ctx, []map[string]any{{"id": "f", "content_ltks": "alpha", "q_4_vec": unit}}, table, "other"); err != nil {
		t.Fatal(err)
	}
	if _, err := e.InsertChunks(ctx, []map[string]any{{"id": "z", "content_ltks": "zeta", "q_4_vec": unit}}, other, "adjacent"); err != nil {
		t.Fatal(err)
	}
	req := &types.SearchRequest{IndexNames: []string{table, other}, KbIDs: []string{"k"}, OrderBy: new(types.OrderByExpr).Asc("id"), Limit: 2, Offset: 2}
	if _, err := e.InsertChunks(ctx, []map[string]any{{"id": "misplaced", "content_ltks": "alpha"}}, other, "k"); err != nil {
		t.Fatal(err)
	}
	if _, err := e.Search(ctx, req); err == nil {
		t.Fatal("accepted two tenants for one dataset")
	}
	req.KbIDs = []string{"k", "adjacent"}
	query := func(exprs ...any) *types.SearchResult {
		t.Helper()
		req.MatchExprs = exprs
		result, err := e.Search(ctx, req)
		if err != nil {
			t.Fatal(err)
		}
		return result
	}
	r := query()
	if r.Total != 5 || !slices.Equal(e.GetDocIDs(r.Chunks), []string{"c", "d"}) {
		t.Fatalf("page %+v", r)
	}
	req.Offset, req.Limit = 0, 10
	req.IndexNames, req.KbIDs = []string{table}, []string{"k"}
	r = query()
	if r.Total != 4 || e.GetAggregation(r.Chunks, "tag_kwd")[0]["count"] != 4 || e.GetHighlight(r.Chunks, []string{"测试"}, "content_with_weight")["a"] != "alpha &lt;script&gt;<em>测试</em>" {
		t.Fatal(r)
	}
	req.Filter = map[string]any{"available_int": 0}
	if query().Total != 0 {
		t.Fatal("default admitted disabled")
	}
	req.IncludeUnavailable = true
	if !slices.Equal(e.GetDocIDs(query().Chunks), []string{"e"}) {
		t.Fatal("management")
	}
	req.Filter = nil
	req.IncludeUnavailable = false
	text := &types.MatchTextExpr{MatchingText: "alpha^2", TopN: 20}
	dense := &types.MatchDenseExpr{VectorColumnName: "q_4_vec", EmbeddingData: unit, DistanceType: "cosine", TopN: 20}
	fusion := &types.FusionExpr{Method: "weighted_sum", FusionParams: map[string]any{"weights": "0.3,0.7"}}
	for until := time.Now().Add(12 * time.Second); time.Now().Before(until); time.Sleep(100 * time.Millisecond) {
		if query(text).Total == 2 && query(dense).Total == 3 {
			break
		}
	}
	if r := query(dense); !slices.Equal(e.GetDocIDs(r.Chunks), []string{"a", "b", "c"}) {
		t.Fatal("unbounded vector", r)
	}
	dense.ExtraOptions = map[string]any{"similarity": 0}
	if r := query(dense); !slices.Equal(e.GetDocIDs(r.Chunks), []string{"a", "b"}) {
		t.Fatal("zero threshold", r)
	}
	dense.ExtraOptions["similarity"] = 0.1
	if r := query(dense); !slices.Equal(e.GetDocIDs(r.Chunks), []string{"a"}) {
		t.Fatal("threshold", r)
	}
	req.SelectFields = []string{"id", "doc_id"}
	r = query(text, dense, fusion)
	if !slices.Equal(e.GetDocIDs(r.Chunks), []string{"a", "d"}) || r.Chunks[0]["q_4_vec"] == nil || r.Chunks[0]["_score"] == nil {
		t.Fatal("fusion", r)
	}
	if err := e.UpdateChunks(ctx, map[string]any{"id": "a"}, map[string]any{"available_int": 0}, table, "k"); err != nil {
		t.Fatal(err)
	}
	if n, err := e.DeleteChunks(ctx, map[string]any{"id": "d"}, table, "k"); err != nil || n != 1 {
		t.Fatal(n, err)
	}
	if r := query(text, dense, fusion); r.Total != 0 {
		t.Fatal("stale ANN", r)
	}
}

func TestSereneDBSkillsPublication(t *testing.T) {
	e := liveEngine(t)
	ctx := t.Context()
	store := e.Skills()
	name := fmt.Sprintf("skill_tenant_%d", time.Now().UnixNano())
	defer func() {
		if err := store.DropTable(ctx, name); err != nil {
			t.Error(err)
		}
	}()
	if err := store.CreateDataset(ctx, "multirag_target", "skill", 4, ""); err == nil {
		t.Fatal("accepted a document table as a skill index")
	}
	if err := store.CreateDataset(ctx, name, "skill", 4, ""); err != nil {
		t.Fatal(err)
	}
	row := map[string]any{"skill_id": "ID", "name": "技能", "_search_text": "Orange 松鼠", "q_4_vec": []float64{1, 0, 0, 0}}
	if err := store.IndexDocument(ctx, name, "id", row); err != nil {
		t.Fatal(err)
	}
	if err := store.IndexDocument(ctx, name, "id", row); err != nil {
		t.Fatal(err)
	}
	if err := store.IndexDocument(ctx, name, "oversized", map[string]any{"_search_text": strings.Repeat("界", 3<<20), "q_4_vec": []float64{1, 0, 0, 0}}); err == nil {
		t.Fatal("accepted oversized content")
	}
	text := &types.MatchTextExpr{MatchingText: "松鼠", TopN: 10}
	dense := &types.MatchDenseExpr{VectorColumnName: "q_4_vec", DistanceType: "cosine", EmbeddingData: []float64{1, 0, 0, 0}, TopN: 10}
	fusion := &types.FusionExpr{Method: "weighted_sum", FusionParams: map[string]any{"weights": "0.5,0.5"}}
	for _, exprs := range [][]any{nil, {text}, {dense}, {text, dense, fusion}} {
		got, err := store.Search(ctx, &types.SearchRequest{IndexNames: []string{name}, MatchExprs: exprs, Limit: 10})
		if err != nil || got.Total != 1 || got.Chunks[0]["name"] != "技能" {
			t.Fatal(got, err)
		}
		if len(exprs) > 0 && got.Chunks[0]["_score"].(float64) <= 0 {
			t.Fatal(got)
		}
	}
	before, err := store.resolve(ctx, name)
	if err != nil {
		t.Fatal(err)
	}
	failure := errors.New("index verification failed")
	nextRow := map[string]any{"skill_id": "next", "name": "v2", "_search_text": "Research", "q_3_vec": []float64{0, 0, 1}}
	build := func(staged *SkillStore) error {
		if err := staged.IndexDocument(ctx, name, "id", nextRow); err != nil {
			return err
		}
		if _, err := staged.TableExists(ctx, name+"_other"); err == nil {
			t.Fatal("staging escaped its skill space")
		}
		return nil
	}
	err = store.Replace(ctx, name, 3, func(staged *SkillStore) error {
		if err := build(staged); err != nil {
			return err
		}
		return failure
	})
	if !errors.Is(err, failure) {
		t.Fatal(err)
	}
	if got, err := store.resolve(ctx, name); err != nil || got != before {
		t.Fatal(got, err)
	}
	if err := store.Replace(ctx, name, 3, build); err != nil {
		t.Fatal(err)
	}
	if exists, err := e.tableExists(ctx, before.relation); err != nil || exists {
		t.Fatal(exists, err)
	}
	if got, err := store.Search(ctx, &types.SearchRequest{IndexNames: []string{name}}); err != nil || got.Total != 1 || got.Chunks[0]["name"] != "v2" {
		t.Fatal(got, err)
	}
	if err := store.DeleteDocument(ctx, name, "id"); err != nil {
		t.Fatal(err)
	}
	if got, err := store.Search(ctx, &types.SearchRequest{IndexNames: []string{name}}); err != nil || got.Total != 0 {
		t.Fatal(got, err)
	}
	if err := store.DropTable(ctx, name); err != nil {
		t.Fatal(err)
	}
	if ok, err := store.TableExists(ctx, name); err != nil || ok {
		t.Fatal(ok, err)
	}
}

func TestSereneDBTenantDatasetAssociations(t *testing.T) {
	e := liveEngine(t)
	first, second := liveTable(t, e), liveTable(t, e)
	ctx := t.Context()
	for _, p := range [][3]string{{first, "a", "one"}, {first, "b", "two"}, {first, "c", "foreign"}, {second, "a", "misplaced"}, {second, "c", "three"}} {
		if _, err := e.InsertChunks(ctx, []map[string]any{{"id": p[2], "q_4_vec": []float64{1, 0, 0, 0}}}, p[0], p[1]); err != nil {
			t.Fatal(err)
		}
	}
	req := &types.SearchRequest{IndexNames: []string{first, first, second}, KbIDs: []string{"a", "b", "c"}, Limit: 10, SelectFields: []string{"id", "q_4_vec"}}
	got, err := e.Search(ctx, req)
	if err != nil || got.Total != 3 || strings.Join(e.GetDocIDs(got.Chunks), ",") != "one,three,two" {
		t.Fatal(got, err)
	}
	req.IndexNames = []string{first, second}
	if _, err := e.Search(ctx, req); err == nil {
		t.Fatal("accepted ambiguous scope")
	}
	req.KbIDs = []string{"a", "a"}
	if _, err := e.Search(ctx, req); err == nil {
		t.Fatal("accepted conflicting owners")
	}
}
