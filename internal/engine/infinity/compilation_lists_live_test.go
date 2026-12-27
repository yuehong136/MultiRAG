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
