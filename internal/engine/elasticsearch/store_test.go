package elasticsearch

import (
	"context"
	"crypto/rand"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"math"
	"net"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	es "github.com/elastic/go-elasticsearch/v8"
	"multirag/internal/engine/types"
	"multirag/internal/testsupport"
)

func testEngine(t *testing.T, handler http.HandlerFunc) *Engine {
	t.Helper()
	journal := testsupport.NewCase(t)
	var listener net.Listener
	var address string
	for attempt := 0; attempt < 30; attempt++ {
		var value [2]byte
		if _, err := rand.Read(value[:]); err != nil {
			t.Fatal(err)
		}
		address = fmt.Sprintf("127.0.0.1:%d", 30000+int(binary.BigEndian.Uint16(value[:]))%20000)
		journal.Event("reserve-ES-listener", map[string]any{"address": address})
		var err error
		listener, err = net.Listen("tcp", address)
		if err == nil {
			break
		}
		journal.Event("ES-listener-bind-failed", map[string]any{"address": address})
	}
	if listener == nil {
		t.Fatal("owned ES listener unavailable")
	}
	srv := &httptest.Server{Listener: listener, Config: &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Elastic-Product", "Elasticsearch")
		handler(w, r)
	})}}
	srv.Start()
	t.Cleanup(func() {
		srv.Close()
		connection, err := net.DialTimeout("tcp", address, 200*time.Millisecond)
		if err == nil {
			connection.Close()
			t.Error("owned ES listener survived cleanup")
			return
		}
		journal.Event("ES-listener-cleaned", map[string]any{"address": address})
	})
	client, err := es.NewClient(es.Config{Addresses: []string{srv.URL}, DisableRetry: true})
	if err != nil {
		t.Fatal(err)
	}
	return &Engine{client: client}
}
func TestChunkWritesKeepTypedIDAndDatasetScope(t *testing.T) {
	var bodies []map[string]interface{}
	e := testEngine(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method == "HEAD" {
			w.WriteHeader(200)
			return
		}
		if r.URL.Path != "/multirag_tenant/_update_by_query" || r.URL.Query().Get("refresh") != "true" {
			t.Error(r.URL)
		}
		var body map[string]interface{}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
		bodies = append(bodies, body)
		fmt.Fprint(w, `{"updated":1,"version_conflicts":0,"failures":[]}`)
	})
	condition := map[string]interface{}{"id": []string{"chunk-a", "chunk-b"}, "must_not": map[string]interface{}{"exists": "compile_kwd"}}
	value := map[string]interface{}{"available_int": 0, "source_doc_ids": []string{"doc-a"}}
	if err := e.UpdateChunks(t.Context(), condition, value, "multirag_tenant", "kb-a"); err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(bodies[0])
	for _, part := range []string{`"kb_id":"kb-a"`, `"id":["chunk-a","chunk-b"]`, `"must_not"`, `"fields":{"available_int":0,"source_doc_ids":["doc-a"]}`} {
		if !strings.Contains(string(raw), part) {
			t.Fatalf("missing %s: %s", part, raw)
		}
	}
	if !reflect.DeepEqual(value, map[string]interface{}{"available_int": 0, "source_doc_ids": []string{"doc-a"}}) {
		t.Fatal("caller value mutated")
	}
	for _, bad := range []interface{}{nil, []string{}, []byte("chunk"), struct{}{}, math.NaN()} {
		if err := e.UpdateChunks(t.Context(), map[string]interface{}{"id": bad}, value, "multirag_tenant", "kb-a"); err == nil {
			t.Fatalf("accepted %T", bad)
		}
	}
	if len(bodies) != 1 {
		t.Fatal("invalid update made a request")
	}
}
func TestSearchAndGetChunkConsumeFiltersAndSelectFields(t *testing.T) {
	e := testEngine(t, func(w http.ResponseWriter, r *http.Request) {
		var body map[string]interface{}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
		raw, _ := json.Marshal(body)
		for _, part := range []string{`"kb_id":["kb-a"]`, `"id":"parent"`, `"_source":["content_with_weight"]`} {
			if !strings.Contains(string(raw), part) {
				t.Errorf("missing %s: %s", part, raw)
			}
		}
		fmt.Fprint(w, `{"hits":{"total":{"value":1},"hits":[{"_id":"physical","_source":{"id":"parent","content_with_weight":"only parent"}}]}}`)
	})
	req := &types.SearchRequest{IndexNames: []string{"multirag_tenant"}, KbIDs: []string{"kb-a"}, Filter: map[string]interface{}{"id": "parent"}, SelectFields: []string{"content_with_weight"}}
	if result, err := e.Search(t.Context(), req); err != nil || len(result.Chunks) != 1 {
		t.Fatal(result, err)
	}
}
func TestBulkStableIdentityAndPartialFailure(t *testing.T) {
	var identities []string
	e := testEngine(t, func(w http.ResponseWriter, r *http.Request) {
		decoder := json.NewDecoder(r.Body)
		var action, doc map[string]interface{}
		if err := decoder.Decode(&action); err != nil {
			t.Error(err)
		}
		if err := decoder.Decode(&doc); err != nil {
			t.Error(err)
		}
		identities = append(identities, action["index"].(map[string]interface{})["_id"].(string))
		fmt.Fprint(w, `{"errors":true,"items":[{"index":{"status":400,"error":{"type":"mapper_parsing_exception"}}}]}`)
	})
	for _, kb := range []string{"kb-a", "kb-a", "kb-b"} {
		failed, err := e.InsertChunks(t.Context(), []map[string]interface{}{{"id": "same", "kb_id": kb}}, "multirag_tenant", kb)
		if err == nil || !reflect.DeepEqual(failed, []string{"same"}) {
			t.Fatal(failed, err)
		}
	}
	if identities[0] != identities[1] || identities[0] == identities[2] {
		t.Fatal("unstable or cross-KB identity", identities)
	}
	if _, err := e.InsertChunks(t.Context(), []map[string]interface{}{{"id": "same", "kb_id": "kb-b"}}, "multirag_tenant", "kb-a"); err == nil {
		t.Fatal("foreign KB insert accepted")
	}
	if len(identities) != 3 {
		t.Fatal("foreign insert issued request")
	}
}
func TestQueryWritesAndMissingStoreDoNotHideErrors(t *testing.T) {
	for _, reply := range []string{`{"deleted":2,"failures":[{"reason":"disk full"}]}`, `{"deleted":2,"version_conflicts":1}`, `{"deleted":2,"timed_out":true}`, `{}`} {
		e := testEngine(t, func(w http.ResponseWriter, r *http.Request) {
			if r.Method == "HEAD" {
				w.WriteHeader(200)
				return
			}
			fmt.Fprint(w, reply)
		})
		if _, err := e.DeleteChunks(context.Background(), map[string]interface{}{"id": []string{"a"}}, "multirag_tenant", "kb"); err == nil {
			t.Fatal("partial failure accepted", reply)
		}
	}
	e := testEngine(t, func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(403) })
	if _, err := e.DeleteChunks(t.Context(), map[string]interface{}{}, "multirag_tenant", "kb"); err == nil {
		t.Fatal("forbidden became missing index")
	}
	for _, condition := range []map[string]interface{}{{"id": []string{}}, {"x": struct{}{}}, {"must_not": map[string]interface{}{"unsupported": "x"}}} {
		if _, err := e.DeleteMetadata(t.Context(), condition, "tenant"); err == nil {
			t.Fatal("invalid condition accepted")
		}
	}
}

