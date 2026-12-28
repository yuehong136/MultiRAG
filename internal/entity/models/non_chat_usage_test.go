package models

import (
	"encoding/json"
	"fmt"
	"multirag/internal/common"
	"net/http"
	"sync/atomic"
	"testing"
)

func TestProviderVectorUsage(t *testing.T) {
	for _, p := range []string{"aliyun", "siliconflow", "huaweicloud", "volcengine", "gitee", "jina", "jiekouai", "openrouter"} {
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
				if _, known := fields[p]; !known {
					fields[p] = `"usage":{"total_tokens":9}`
					var body map[string]any
					if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body["top_n"] != float64(2) {
						t.Error("missing top_n", err)
					}
					if p == "jiekouai" || p == "openrouter" {
						if _, sent := body["return_documents"]; sent {
							t.Error("unsupported return_documents")
						}
					}
				}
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

func TestBatchedVectorUsage(t *testing.T) {
	for _, p := range []string{"baichuan", "cohere", "novita", "ppio", "gitee", "jina", "jiekouai", "hunyuan"} {
		t.Run(p, func(t *testing.T) {
			var seq atomic.Int64
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("Authorization") != "Bearer fixture" {
					t.Error("credential")
				}
				if r.URL.Path == "/rerank" {
					usage := `"usage":{"prompt_tokens":7,"completion_tokens":2,"total_tokens":9}`
					if p == "cohere" {
						usage = `"meta":{"tokens":{"input_tokens":7,"output_tokens":2},"billed_units":{"input_tokens":90}}`
					}
					fmt.Fprintf(w, `{"id":"rank","results":[{"index":1,"relevance_score":0.4},{"index":0,"relevance_score":0.2}],%s}`, usage)
					return
				}
				var req struct {
					Texts []string
					Input []string
				}
				if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
					t.Error(err)
					return
				}
				size := len(req.Input) + len(req.Texts)
				number := seq.Add(1)
				if size == 0 || number == 4 {
					fmt.Fprint(w, `{}`)
					return
				}
				payload := map[string]any{"id": fmt.Sprintf("batch-%d", number)}
				if p == "cohere" {
					vec := make([][]float64, size)
					for i := range vec {
						vec[i] = []float64{float64(i)}
					}
					payload["embeddings"] = map[string]any{"float": vec}
					payload["meta"] = map[string]any{"tokens": map[string]int{"input_tokens": 7, "output_tokens": 0}, "billed_units": map[string]int{"input_tokens": 91}}
				} else {
					rows := make([]any, size)
					for i := range rows {
						rows[size-i-1] = map[string]any{"index": i, "embedding": []float64{float64(i)}}
					}
					payload["data"] = rows
					payload["usage"] = map[string]int{"prompt_tokens": 7, "total_tokens": 7}
				}
				if err := json.NewEncoder(w).Encode(payload); err != nil {
					t.Error(err)
				}
			}))
			defer server.Close()
			d := usageDriver(t, p, server.URL)
			api := &APIConfig{APIKey: stringPtr("fixture")}
			name := "text"
			input := make([]string, 33)
			for i := range input {
				input[i] = "text"
			}
			var u common.ModelUsage
			data, err := d.Embed(t.Context(), &name, input, api, nil, &u)
			if err != nil || len(data) != 33 || data[1].Embedding[0] != 1 || u.InputTokens != 14 || u.TotalTokens != 14 || !u.Reported || u.RequestID != "batch-2" {
				t.Errorf("embed: %v length=%d usage=%+v", err, len(data), u)
			}
			_, err = d.Embed(t.Context(), &name, input, api, nil, &u)
			if err == nil || u.Reported || u.RequestID != "" || u.TotalTokens != 0 {
				t.Errorf("failed batch: %v %+v", err, u)
			}
			if p == "baichuan" || p == "hunyuan" {
				return
			}
			u = common.ModelUsage{}
			result, err := d.Rerank(t.Context(), &name, "query", []string{"0", "1"}, api, nil, &u)
			if err != nil || len(result.Data) != 2 || result.Data[0].Index != 1 || u.Type != "rerank" || !u.Reported || u.InputTokens != 7 || u.OutputTokens != 2 || u.TotalTokens != 9 || u.RequestID != "rank" {
				t.Errorf("rerank: %v, %+v", err, u)
			}
		})
	}
}
