package elasticsearch

import (
	"encoding/json"
	"fmt"
	"net/http"
	"reflect"
	"sync/atomic"
	"testing"

	"multirag/internal/engine/types"
)

func TestSkillTokenFieldsAtSearchBoundary(t *testing.T) {
	fields := []string{"name^10", "tags^5", "description^3", "content^1", "unchanged", "name_tks^5"}
	original := append([]string(nil), fields...)
	for _, index := range []string{"skill_owned_space", "multirag_owned"} {
		t.Run(index, func(t *testing.T) {
			want := original
			if index == "skill_owned_space" {
				want = []string{"name_tks^10", "tags_tks^5", "description_tks^3", "content_tks^1", "unchanged", "name_tks^5"}
			}
			var requests atomic.Int32
			engine, journal := registeredKGEngine(t, func(w http.ResponseWriter, r *http.Request) {
				requests.Add(1)
				var body struct {
					Query struct {
						Bool struct {
							Must struct {
								QueryString struct {
									Fields []string
									Query  string
								} `json:"query_string"`
							}
							Filter []map[string]any
						}
					}
				}
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Error(err)
				}
				clause := body.Query.Bool.Must.QueryString
				if !reflect.DeepEqual(clause.Fields, want) || clause.Query != "planet" {
					t.Errorf("unexpected query %#v", clause)
				}
				if index == "skill_owned_space" && !reflect.DeepEqual(body.Query.Bool.Filter, []map[string]any{{"term": map[string]any{"status": "1"}}}) {
					t.Errorf("unexpected visibility %v", body.Query.Bool.Filter)
				}
				fmt.Fprint(w, `{"hits":{"total":{"value":0,"relation":"eq"},"hits":[]}}`)
			})
			req := &types.SearchRequest{IndexNames: []string{index}, MatchExprs: []any{&types.MatchTextExpr{Fields: fields, MatchingText: "planet"}}}
			recordKGSearchInput(t, journal, req)
			if _, err := engine.Search(t.Context(), req); err != nil {
				t.Fatal(err)
			}
			if requests.Load() != 1 {
				t.Fatalf("expected one HTTP search, got %d", requests.Load())
			}
			if !reflect.DeepEqual(fields, original) {
				t.Fatal("mutated caller's fields")
			}
		})
	}
}
