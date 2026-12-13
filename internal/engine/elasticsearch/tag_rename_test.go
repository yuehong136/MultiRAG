package elasticsearch

import (
	"context"
	"multirag/internal/testsupport/scratch"
	"reflect"
	"testing"
)

func TestRenameTagInSharedIndex(t *testing.T) {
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
	base := "multirag_" + f.Prefix
	f.Journal.Event("reserve-tag-index", map[string]any{"index": base, "datasets": []string{"a", "b"}})
	if exists, err := reader.indexExists(ctx, base); err != nil || exists {
		t.Fatal(exists, err)
	}
	t.Cleanup(func() {
		check := context.WithoutCancel(ctx)
		if err := store.dropIndex(check, base); err != nil {
			t.Error(err)
		}
		exists, err := reader.indexExists(check, base)
		f.Journal.Event("cleanup-tag-index", map[string]any{"index": base, "absent": !exists && err == nil})
		if err != nil || exists {
			t.Error(exists, err)
		}
	})
	if err := store.CreateChunkStore(ctx, base, "a", 2, "naive"); err != nil {
		t.Fatal(err)
	}
	for _, kb := range []string{"a", "b"} {
		if _, err := store.InsertChunks(ctx, []map[string]any{{"id": "one", "kb_id": kb, "tag_kwd": []string{"old", "keep"}, "available_int": 1}, {"id": "two", "kb_id": kb, "tag_kwd": []string{"old", "new"}, "available_int": 1}}, base, kb); err != nil {
			t.Fatal(err)
		}
	}
	if err := store.UpdateChunks(ctx, map[string]any{"tag_kwd": "old", "kb_id": "a"}, map[string]any{"remove": map[string]any{"tag_kwd": "old"}, "add": map[string]any{"tag_kwd": "new"}}, base, "a"); err != nil {
		t.Fatal(err)
	}
	for _, sample := range []struct {
		kb, id string
		tags   []any
	}{{"a", "one", []any{"keep", "new"}}, {"a", "two", []any{"new"}}, {"b", "one", []any{"old", "keep"}}} {
		row, err := reader.GetChunk(ctx, base, sample.id, []string{sample.kb})
		data, ok := row.(map[string]any)
		if err != nil || !ok || !reflect.DeepEqual(data["tag_kwd"], sample.tags) || data["add"] != nil {
			t.Fatal(sample, row, err)
		}
	}
}
