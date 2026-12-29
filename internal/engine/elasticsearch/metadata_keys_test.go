package elasticsearch

import (
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"

	"multirag/internal/engine/types"
)

func TestMetadataCreateFirstWriters(t *testing.T) {
	var checks, creates atomic.Int32
	e := testEngine(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/multirag_doc_meta_tenant" {
			t.Error(r.URL)
		}
		switch r.Method {
		case http.MethodHead:
			// Both writers observe the absent index. The loser must verify it afterwards.
			if checks.Add(1) <= 2 {
				w.WriteHeader(http.StatusNotFound)
			}
		case http.MethodPut:
			var body struct {
				Mappings struct {
					Dynamic    string
					Properties map[string]struct {
						Type    string
						Dynamic bool
					}
				}
			}
			err := json.NewDecoder(r.Body).Decode(&body)
			fields := body.Mappings.Properties
			if err != nil || body.Mappings.Dynamic != "runtime" || fields["id"].Type != "keyword" || fields["kb_id"].Type != "keyword" || !fields["meta_fields"].Dynamic || fields["meta_fields"].Type != "object" {
				t.Error(err, body)
			}
			if creates.Add(1) == 1 {
				fmt.Fprint(w, `{"acknowledged":true}`)
				return
			}
			w.WriteHeader(http.StatusBadRequest)
			fmt.Fprint(w, `{"error":{"type":"resource_already_exists_exception","index":"multirag_doc_meta_tenant"}}`)
		default:
			t.Error(r.Method)
		}
	})
	results := make(chan error, 2)
	for range 2 {
		go func() { results <- e.CreateMetadataStore(t.Context(), "tenant") }()
	}
	for range 2 {
		if err := <-results; err != nil {
			t.Error(err)
		}
	}
	if err := e.CreateMetadataStore(t.Context(), "tenant"); err != nil || checks.Load() != 4 || creates.Load() != 2 {
		t.Fatal(err, checks.Load(), creates.Load())
	}
}

func TestMetadataCreateRejectsOtherFailures(t *testing.T) {
	for _, tc := range []struct {
		name, response  string
		status, recheck int
	}{
		{"wrong-index", `{"error":{"type":"resource_already_exists_exception","index":"multirag_doc_meta_other"}}`, 400, 0},
		{"wrong-type", `{"error":{"type":"mapper_parsing_exception","index":"multirag_doc_meta_tenant"}}`, 400, 0},
		{"still-absent", `{"error":{"type":"resource_already_exists_exception","index":"multirag_doc_meta_tenant"}}`, 400, 404},
		{"unavailable", `{"error":{"type":"resource_already_exists_exception","index":"multirag_doc_meta_tenant"}}`, 400, 503},
		{"backend", `{"error":{"type":"unavailable"}}`, 503, 0},
		{"unacknowledged", `{"acknowledged":false}`, 200, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var checks atomic.Int32
			e := testEngine(t, func(w http.ResponseWriter, r *http.Request) {
				if r.Method == http.MethodHead {
					if checks.Add(1) > 1 && tc.recheck != 0 {
						w.WriteHeader(tc.recheck)
					} else {
						w.WriteHeader(http.StatusNotFound)
					}
					return
				}
				w.WriteHeader(tc.status)
				fmt.Fprint(w, tc.response)
			})
			want := int32(1)
			if tc.recheck != 0 {
				want++
			}
			if err := e.CreateMetadataStore(t.Context(), "tenant"); err == nil || checks.Load() != want {
				t.Fatal(err, checks.Load())
			}
		})
	}
}

func TestMetadataCreateRejectsUnavailableMapping(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("MULTIRAG_CONF_DIR", dir)
	e := testEngine(t, func(w http.ResponseWriter, r *http.Request) {
		t.Error("invalid mapping reached Elasticsearch", r.URL)
	})
	const file = "missing-test-doc-meta-mapping.json"
	for _, source := range []string{"", "{", `{"settings":{}}`} {
		if source != "" {
			if err := os.WriteFile(filepath.Join(dir, file), []byte(source), 0600); err != nil {
				t.Fatal(err)
			}
		}
		if err := e.createIndex(t.Context(), "multirag_doc_meta_tenant", file); err == nil {
			t.Fatal("invalid mapping accepted", source)
		}
	}
}

func TestMetadataKeyDeletionKeepsPhysicalIDAndLiteralKeys(t *testing.T) {
	calls := 0
	e := testEngine(t, func(w http.ResponseWriter, r *http.Request) {
		calls++
		var body map[string]interface{}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Fatal(err)
		}
		switch r.URL.Path {
		case "/multirag_doc_meta_tenant/_search":
			raw, _ := json.Marshal(body)
			if !strings.Contains(string(raw), `"id":"doc"`) || !strings.Contains(string(raw), `"kb_id":"kb"`) {
				t.Fatal("unscoped identity query", body)
			}
			fmt.Fprint(w, `{"hits":{"total":{"value":1},"hits":[{"_id":"python-physical","_source":{"id":"doc","kb_id":"kb"}}]}}`)
		case "/multirag_doc_meta_tenant/_update/python-physical":
			if r.URL.Query().Get("refresh") != "wait_for" {
				t.Fatal("missing refresh")
			}
			script := body["script"].(map[string]interface{})
			params := script["params"].(map[string]interface{})
			if !reflect.DeepEqual(params["keys"], []interface{}{"a.b'[]"}) || params["id"] != "doc" || params["kb"] != "kb" || strings.Contains(script["source"].(string), "a.b'[]") {
				t.Fatal("keys interpolated or lost scope", body)
			}
			fmt.Fprint(w, `{"result":"deleted"}`)
		default:
			t.Fatal(r.URL.Path)
		}
	})
	for _, keys := range [][]string{nil, {}, {""}, {"a", "a"}} {
		if err := e.DeleteMetadataKeys(t.Context(), "doc", "kb", keys, "tenant"); err == nil {
			t.Fatal("invalid keys accepted", keys)
		}
	}
	if calls != 0 {
		t.Fatal("invalid selection reached backend")
	}
	if err := e.DeleteMetadataKeys(t.Context(), "doc", "kb", []string{"a.b'[]"}, "tenant"); err != nil || calls != 2 {
		t.Fatal(calls, err)
	}
}

