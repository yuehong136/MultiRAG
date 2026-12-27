package elasticsearch

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/elastic/go-elasticsearch/v8/esapi"

	"multirag/internal/testsupport/scratch"
)

// An independent search, unlike a real-time GET, only sees refreshed writes.
func TestMemoryStatusVisibleToSearch(t *testing.T) {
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
	index := "memory_" + f.Prefix
	f.Journal.Event("reserve-memory-status-index", map[string]any{"index": index})
	if exists, err := reader.indexExists(ctx, index); err != nil || exists {
		t.Fatal("scratch index unavailable", exists, err)
	}
	t.Cleanup(func() {
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 15*time.Second)
		defer cancel()
		if err := store.dropIndex(cleanup, index); err != nil {
			t.Error(err)
		}
		exists, err := reader.indexExists(cleanup, index)
		f.Journal.Event("cleanup-memory-status-index", map[string]any{"index": index, "absent": !exists && err == nil})
		if err != nil || exists {
			t.Error("memory index survived cleanup", exists, err)
		}
	})
	seed := strings.NewReader(`{"memory_id":"bank","message_id":7,"status_int":1}`)
	r, err := (esapi.IndexRequest{Index: index, DocumentID: "bank_7", Body: seed, Refresh: "true"}).Do(ctx, store.client)
	if err != nil {
		t.Fatal(err)
	}
	if err := responseJSON(r, &struct{}{}); err != nil {
		t.Fatal(err)
	}
	check := func(status int, forgotten string) {
		t.Helper()
		result, err := (esapi.SearchRequest{Index: []string{index}, Body: strings.NewReader(`{"query":{"ids":{"values":["bank_7"]}}}`)}).Do(ctx, reader.client)
		if err != nil {
			t.Fatal(err)
		}
		var response struct {
			Hits struct {
				Hits []struct {
					Source struct {
						Status    *int   `json:"status_int"`
						Forgotten string `json:"forget_at"`
					} `json:"_source"`
				} `json:"hits"`
			} `json:"hits"`
		}
		if err := responseJSON(result, &response); err != nil {
			t.Fatal(err)
		}
		hits := response.Hits.Hits
		if len(hits) != 1 || hits[0].Source.Status == nil || *hits[0].Source.Status != status || hits[0].Source.Forgotten != forgotten {
			t.Fatalf("expected searchable status %d, forget time %q: %+v", status, forgotten, hits)
		}
	}
	check(1, "")
	for _, status := range []int{0, 1} {
		if err := store.UpdateChunks(ctx, map[string]any{"id": "bank_7"}, map[string]any{"status": status}, index, "bank"); err != nil {
			t.Fatal(err)
		}
		check(status, "")
	}
	at := time.Date(2026, 10, 17, 13, 45, 0, 0, time.UTC)
	for _, when := range []time.Time{at, at.Add(time.Hour)} {
		if ok, err := store.ForgetMemoryMessage(ctx, f.Prefix, "bank", 7, when); err != nil || !ok {
			t.Fatal("forget", ok, err)
		}
		check(1, at.Format(time.DateTime))
	}
}
