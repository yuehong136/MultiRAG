package elasticsearch

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"

	"multirag/internal/testsupport"
)

func TestAdjustChunkPagerankScopedUpdate(t *testing.T) {
	for _, tc := range []struct {
		name      string
		status    int
		response  string
		wantError string
	}{
		{"applied", 200, `{"result":"updated"}`, ""},
		{"wrong dataset", 200, `{"result":"noop"}`, "does not belong"},
		{"missing chunk", 404, `{"error":"private-diagnostic"}`, "not found"},
		{"conflict", 409, `{"error":"private-diagnostic"}`, "409"},
		{"missing result", 200, `{}`, "unexpected result"},
		{"null result", 200, `{"result":null}`, "unexpected result"},
		{"unrecognized result", 200, `{"result":"private-diagnostic"}`, "unexpected result"},
		{"malformed response", 200, `{`, "decode"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var calls atomic.Int32
			api := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				if r.Method != http.MethodPost || r.URL.Path != "/multirag_owner/_update/hit" || r.URL.Query().Get("retry_on_conflict") != "3" {
					t.Errorf("unexpected update: %s %s", r.Method, r.URL)
				}
				var request struct {
					Script struct {
						Lang, Source string
						Params       map[string]any
					}
				}
				if err := json.NewDecoder(r.Body).Decode(&request); err != nil {
					t.Error(err)
				}
				want := map[string]any{"field": "pagerank_fea", "kb_id": "dataset", "delta": -0.25, "min_weight": 0.0, "max_weight": 100.0}
				if request.Script.Lang != "painless" || !reflect.DeepEqual(request.Script.Params, want) {
					t.Errorf("unexpected script language or params: %s %+v", request.Script.Lang, request.Script.Params)
				}
				for _, part := range []string{"ctx._source.kb_id.equals(params.kb_id)", "ctx.op = 'noop'", "params.delta", "params.min_weight", "params.max_weight", "ctx._source.remove(params.field)", "ctx._source[params.field] = next"} {
					if !strings.Contains(request.Script.Source, part) {
						t.Errorf("missing adjustment logic %q", part)
					}
				}
				w.Header().Set("X-Elastic-Product", "Elasticsearch")
				w.WriteHeader(tc.status)
				_, _ = io.WriteString(w, tc.response)
			}))
			e := newTestEngine(t, api.URL)
			err := e.AdjustChunkPagerank(t.Context(), "multirag_owner", "hit", "dataset", -0.25, 0, 100)
			if tc.wantError == "" {
				if err != nil {
					t.Fatal(err)
				}
			} else if err == nil || !strings.Contains(err.Error(), tc.wantError) || strings.Contains(err.Error(), "private-diagnostic") {
				t.Fatalf("got %v, want error containing %q without backend diagnostics", err, tc.wantError)
			}
			if n := calls.Load(); n != 1 {
				t.Fatalf("sent %d updates, want one", n)
			}
		})
	}
}

func TestAdjustChunkPagerankRejectsMissingScope(t *testing.T) {
	api := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Error("invalid or cancelled adjustment reached Elasticsearch")
		w.WriteHeader(http.StatusBadRequest)
	}))
	e := newTestEngine(t, api.URL)
	for _, ids := range [][3]string{{"", "hit", "dataset"}, {"index", "", "dataset"}, {"index", "hit", ""}} {
		if err := e.AdjustChunkPagerank(t.Context(), ids[0], ids[1], ids[2], 1, 0, 100); err == nil {
			t.Fatalf("accepted missing scope: %v", ids)
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if err := e.AdjustChunkPagerank(ctx, "index", "hit", "dataset", 1, 0, 100); err == nil {
		t.Fatal("cancelled adjustment succeeded")
	}
}
