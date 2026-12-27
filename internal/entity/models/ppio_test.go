package models

import (
	"encoding/json"
	"fmt"
	"net/http"
	"testing"

	"multirag/internal/common"
)

func TestPPIOVectorAndRerankWire(t *testing.T) {
	s := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var input map[string]any
		if r.Header.Get("Authorization") != "Bearer fixture" || json.NewDecoder(r.Body).Decode(&input) != nil || input["model"] != "model" {
			t.Error("provider selection lost")
		}
		switch r.URL.Path {
		case "/private/embeddings":
			if input["dimensions"] != float64(2) || input["encoding_format"] != "base64" {
				t.Error("embedding parameters lost")
			}
			fmt.Fprint(w, `{"data":[{"index":0,"embedding":"invalid"}],"usage":{"total_tokens":7}}`)
		case "/private/rerank":
			if input["top_n"] != float64(1) || input["return_documents"] != nil || len(input["documents"].([]any)) != 3 {
				t.Error("rerank parameters lost")
			}
			index := 2
			if input["query"] == "bad" {
				index = 3
			}
			fmt.Fprintf(w, `{"results":[{"index":%d,"relevance_score":0.0}],"usage":{"total_tokens":9}}`, index)
		default:
			t.Errorf("unexpected path %s", r.URL.Path)
		}
	}))
	defer s.Close()
	d := NewPPIOModel(map[string]string{"us": s.URL + "/private/"}, URLSuffix{Embedding: "embeddings", Rerank: "rerank"})
	api := &APIConfig{APIKey: stringPtr("fixture"), Region: stringPtr("us")}
	usage := common.ModelUsage{Reported: true, TotalTokens: 8}
	name := "model"
	texts := []string{"x", "y", "z"}
	if _, err := d.Embed(t.Context(), &name, texts[:1], api, &EmbeddingConfig{EncodingFormat: "base64", Dimension: 2}, &usage); err == nil || usage.Reported {
		t.Fatal("accepted non-vector encoding", err, usage)
	}
	result, err := d.Rerank(t.Context(), &name, "q", texts, api, &RerankConfig{TopN: 1}, &usage)
	if err != nil || len(result.Data) != 1 || result.Data[0].Index != 2 || usage.TotalTokens != 9 {
		t.Fatal(result, err, usage)
	}
	if _, err := d.Rerank(t.Context(), &name, "bad", texts, api, &RerankConfig{TopN: 1}, &usage); err == nil || usage.Reported {
		t.Fatal("accepted invalid rank", err, usage)
	}
}
