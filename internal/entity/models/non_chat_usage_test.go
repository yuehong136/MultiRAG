package models

import (
	"fmt"
	"multirag/internal/common"
	"net/http"
	"sync/atomic"
	"testing"
)

func TestProviderVectorUsage(t *testing.T) {
	for _, p := range []string{"aliyun", "siliconflow", "huaweicloud", "volcengine"} {
		t.Run(p, func(t *testing.T) {
			var seq atomic.Int64
			peer := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("Authorization") != "Bearer fixture-token" {
					t.Error("incorrect credential")
				}
				if r.URL.Path == "/embeddings" {
					number := seq.Add(1)
					data := `[{"index":0,"embedding":[0.3,0.9]}]`
					if p == "volcengine" {
						data = `{"embedding":[0.3,0.9]}`
					}
					if number == 4 {
						data = "null"
					}
					fmt.Fprintf(w, `{"id":"embed-%d","data":%s,"usage":{"prompt_tokens":7,"total_tokens":7}}`, number, data)
					return
				}
				if r.URL.Path != "/rerank" {
					t.Error("wrong endpoint")
				}
				fields := map[string]string{"aliyun": `"usage":{"total_tokens":9}`, "huaweicloud": `"usage":{"prompt_tokens":9,"total_tokens":9}`, "siliconflow": `"meta":{"tokens":{"input_tokens":7,"output_tokens":2}}`}
				first := 0
				if seq.Add(1) > 2 {
					first = 1
				}
				fmt.Fprintf(w, `{"id":"rank","results":[{"index":%d,"relevance_score":0.1},{"index":1,"relevance_score":0.7}],%s}`, first, fields[p])
			}))
			defer peer.Close()
			d := usageDriver(t, p, peer.URL)
			api := &APIConfig{APIKey: stringPtr("fixture-token")}
			name := "model"
			texts := []string{"a"}
			requestID, total := "embed-1", 7
			if p == "volcengine" {
				texts = append(texts, "b")
				requestID, total = "embed-2", 14
			}
			u := common.ModelUsage{RequestID: "stale", TotalTokens: 101, Reported: true}
			vectors, err := d.Embed(t.Context(), &name, texts, api, nil, &u)
			if err != nil || len(vectors) != len(texts) || !u.Reported || u.RequestID != requestID || u.Type != "embedding" || u.InputTokens != total || u.OutputTokens != 0 || u.TotalTokens != total {
				t.Errorf("embed: %v, %+v", err, u)
			}
			if p == "volcengine" {
				if _, err = d.Embed(t.Context(), &name, texts, api, nil, &u); err == nil || u.Reported || u.TotalTokens != 0 || u.RequestID != "" {
					t.Error("failed batch was charged", err, u)
				}
				return
			}
			u.Type = ""
			input, output := 0, 0
			switch p {
			case "huaweicloud":
				input = 9
			case "siliconflow":
				input, output = 7, 2
			}
			documents := []string{"a", "b"}
			result, err := d.Rerank(t.Context(), &name, "query", documents, api, nil, &u)
			if err != nil || len(result.Data) != 2 || result.Data[0].Index != 1 || !u.Reported || u.Type != "rerank" || u.RequestID != "rank" || u.InputTokens != input || u.OutputTokens != output || u.TotalTokens != 9 {
				t.Errorf("rerank: %v, %+v", err, u)
			}
			if _, err = d.Rerank(t.Context(), &name, "query", documents, api, nil, &u); err == nil || u.Reported || u.TotalTokens != 0 || u.RequestID != "" {
				t.Error("invalid result was charged", err, u)
			}
		})
	}
}