func TestMetadataDeletionRejectsDuplicateIdentityAndFalseAcknowledgment(t *testing.T) {
	for _, mode := range []string{"duplicate", "missing", "bad-result", "backend"} {
		t.Run(mode, func(t *testing.T) {
			writes := 0
			e := testEngine(t, func(w http.ResponseWriter, r *http.Request) {
				if strings.HasSuffix(r.URL.Path, "/_search") {
					count := 1
					hits := `{"_id":"one","_source":{"id":"doc","kb_id":"kb"}}`
					if mode == "duplicate" {
						count = 2
						hits += `,` + `{"_id":"two","_source":{"id":"doc","kb_id":"kb"}}`
					}
					if mode == "missing" {
						count = 0
						hits = ""
					}
					fmt.Fprintf(w, `{"hits":{"total":{"value":%d},"hits":[%s]}}`, count, hits)
					return
				}
				writes++
				if mode == "backend" {
					w.WriteHeader(503)
					fmt.Fprint(w, `{"error":"unavailable"}`)
					return
				}
				fmt.Fprint(w, `{"result":"created"}`)
			})
			if err := e.DeleteMetadataKeys(t.Context(), "doc", "kb", []string{"a"}, "tenant"); err == nil {
				t.Fatal("false success", mode)
			}
			if (mode == "duplicate" || mode == "missing") && writes != 0 {
				t.Fatal("ambiguous row mutated")
			}
		})
	}
}

func TestSearchEmptyExplicitScopeDoesNotBroaden(t *testing.T) {
	e := testEngine(t, func(http.ResponseWriter, *http.Request) { t.Fatal("empty scope reached backend") })
	result, err := e.Search(t.Context(), &types.SearchRequest{IndexNames: []string{"owned"}, KbIDs: []string{}})
	if err != nil || result.Total != 0 || len(result.Chunks) != 0 {
		t.Fatal(result, err)
	}
}

func TestFieldsPreserveIndexedArraysAndCallerInput(t *testing.T) {
	input := map[string]interface{}{"id": "chunk", "important_kwd": []string{"indexed"}, "question_kwd": []string{"question"}, "content": "source", "content_with_weight": "indexed content"}
	e := &elasticsearchEngine{}
	got := e.GetFields([]map[string]interface{}{input}, []string{"important_kwd", "question_kwd", "content_with_weight"})["chunk"]
	if len(got) != 3 || !reflect.DeepEqual(got["important_kwd"], []string{"indexed"}) || got["content_with_weight"] != "indexed content" {
		t.Fatal(got)
	}
	if len(input) != 5 || input["content_ltks"] != nil {
		t.Fatal("caller mutated", input)
	}
}

func TestESResultConsumersHaveStableIDsCountsAndSafeHighlight(t *testing.T) {
	e := &elasticsearchEngine{}
	chunks := []map[string]interface{}{
		{"id": "logical", "_id": "physical", "tag_kwd": []interface{}{"two", "one"}, "content_with_weight": "<script>alert(1)</script> Alpha 中文"},
		{"_id": "fallback", "tag_kwd": "two###three", "highlight": map[string]interface{}{"content_with_weight": []interface{}{"<em>Alpha</em><img src=x onerror=bad>"}}},
	}
	if got := e.GetDocIDs(chunks); !reflect.DeepEqual(got, []string{"logical", "fallback"}) {
		t.Fatal(got)
	}
	counts := e.GetAggregation(chunks, "tag_kwd")
	if len(counts) != 3 || counts[0]["key"] != "two" || counts[0]["count"] != 2 || counts[1]["key"] != "one" {
		t.Fatal(counts)
	}
	highlights := e.GetHighlight(chunks, []string{"Alpha", "中文", "", "Alpha"}, "content_with_weight")
	if !strings.Contains(highlights["logical"], "<em>Alpha</em>") || !strings.Contains(highlights["logical"], "<em>中文</em>") || strings.Contains(highlights["logical"], "<script>") || strings.Contains(highlights["fallback"], "<img") {
		t.Fatal(highlights)
	}
	if chunks[0]["content_with_weight"] != "<script>alert(1)</script> Alpha 中文" {
		t.Fatal("mutated caller")
	}
}

func TestESDocumentNamesAggregateLiterally(t *testing.T) {
	e := &elasticsearchEngine{}
	chunks := []map[string]interface{}{
		{"docnm_kwd": "Report, Q1.pdf"},
		{"docnm_kwd": "Report, Q1.pdf"},
		{"docnm_kwd": " spaced name.txt "},
		{"docnm_kwd": []string{"array, name.txt"}},
	}
	expected := []map[string]interface{}{
		{"key": "Report, Q1.pdf", "count": 2},
		{"key": " spaced name.txt ", "count": 1},
		{"key": "array, name.txt", "count": 1},
	}
	if actual := e.GetAggregation(chunks, "docnm_kwd"); !reflect.DeepEqual(actual, expected) {
		t.Fatalf("document names changed during aggregation: %#v", actual)
	}
}
