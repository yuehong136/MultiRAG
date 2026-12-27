package models

import (
	"encoding/json"
	"net/http"
	"reflect"
	"testing"
)

func TestJinaRerankTopNWireContract(t *testing.T) {
	docs := []string{"a", "b", "c"}
	for _, tc := range []struct {
		name   string
		config *RerankConfig
		want   int
	}{
		{"default", nil, 3}, {"zero", &RerankConfig{}, 3}, {"limit", &RerankConfig{TopN: 1}, 1}, {"bound", &RerankConfig{TopN: 9}, 3},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body struct {
					Top       int      `json:"top_n"`
					Documents []string `json:"documents"`
				}
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body.Top != tc.want || !reflect.DeepEqual(docs, body.Documents) {
					t.Error("incorrect Jina request", body, err)
				}
				var results []RerankResult
				for i := 0; i < tc.want; i++ {
					results = append(results, RerankResult{Index: len(docs) - 1 - i, RelevanceScore: 1 - float64(i)/3})
				}
				if err := json.NewEncoder(w).Encode(map[string]any{"results": results}); err != nil {
					t.Error(err)
				}
			}))
			driver := NewJinaModel(map[string]string{"default": srv.URL}, URLSuffix{Rerank: "rerank"})
			res, err := driver.Rerank(t.Context(), stringPtr("jina-reranker-v2-base-multilingual"), "query", docs, &APIConfig{APIKey: stringPtr("fixture")}, tc.config, nil)
			if err != nil || res == nil || len(res.Data) != tc.want || res.Data[0].Index != 2 {
				t.Fatalf("result %v: %v", res, err)
			}
		})
	}
}
