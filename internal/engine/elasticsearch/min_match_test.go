package elasticsearch

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"

	"multirag/internal/engine/types"
)

func TestHybridMinimumShouldMatchAndScope(t *testing.T) {
	for _, tc := range []struct {
		name    string
		options map[string]any
		want    string
		dense   bool
	}{
		{"default", nil, "30%", true}, {"zero", map[string]any{"minimum_should_match": 0.0}, "0%", true},
		{"retry", map[string]any{"minimum_should_match": 0.1}, "10%", true},
		{"keyword-only", map[string]any{"minimum_should_match": 0.0}, "30%", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var requests atomic.Int32
			eng, j := registeredKGEngine(t, func(w http.ResponseWriter, r *http.Request) {
				requests.Add(1)
				var body struct {
					Query struct {
						Bool struct {
							Must struct {
								QueryString struct {
									Minimum string `json:"minimum_should_match"`
								} `json:"query_string"`
							}
							Filter json.RawMessage
						}
					}
					KNN struct{ Filter json.RawMessage }
				}
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Error(err)
				}
				if body.Query.Bool.Must.QueryString.Minimum != tc.want {
					t.Errorf("lexical threshold %s, want %s", body.Query.Bool.Must.QueryString.Minimum, tc.want)
				}
				scopes := []json.RawMessage{body.Query.Bool.Filter}
				if tc.dense {
					scopes = append(scopes, body.KNN.Filter)
				}
				for _, scope := range scopes {
					for _, predicate := range []string{"selected", "available_int", "kb", "compile_kwd"} {
						if !strings.Contains(string(scope), predicate) {
							t.Errorf("lost %s in %s", predicate, scope)
						}
					}
				}
				fmt.Fprint(w, `{"hits":{"total":{"value":0,"relation":"eq"},"hits":[]}}`)
			})
			req := &types.SearchRequest{IndexNames: []string{"multirag_owned"}, KbIDs: []string{"kb"}, Filter: map[string]any{"doc_id": []string{"selected"}, "available_int": 1, "must_not": map[string]any{"exists": "compile_kwd"}}, Limit: 3,
				MatchExprs: []any{&types.MatchTextExpr{Fields: []string{"content_ltks"}, MatchingText: "annual risk report", ExtraOptions: tc.options}}}
			if tc.dense {
				req.MatchExprs = append(req.MatchExprs, &types.MatchDenseExpr{VectorColumnName: "q_2_vec", EmbeddingData: []float64{1, 0}, TopN: 3}, &types.FusionExpr{Method: "weighted_sum", TopN: 3, FusionParams: map[string]any{"weights": "0.001,1"}})
			}
			recordKGSearchInput(t, j, req)
			if _, err := eng.Search(t.Context(), req); err != nil {
				t.Fatal(err)
			}
			if requests.Load() != 1 {
				t.Fatal("expected one query")
			}
		})
	}
}