func TestMetadataKeepsPythonPhysicalIdentityAndRejectsDuplicates(t *testing.T) {
	for _, duplicate := range []bool{false, true} {
		t.Run(fmt.Sprint(duplicate), func(t *testing.T) {
			checks, writes := 0, 0
			e := testEngine(t, func(w http.ResponseWriter, r *http.Request) {
				// The service owns provisioning. The engine must not issue a HEAD or create.
				if r.Method == http.MethodHead && r.URL.Path == "/multirag_doc_meta_tenant" {
					checks++
					w.WriteHeader(http.StatusOK)
					return
				}
				if strings.HasSuffix(r.URL.Path, "/_search") {
					hits := `{"_id":"python-physical-id","_source":{"id":"O'Brien","kb_id":"kb-a"}}`
					if duplicate {
						fmt.Fprintf(w, `{"hits":{"total":{"value":2},"hits":[%s,%s]}}`, hits, hits)
					} else {
						fmt.Fprintf(w, `{"hits":{"total":{"value":1},"hits":[%s]}}`, hits)
					}
					return
				}
				writes++
				if !strings.HasSuffix(r.URL.Path, "/_update/python-physical-id") {
					t.Error("legacy row would be duplicated", r.URL.Path)
				}
				var body map[string]interface{}
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Error(err)
				}
				params := body["script"].(map[string]interface{})["params"].(map[string]interface{})
				if params["id"] != "O'Brien" || params["kb"] != "kb-a" {
					t.Error("literal identity changed", params)
				}
				fmt.Fprint(w, `{"result":"updated"}`)
			})
			err := e.UpdateMetadata(t.Context(), "O'Brien", "kb-a", map[string]interface{}{"zero": 0}, "tenant")
			if checks != 0 {
				t.Fatal("metadata store check", checks, err)
			}
			if duplicate {
				if err == nil || writes != 0 {
					t.Fatal("duplicate metadata mutated", writes, err)
				}
			} else if err != nil || writes != 1 {
				t.Fatal(writes, err)
			}
		})
	}
}

