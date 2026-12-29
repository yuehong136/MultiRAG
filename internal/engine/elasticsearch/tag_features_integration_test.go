//go:build integration

package elasticsearch

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"reflect"
	"strings"
	"testing"
	"time"

	serverconfig "multirag/internal/server/config"
	"multirag/internal/testsupport"
)

// Run with a disposable ES 8 instance. Read through an independent HTTP client
// so neither result decoding nor a stale client-side view can mask a bad write.
func TestTagFeatureStorageAndScopedUpdateLive(t *testing.T) {
	endpoint := os.Getenv("MULTIRAG_GO_PATCH_TEST_ES")
	u, err := url.Parse(endpoint)
	if err != nil || u.Scheme != "http" || u.Hostname() != "127.0.0.1" || u.Port() == "" || u.Path != "" || u.User != nil || u.RawQuery != "" {
		t.Fatal("isolated loopback Elasticsearch required")
	}
	engine, err := NewEngine(serverconfig.ElasticsearchConfig{Hosts: endpoint})
	if err != nil {
		t.Fatal(err)
	}
	journal := testsupport.NewCase(t)
	var suffix [12]byte
	if _, err = rand.Read(suffix[:]); err != nil {
		t.Fatal(err)
	}
	index := fmt.Sprintf("multirag_test_tags_%x", suffix)
	ctx := t.Context()
	journal.Event("reserve-ES-index", map[string]any{"index": index})
	if exists, err := engine.indexExists(ctx, index); err != nil || exists {
		t.Fatal(exists, err)
	}
	if err := engine.CreateChunkStore(ctx, index, "kb", 4, ""); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		cleanup, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		if err := engine.dropIndex(cleanup, index); err != nil {
			t.Error(err)
		}
		if exists, err := engine.indexExists(cleanup, index); err != nil || exists {
			t.Error(exists, err)
			return
		}
		journal.Event("ES-index-absent", map[string]any{"index": index})
	})
	client := &http.Client{Timeout: 10 * time.Second}
	defer client.CloseIdleConnections()
	read := func(path string, status int) map[string]any {
		t.Helper()
		resp, err := client.Get(endpoint + "/" + index + "/" + path)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		if resp.StatusCode != status {
			t.Fatalf("%s: expected %d, got %d", path, status, resp.StatusCode)
		}
		var value map[string]any
		decoder := json.NewDecoder(resp.Body)
		decoder.UseNumber()
		if err := decoder.Decode(&value); err != nil {
			t.Fatal(err)
		}
		return value
	}
	mapping := read("_mapping", 200)[index].(map[string]any)["mappings"].(map[string]any)["properties"].(map[string]any)
	if mapping["tag_feas"].(map[string]any)["type"] != "rank_features" {
		t.Fatal(mapping["tag_feas"])
	}
	chunks := []map[string]any{
		{"kb_id": "kb", "id": "same", "status_int": 0, "tag_feas": map[string]int{"science": 2}, "pagerank_fea": 1},
		{"kb_id": "kb", "id": "ignored", "status_int": 1},
		{"kb_id": "kb", "id": "bad", "status_int": 0, "tag_feas": "sensitive source"},
	}
	failed, err := engine.InsertChunks(ctx, chunks, index, "kb")
	if err == nil || !reflect.DeepEqual(failed, []string{"bad"}) || !strings.Contains(err.Error(), "parsing_exception") || strings.Contains(err.Error(), "sensitive source") {
		t.Fatal(failed, err)
	}
	if failed, err = engine.InsertChunks(ctx, []map[string]any{{"kb_id": "other", "id": "same", "status_int": 0}}, index, "other"); err != nil || len(failed) > 0 {
		t.Fatal(failed, err)
	}
	read("_doc/"+storedID("kb", "bad"), 404)
	cond := map[string]any{"status_int": 0}
	if err := engine.UpdateChunks(ctx, cond, map[string]any{"counter_int": 0, "ratio_flt": 0.125, "sequence_long": int64(9007199254740993)}, index, "kb"); err != nil {
		t.Fatal(err)
	}
	if err := engine.UpdateChunks(ctx, cond, map[string]any{"remove": "pagerank_fea"}, index, "kb"); err != nil {
		t.Fatal(err)
	}
	if err := engine.UpdateChunks(ctx, cond, map[string]any{}, index, "kb"); err == nil {
		t.Fatal("empty update accepted")
	}
	source := func(kb, id string) map[string]any {
		return read("_doc/"+storedID(kb, id), 200)["_source"].(map[string]any)
	}
	row := source("kb", "same")
	if row["tag_feas"].(map[string]any)["science"] != json.Number("2") || row["counter_int"] != json.Number("0") || row["ratio_flt"] != json.Number("0.125") || row["sequence_long"] != json.Number("9007199254740993") {
		t.Fatal(row)
	}
	if _, found := row["pagerank_fea"]; found {
		t.Fatal(row)
	}
	for _, other := range []map[string]any{source("kb", "ignored"), source("other", "same")} {
		if _, found := other["counter_int"]; found {
			t.Fatal("scope leaked", other)
		}
	}
}
