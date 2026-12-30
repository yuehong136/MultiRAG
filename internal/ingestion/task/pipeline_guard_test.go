package task

import (
	"context"
	"errors"
	"math"
	"reflect"
	"testing"
	"time"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/ingestion/pipeline"
	"multirag/internal/ingestion/task/indexdoc"
	"multirag/internal/storage"
)

func TestRunDataflowInvalidOutputNeverIndexes(t *testing.T) {
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow", 0, 0).WithChunkCounter(&stubChunkCounter{}).WithGetEmbeddingModelFunc(func(string, string) (*models.EmbeddingModel, error) {
		return nil, errors.New("unavailable encoder")
	}).WithInsertChunksFunc(func(context.Context, []map[string]any, string, string) ([]string, error) {
		t.Fatal("invalid payload reached index")
		return nil, nil
	})
	for _, rows := range [][]map[string]any{
		{{"text": []any{"bad"}}},
		{{"text": "a", "q_2_vec": []float64{0, 1}}, {"text": "b"}},
		{{"text": "a", "q_2_vec": []float64{0}}},
		{{"text": "a", "q_2_vec": []float64{0, math.Inf(1)}}},
		{{"text": "a", "q_2_vec": []float64{0, 1}, "img_id": "other-user-filename"}},
		{{"text": "a", "q_2_vec": []float64{0, 1}, "image": "!!!"}},
	} {
		if err := svc.processOutput(t.Context(), time.Now(), map[string]any{"chunks": rows}); err == nil {
			t.Fatal("invalid payload accepted")
		}
	}
}

func TestRunDataflowImagesAndPositions(t *testing.T) {
	mem := storage.NewMemoryStorage()
	factory := storage.GetStorageFactory()
	old := factory.GetStorage()
	factory.SetStorage(mem)
	defer factory.SetStorage(old)
	first, second := common.ChunkID("doc-1", "a"), common.ChunkID("doc-1", "b")
	if err := mem.Put(t.Context(), "kb-1", first, []byte("first")); err != nil {
		t.Fatal(err)
	}
	// Grouped parser rows use absolute pages. Legacy flat rows start at zero.
	rows := []map[string]any{
		{"text": "a", "q_2_vec": []float64{0, 1}, "image": "Zmlyc3Q=", "positions": []any{[]any{1., 1., 2., 3., 4.}}},
		{"text": "b", "q_2_vec": []float64{0, 1}, "image": "data:image/png;base64,c2Vjb25k", "positions": []float64{0, 1, 2, 3, 4}},
	}
	failed := true
	calls := 0
	svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow", 0, 0).WithChunkCounter(&stubChunkCounter{}).WithInsertChunksFunc(func(_ context.Context, chunks []map[string]any, _, _ string) ([]string, error) {
		calls++
		if chunks[0]["image"] != nil || chunks[1]["img_id"] != "kb-1-"+second || !reflect.DeepEqual(chunks[0]["position_int"], [][]int{{1, 1, 2, 3, 4}}) || !reflect.DeepEqual(chunks[1]["position_int"], [][]int{{1, 1, 2, 3, 4}}) {
			t.Fatal("image or position normalization", chunks)
		}
		if failed {
			return []string{second}, nil
		}
		return nil, nil
	})
	run := func() error { return svc.processOutput(t.Context(), time.Now(), map[string]any{"chunks": rows}) }
	if run() == nil || mem.ObjExist(t.Context(), "kb-1", second) || !mem.ObjExist(t.Context(), "kb-1", first) {
		t.Fatal("partial insert rollback")
	}
	failed = false
	if err := run(); err != nil {
		t.Fatal(err)
	}
	if got, err := mem.Get(t.Context(), "kb-1", second); err != nil || string(got) != "second" {
		t.Fatal(err)
	}
	rows[0]["image"] = "c2Vjb25k"
	if err := run(); err == nil || calls != 2 {
		t.Fatal("overwrote existing image", err)
	}
	if got, err := mem.Get(t.Context(), "kb-1", first); err != nil || string(got) != "first" {
		t.Fatal(err)
	}
}

func TestDataflowBuiltInMetadataPrecedence(t *testing.T) {
	tc := makeTaskCtx()
	tc.Doc.ParserConfig = entity.JSONMap{"enable_metadata": true, "built_in_metadata": []any{map[string]any{"key": "file_name"}, map[string]any{"name": "update_time"}, map[string]any{"key": "unknown"}}}
	m := &stubDocService{metaData: map[string]any{"file_name": "stale", "author": "saved"}}
	svc := mustNewPipelineExecutor(t, tc, "flow", 0, 0).WithDocService(m)
	if err := svc.updateDocumentMetadata(tc.Doc.ID, map[string]any{"file_name": "inferred", "author": "generated"}); err != nil {
		t.Fatal(err)
	}
	if m.metaData["file_name"] != *tc.Doc.Name || m.metaData["update_time"] == nil || m.metaData["unknown"] != nil || m.metaData["author"] != "saved" {
		t.Fatal(m.metaData)
	}
	tc.Doc.ParserConfig["enable_metadata"] = false
	if len(applyBuiltInMetadata(&tc.Doc)) != 0 {
		t.Fatal("disabled metadata")
	}
}

func TestDataflowTerminalIgnoresDisconnectedNode(t *testing.T) {
	ids, err := pipeline.TerminalComponentIDs([]byte(`{"components":{"file":{"obj":{"component_name":"File"},"downstream":["parse"]},"parse":{},"detached":{}}}`))
	if err != nil || len(ids) != 1 || ids[0] != "parse" {
		t.Fatal(ids, err)
	}
}

func TestDataflowFillsOnlyMissingVectors(t *testing.T) {
	for _, conflict := range []bool{false, true} {
		driver := &stubDriver{}
		counter := &stubChunkCounter{}
		var indexed []map[string]any
		svc := mustNewPipelineExecutor(t, makeTaskCtx(), "flow", 0, 0).
			WithGetEmbeddingModelFunc(func(string, string) (*models.EmbeddingModel, error) {
				return makeTestEmbeddingModel(driver, 100), nil
			}).
			WithChunkCounter(counter).
			WithDocService(&stubDocService{}).
			WithInsertChunksFunc(func(_ context.Context, rows []map[string]any, _, _ string) ([]string, error) {
				indexed = rows
				return nil, nil
			})
		existing := map[string]any{"text": "done", "q_2_vec": []float64{1, 0}}
		if conflict {
			existing = map[string]any{"text": "done", "q_3_vec": []float64{1, 0, 0}}
		}
		err := svc.processOutput(t.Context(), time.Now(), map[string]any{
			indexdoc.EmbeddingTokenConsumptionKey: 7,
			"chunks":                              []map[string]any{{"text": "first"}, existing, {"text": "last"}},
		})
		if !reflect.DeepEqual(driver.capturedTexts, []string{"first", "last"}) {
			t.Fatalf("encoder inputs %v", driver.capturedTexts)
		}
		if conflict {
			if err == nil || indexed != nil || counter.lastChunkNum != 0 {
				t.Fatalf("dimension mismatch reached persistence: %v, %v, %+v", err, indexed, counter)
			}
			continue
		}
		if err != nil || len(indexed) != 3 || counter.lastChunkNum != 3 || counter.lastTokenNum != 16 {
			t.Fatalf("mixed vector write: %v, %v, %+v", err, indexed, counter)
		}
		for i, want := range [][]float64{{0, 0.1}, {1, 0}, {1, 0.1}} {
			if !reflect.DeepEqual(indexed[i]["q_2_vec"], want) {
				t.Fatalf("vector %d: %v", i, indexed[i])
			}
		}
	}
}