func TestNumericAndEmptyScopedUpdates(t *testing.T) {
	var calls atomic.Int32
	e := testEngine(t, func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if !strings.HasSuffix(r.URL.Path, "/_update_by_query") || r.URL.Query().Get("refresh") != "true" {
			t.Errorf("unexpected request %v", r.URL)
		}
		var data struct {
			Query  json.RawMessage `json:"query"`
			Script struct {
				Source string `json:"source"`
				Params struct {
					Fields map[string]json.Number `json:"fields"`
				} `json:"params"`
			} `json:"script"`
		}
		if err := json.NewDecoder(r.Body).Decode(&data); err != nil {
			t.Error(err)
		}
		want := map[string]json.Number{"a": "0", "b": "-1", "c": "300", "d": "999", "e": "9007199254740993", "f": "0.5", "g": "0.75"}
		if !reflect.DeepEqual(data.Script.Params.Fields, want) || data.Script.Source == "" || !strings.Contains(string(data.Query), `"kb_id":"kb-a"`) || !strings.Contains(string(data.Query), `"status_int":0`) {
			t.Errorf("unexpected body: %+v %s", data, data.Query)
		}
		fmt.Fprint(w, `{"updated":1}`)
	})
	condition := map[string]any{"status_int": 0}
	fields := map[string]any{"a": 0, "b": int8(-1), "c": int16(300), "d": int32(999), "e": int64(9007199254740993), "f": float32(.5), "g": float64(.75)}
	if err := e.UpdateChunks(t.Context(), condition, fields, "multirag_tenant", "kb-a"); err != nil {
		t.Fatal(err)
	}
	for _, bad := range []map[string]any{nil, {}, {"remove": map[string]any{}}, {"add": map[string]any{}}, {"id": "other"}, {"kb_id": "other"}, {"value": math.Inf(1)}, {"value": make(chan string)}} {
		if err := e.UpdateChunks(t.Context(), condition, bad, "multirag_tenant", "kb-a"); err == nil {
			t.Errorf("invalid update accepted: %v", bad)
		}
	}
	if calls.Load() != 1 {
		t.Fatalf("invalid updates issued requests: %d", calls.Load())
	}
}

func TestBulkReasonsCountAllFailuresWithoutLeakingSources(t *testing.T) {
	docs := []map[string]any{{"id": "kept", "kb_id": "kb-a"}}
	items := []any{map[string]any{"index": map[string]any{"status": 201}}}
	var want []string
	for i := 0; i < 7; i++ {
		id := fmt.Sprintf("bad-%d", i)
		docs = append(docs, map[string]any{"id": id, "kb_id": "kb-a"})
		items = append(items, map[string]any{"index": map[string]any{"status": 400, "error": map[string]any{"type": "mapper_parsing_exception", "reason": "sensitive document text"}}})
		want = append(want, id)
	}
	e := testEngine(t, func(w http.ResponseWriter, r *http.Request) {
		if err := json.NewEncoder(w).Encode(map[string]any{"errors": true, "items": items}); err != nil {
			t.Error(err)
		}
	})
	failed, err := e.InsertChunks(t.Context(), docs, "multirag_tenant", "kb-a")
	if !reflect.DeepEqual(failed, want) || err == nil || !strings.Contains(err.Error(), "7 documents") || strings.Count(err.Error(), "mapper_parsing_exception") != 5 || strings.Contains(err.Error(), "sensitive") {
		t.Fatal(failed, err)
	}
}

