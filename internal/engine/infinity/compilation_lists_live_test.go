package infinity

import (
	"bytes"
	"context"
	"slices"
	"strings"
	"testing"

	"github.com/google/uuid"
	infinity "github.com/infiniflow/infinity-go-sdk"
	"multirag/internal/engine/types"
	"multirag/internal/testsupport"
)

func TestCompilationListsInfinityScratch(t *testing.T) {
	cfg, path := infinityScratchConfig(t)
	cfg.MappingFileName = "infinity_mapping.json"
	j := testsupport.NewCase(t)
	ctx := t.Context()
	t.Chdir("../../..")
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
	db, release, err := reader.client.checkoutDatabase(ctx, "independent compilation reader")
	if err != nil {
		t.Fatal(err)
	}
	defer release()
	base := "multirag_" + strings.ReplaceAll(uuid.NewString(), "-", "")[:16]
	vector := []float32{1, 0, 0, 0, 0, 0, 0, 0}
	members := []string{"A", "O'Reilly", "中 文", `"quoted"`, "a_b%", "A"}
	for _, dataset := range []string{"new", "old", "ordinary"} {
		name := buildChunkTableName(base, dataset)
		j.Event("reserve-infinity-table", map[string]any{"endpoint": cfg.URI, "database": cfg.DBName, "table": name, "config_file": path})
		if exists, err := reader.ChunkStoreExists(ctx, base, dataset); err != nil || exists {
			t.Fatal(err, exists)
		}
		t.Cleanup(func() {
			ctx := context.WithoutCancel(ctx)
			if err := engine.DropChunkStore(ctx, base, dataset); err != nil {
				t.Error(err)
			}
			exists, err := reader.ChunkStoreExists(ctx, base, dataset)
			j.Event("cleanup-infinity-table", map[string]any{"table": name, "absent": !exists && err == nil})
			if exists || err != nil {
				t.Error("failed cleanup", err)
			}
		})
		if dataset == "new" {
			if err := engine.CreateChunkStore(ctx, base, dataset, 8, "naive"); err != nil {
				t.Fatal(err)
			}
		} else {
			var defs infinity.TableSchema
			for _, field := range []string{"id", "kb_id", "doc_id", "parent_kwd", "img_id"} {
				defs = append(defs, &infinity.ColumnDefinition{Name: field, DataType: "varchar", Default: ""})
			}
			if dataset == "old" {
				defs = append(defs, &infinity.ColumnDefinition{Name: "source_doc_ids", DataType: "varchar", Default: ""})
			}
			defs = append(defs, &infinity.ColumnDefinition{Name: "available_int", DataType: "integer", Default: 1}, &infinity.ColumnDefinition{Name: "q_8_vec", DataType: "vector,8,float"})
			if _, err := db.CreateTable(name, defs, infinity.ConflictTypeError); err != nil {
				t.Fatal(err)
			}
		}
		row := map[string]any{"id": dataset, "kb_id": dataset, "doc_id": "doc", "q_8_vec": vector, "img_id": nil, "parent_kwd": "root"}
		if dataset != "ordinary" {
			row["source_doc_ids"] = members
		}
		if _, err := engine.InsertChunks(ctx, []map[string]any{row}, base, dataset); err != nil {
			t.Fatal(dataset, err)
		}
		if dataset == "ordinary" {
			if _, err := engine.DeleteChunks(ctx, map[string]any{"source_doc_ids": "A"}, base, dataset); err == nil {
				t.Fatal("missing condition was ignored")
			}
			if item, err := reader.GetChunk(ctx, base, dataset, []string{dataset}); err != nil || item == nil {
				t.Fatal("lost legacy row", err)
			}
			continue
		}
		g, err := reader.GetChunk(ctx, base, dataset, []string{dataset})
		if err != nil || g == nil {
			t.Fatal(dataset, err)
		}
		got := g.(map[string]any)
		ids, ok := got["source_doc_ids"].([]string)
		if !ok || !slices.Equal(ids, members) || got["parent_kwd"] != "root" {
			t.Fatalf("%s typed row %#v", dataset, got)
		}
		row["id"] = dataset + "aa"
		row["source_doc_ids"] = []any{"AA", "aXb1"}
		if _, err := engine.InsertChunks(ctx, []map[string]any{row}, base, dataset); err != nil {
			t.Fatal(err)
		}
	}
	both, err := reader.Search(ctx, &types.SearchRequest{IndexNames: []string{base}, KbIDs: []string{"new"}, SelectFields: []string{"id", "source_doc_ids"}, Limit: 10})
	if err != nil || len(both.Chunks) != 2 {
		t.Fatalf("read both %#v %v", both, err)
	}
	for _, row := range both.Chunks {
		expected := members
		if row["id"] == "newaa" {
			expected = []string{"AA", "aXb1"}
		}
		if got, ok := row["source_doc_ids"].([]string); !ok || !slices.Equal(got, expected) {
			t.Fatalf("misaligned row %#v", row)
		}
	}
	for _, member := range members {
		req := &types.SearchRequest{IndexNames: []string{base}, KbIDs: []string{"new", "old"}, SelectFields: []string{"id", "kb_id", "source_doc_ids"}, Filter: map[string]any{"source_doc_ids": member}, Limit: 10}
		result, err := reader.Search(ctx, req)
		if err != nil || result.Total != 2 || len(result.Chunks) != 2 {
			t.Fatalf("filter %q: %#v %v", member, result, err)
		}
		for _, row := range result.Chunks {
			ids, ok := row["source_doc_ids"].([]string)
			if !ok || !slices.Equal(ids, members) || row["id"] != row["kb_id"] {
				t.Fatalf("wrong row %#v", row)
			}
		}
	}
	t.Run("navigation", func(t *testing.T) {
		for _, spec := range [][4]string{
			{"cluster", "dataset_nav", "nav_cluster", "root"},
			{"sibling", "dataset_nav", "nav_cluster", "root-1"},
			{"other", "dataset_nav-extra", "nav_cluster", "root"},
			{"child", "dataset_nav", "nav_doc", "O'Reilly"},
		} {
			row := map[string]any{"id": spec[0], "compile_kwd": spec[1], "type_kwd": spec[2], "parent_kwd": spec[3],
				"doc_id": "doc", "kb_id": "new", "q_8_vec": vector, "source_doc_ids": []string{"a"}, "tag_kwd": []any{"leaf"}}
			if _, err := engine.InsertChunks(ctx, []map[string]any{row}, base, "new"); err != nil {
				t.Fatal(err)
			}
		}
		lookup := func(datasets []string, filter map[string]any, expected ...string) {
			t.Helper()
			rows, err := reader.Search(ctx, &types.SearchRequest{IndexNames: []string{base}, KbIDs: datasets, Filter: filter, SelectFields: []string{"id"}, Limit: 10, IncludeUnavailable: true})
			if err != nil || int(rows.Total) != len(expected) {
				t.Fatalf("lookup %v: %#v %v", filter, rows, err)
			}
			var keys []string
			for _, row := range rows.Chunks {
				keys = append(keys, row["id"].(string))
			}
			slices.Sort(keys)
			if !slices.Equal(keys, expected) {
				t.Fatalf("lookup %v: got %v want %v", filter, keys, expected)
			}
		}
		listing := map[string]any{"doc_id": "doc", "must_not": map[string]any{"exists": "compile_kwd"}}
		lookup([]string{"old", "new"}, listing, "new", "newaa", "old", "oldaa")
		lookup([]string{"new", "old"}, listing, "new", "newaa", "old", "oldaa")
		if listing["must_not"] == nil {
			t.Fatal("mutated caller's filter")
		}
		graph := map[string]any{"id": "aggregate", "kb_id": "new", "doc_id": "doc", "compile_kwd": "list", "scope_kwd": "dataset", "q_8_vec": vector, "source_doc_ids": []string{"A"}}
		if _, err := engine.InsertChunks(ctx, []map[string]any{graph}, base, "new"); err != nil {
			t.Fatal(err)
		}
		for _, datasets := range [][]string{{"old", "new"}, {"new", "old"}} {
			lookup(datasets, map[string]any{"scope_kwd": []string{"dataset"}, "source_doc_ids": "A"}, "aggregate")
			lookup(datasets, map[string]any{"scope_kwd": "doc", "source_doc_ids": "AA"}, "newaa", "oldaa")
			lookup(datasets, map[string]any{"scope_kwd": "doc", "doc_id": "other"})
			lookup(datasets, listing, "new", "newaa", "old", "oldaa")
			selected := []string{"id", "scope_kwd"}
			r, err := reader.Search(ctx, &types.SearchRequest{IndexNames: []string{base}, KbIDs: datasets, Filter: map[string]any{"id": []string{"old", "new", "aggregate"}}, SelectFields: selected, Limit: 10, IncludeUnavailable: true})
			if err != nil || r.Total != 3 || len(r.Chunks) != 3 || selected[1] != "scope_kwd" {
				t.Fatalf("scope projection: %#v %v", r, err)
			}
			for _, item := range r.Chunks {
				want := "doc"
				if item["id"] == "aggregate" {
					want = "dataset"
				}
				if item["scope_kwd"] != want {
					t.Fatalf("lost scope: %#v", item)
				}
			}
		}
		if count, err := engine.DeleteChunks(ctx, map[string]any{"scope_kwd": "dataset", "id": "aggregate"}, base, "new"); err != nil || count != 1 {
			t.Fatalf("remove aggregate: %d %v", count, err)
		}
		graph["id"], graph["kb_id"] = "old", "old"
		if _, err := engine.InsertChunks(ctx, []map[string]any{graph}, base, "old"); err == nil || !strings.Contains(err.Error(), "scope_kwd") {
			t.Fatalf("ambiguous write: %v", err)
		}
		lookup([]string{"old"}, map[string]any{"scope_kwd": "doc", "id": "old"}, "old")
		scope := map[string]any{"compile_kwd": "dataset_nav", "type_kwd": []string{"nav_cluster"}, "parent_kwd": "root"}
		lookup([]string{"new"}, scope, "cluster")
		lookup([]string{"new"}, map[string]any{"compile_kwd": []string{"dataset_nav"}, "type_kwd": "nav_doc", "parent_kwd": []string{"O'Reilly"}}, "child")
		if err := engine.UpdateChunks(ctx, scope, map[string]any{"source_doc_ids": []string{}, "tag_kwd": []string{}, "q_8_vec": []float32{}}, base, "new"); err != nil {
			t.Fatal(err)
		}
		row, err := reader.GetChunk(ctx, base, "cluster", []string{"new"})
		if err != nil || row == nil {
			t.Fatal(err)
		}
		item := row.(map[string]any)
		if item["compile_kwd"] != "dataset_nav" || item["tag_kwd"] != "" || len(item["source_doc_ids"].([]string)) != 0 {
			t.Fatalf("incorrect navigation readback %#v", item)
		}
		if deleted, err := engine.DeleteChunks(ctx, scope, base, "new"); err != nil || deleted != 1 {
			t.Fatal(deleted, err)
		}
		lookup([]string{"new"}, map[string]any{"compile_kwd": "dataset_nav"}, "child", "sibling")
		if deleted, err := engine.DeleteChunks(ctx, map[string]any{"id": []string{"child", "sibling", "other"}}, base, "new"); err != nil || deleted != 3 {
			t.Fatal(deleted, err)
		}
	})
	for _, dataset := range []string{"new", "old"} {
		if err := engine.UpdateChunks(ctx, map[string]any{"source_doc_ids": []string{"missing", "A"}}, map[string]any{"source_doc_ids": []string{}, "img_id": nil}, base, dataset); err != nil {
			t.Fatal(err)
		}
		if count, err := engine.DeleteChunks(ctx, map[string]any{"source_doc_ids": "AA"}, base, dataset); err != nil || count != 1 {
			t.Fatal(dataset, count, err)
		}
		table, err := db.GetTable(buildChunkTableName(base, dataset))
		if err != nil {
			t.Fatal(err)
		}
		result, err := table.Output([]string{"id", "source_doc_ids", "parent_kwd"}).ToResult()
		if err != nil {
			t.Fatal(err)
		}
		data := result.(*infinity.QueryResult).Data
		values := data["source_doc_ids"]
		empty := len(values) == 1 && values[0] == ""
		if dataset == "new" && len(values) == 1 {
			raw, ok := values[0].([]byte)
			empty = ok && bytes.Equal(raw, []byte{2, 0, 0, 0, '[', ']'})
		}
		if len(data["id"]) != 1 || data["id"][0] != dataset || data["parent_kwd"][0] != "root" || !empty {
			t.Fatalf("SDK readback %s %#v", dataset, data)
		}
	}
}
