package elasticsearch

import (
	"errors"
	"fmt"
	"net/http"
	"testing"

	"multirag/internal/engine/types"
)

func TestScopedIndexErrors(t *testing.T) {
	const missing = `{"error":{"type":"index_not_found_exception","index":"multirag_tenant"}}`
	for _, tc := range []struct {
		status int
		body   string
		absent bool
	}{
		{404, missing, true}, {403, missing, false}, {500, missing, false},
		{404, `{"error":{"type":"index_not_found_exception","index":"other"}}`, false},
		{404, `{"error":{"type":"security_exception","index":"multirag_tenant"}}`, false},
		{404, "not found", false},
	} {
		e := testEngine(t, func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path != "/multirag_tenant/_update_by_query" {
				t.Errorf("unexpected path: %s", r.URL.Path)
			}
			w.WriteHeader(tc.status)
			fmt.Fprint(w, tc.body)
		})
		err := e.UpdateChunks(t.Context(), map[string]any{"kb_id": "a"}, map[string]any{"pagerank_fea": int64(12)}, "multirag_tenant", "a")
		if err == nil || errors.Is(err, types.ErrIndexNotFound) != tc.absent {
			t.Fatal(tc, err)
		}
	}
}