func TestIngestionRefreshIsScopedAndDoesNotChangeOrdinaryWrites(t *testing.T) {
	var calls atomic.Int32
	e := testEngine(t, func(w http.ResponseWriter, r *http.Request) {
		switch n := calls.Add(1); n {
		case 1, 2, 4:
			want := "wait_for"
			if n == 2 {
				want = ""
				if r.URL.Query().Has("refresh") {
					t.Error("ingestion unexpectedly requested a refresh")
				}
			}
			if r.URL.Path != "/_bulk" || r.URL.Query().Get("refresh") != want {
				t.Errorf("bulk %d: %s", n, r.URL)
			}
			var operation map[string]map[string]string
			if err := json.NewDecoder(r.Body).Decode(&operation); err != nil || operation["index"]["_index"] != "multirag_owner" {
				t.Error("incorrect bulk index", err)
			}
			if n == 4 && operation["index"]["_id"] != "physical-id" {
				t.Error("lost original physical ID")
			}
			fmt.Fprint(w, `{"errors":false,"items":[{"index":{"status":201}}]}`)
		case 3:
			if r.Method != http.MethodPost || r.URL.Path != "/multirag_owner/_refresh" {
				t.Error("incorrect refresh", r.Method, r.URL)
			}
			fmt.Fprint(w, `{"_shards":{"total":2,"successful":1,"failed":0}}`)
		default:
			t.Error("unexpected request", n)
		}
	})
	ctx := t.Context()
	rows := []map[string]any{{"id": "chunk", "kb_id": "kb"}}
	if failed, err := e.InsertChunks(ctx, rows, "multirag_owner", "kb"); err != nil || len(failed) > 0 {
		t.Fatal(err, failed)
	}
	if failed, err := e.InsertChunksNoRefresh(ctx, rows, "multirag_owner", "kb"); err != nil || len(failed) > 0 {
		t.Fatal(err, failed)
	}
	if err := e.RefreshChunks(ctx, "multirag_owner"); err != nil {
		t.Fatal(err)
	}
	rows[0]["_id"] = "physical-id"
	if err := e.RestoreChunkHistory(ctx, rows, "multirag_owner", "kb"); err != nil {
		t.Fatal(err)
	}
	for _, base := range []string{"", "multirag_*", "a,b", "owner/_all", "_all", "memory_owner"} {
		if err := e.RefreshChunks(ctx, base); err == nil {
			t.Fatal("invalid refresh index", base)
		}
	}
	for _, dataset := range []string{"", "other"} {
		if _, err := e.InsertChunksNoRefresh(ctx, rows, "multirag_owner", dataset); err == nil {
			t.Fatal("invalid scope accepted", dataset)
		}
	}
	if _, err := e.InsertChunksNoRefresh(ctx, rows, "memory_owner", "kb"); err == nil {
		t.Fatal("memory messages cannot use the chunk writer")
	}
	if calls.Load() != 4 {
		t.Fatalf("request count %d", calls.Load())
	}
}

func TestIngestionRefreshRejectsUnconfirmedShards(t *testing.T) {
	for _, tc := range []struct {
		name, reply string
		status      int
	}{
		{"http failure", `{"error":"private-source"}`, 503},
		{"malformed", `{"_shards":`, 200},
		{"no counters", `{}`, 200},
		{"error despite counters", `{"error":"private-source","_shards":{"total":2,"successful":2,"failed":0}}`, 200},
		{"unreported errors", `{"_shards":{"total":1,"successful":1}}`, 200},
		{"nothing searchable", `{"_shards":{"total":1,"successful":0,"failed":0}}`, 200},
		{"invalid counts", `{"_shards":{"total":1,"successful":2,"failed":0}}`, 200},
		{"failed shard", `{"_shards":{"total":2,"successful":1,"failed":1,"failures":[{"reason":"private-source"}]}}`, 200},
		{"inconsistent failures", `{"_shards":{"total":2,"successful":2,"failed":0,"failures":[{}]}}`, 200},
	} {
		t.Run(tc.name, func(t *testing.T) {
			e := testEngine(t, func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(tc.status)
				fmt.Fprint(w, tc.reply)
			})
			if err := e.RefreshChunks(t.Context(), "multirag_owner"); err == nil || strings.Contains(err.Error(), "private-source") {
				t.Fatal(err)
			}
		})
	}
}
