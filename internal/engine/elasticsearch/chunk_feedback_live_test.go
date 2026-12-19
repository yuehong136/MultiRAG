package elasticsearch

import (
	"context"
	"testing"

	"github.com/elastic/go-elasticsearch/v8/esapi"

	"multirag/internal/testsupport/scratch"
)

func TestChunkFeedbackSharedIndex(t *testing.T) {
	f := scratch.New(t)
	t.Chdir("../../..")
	ctx := t.Context()
	store, err := NewEngine(&f.Config.Elasticsearch)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { store.Close() })
	reader, err := NewEngine(&f.Config.Elasticsearch)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { reader.Close() })
	index := "multirag_" + f.Prefix
	f.Journal.Event("reserve-feedback-index", map[string]any{"index": index})
	if exists, err := reader.indexExists(ctx, index); err != nil || exists {
		t.Fatal("scratch index unavailable", exists, err)
	}
	t.Cleanup(func() {
		check := context.WithoutCancel(ctx)
		if err := store.dropIndex(check, index); err != nil {
			t.Error(err)
		}
		exists, err := reader.indexExists(check, index)
		f.Journal.Event("cleanup-feedback-index", map[string]any{"index": index, "absent": !exists && err == nil})
		if err != nil || exists {
			t.Error("feedback index survived cleanup", exists, err)
		}
	})
	if err := store.CreateChunkStore(ctx, index, "a", 2, "naive"); err != nil {
		t.Fatal(err)
	}
	for _, dataset := range []string{"a", "b"} {
		docs := []map[string]any{{"id": "same", "kb_id": dataset, "available_int": 1, "pagerank_fea": 1.0}}
		if _, err := store.InsertChunks(ctx, docs, index, dataset); err != nil {
			t.Fatal(err)
		}
	}
	// Verify persisted values by physical ID with an independent real-time reader.
	check := func(physicalID, dataset, publicID string, want any) {
		t.Helper()
		res, err := (esapi.GetRequest{Index: index, DocumentID: physicalID}).Do(ctx, reader.client)
		if err != nil {
			t.Fatal(err)
		}
		var hit struct {
			Source map[string]any `json:"_source"`
		}
		if err := responseJSON(res, &hit); err != nil {
			t.Fatal(err)
		}
		got, exists := hit.Source["pagerank_fea"]
		if hit.Source["kb_id"] != dataset || hit.Source["id"] != publicID || exists != (want != nil) || got != want {
			t.Fatalf("dataset=%s id=%s, got %+v, want pagerank=%v", dataset, publicID, hit.Source, want)
		}
	}
	adjust := func(id, dataset string, delta float64) {
		t.Helper()
		if err := store.AdjustChunkPagerank(ctx, index, id, dataset, delta, 0, 100); err != nil {
			t.Fatal(err)
		}
	}
	adjust("same", "a", 0.5)
	check(storedID("a", "same"), "a", "same", 1.5)
	adjust("same", "a", 110)
	check(storedID("a", "same"), "a", "same", 100.0)
	adjust("same", "a", -110)
	check(storedID("a", "same"), "a", "same", nil)
	if err := store.AdjustChunkPagerank(ctx, index, "same", "missing", 1, 0, 100); err == nil {
		t.Fatal("missing dataset accepted")
	}
	check(storedID("b", "same"), "b", "same", 1.0)

	// The Python writer keeps the public ID as both _id and _source.id.
	rows := []map[string]any{{"_id": "python", "id": "python", "kb_id": "b", "available_int": 1}}
	if err := store.RestoreChunkHistory(ctx, rows, index, "b"); err != nil {
		t.Fatal(err)
	}
	adjust("python", "b", 1)
	check("python", "b", "python", 1.0)
	if err := store.AdjustChunkPagerank(ctx, index, "python", "a", 1, 0, 100); err == nil {
		t.Fatal("foreign chunk accepted")
	}
	check("python", "b", "python", 1.0)
}
