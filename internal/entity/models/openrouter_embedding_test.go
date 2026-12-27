package models

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"

	"multirag/internal/common"
	"multirag/internal/tokenizer"
)

func TestOpenRouterEmbeddingRouting(t *testing.T) {
	for _, tc := range []struct {
		label, key string
		order      []string
	}{
		{"raw", "controlled-key", nil},
		{"empty", `{"api_key":"controlled-key","provider_order":" , , "}`, nil},
		{"text", `{"api_key":"controlled-key","provider_order":" a , ,b"}`, []string{"a", "b"}},
		{"list", `{"api_key":"controlled-key","provider_order":[" a "," ","b"],"is_tools":false}`, []string{"a", "b"}},
	} {
		t.Run(tc.label, func(t *testing.T) {
			var calls atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				n := int(calls.Add(1))
				if r.Header.Get("Authorization") != "Bearer controlled-key" || r.URL.Path != "/proxy/v1/embeddings" || r.Method != http.MethodPost {
					t.Error("wrong auth, method or path")
				}
				var body struct {
					Model    string   `json:"model"`
					Input    []string `json:"input"`
					Format   string   `json:"encoding_format"`
					Drop     bool     `json:"drop_params"`
					Provider *struct {
						Order []string `json:"order"`
						Allow *bool    `json:"allow_fallbacks"`
					} `json:"provider"`
				}
				if json.NewDecoder(r.Body).Decode(&body) != nil || body.Model != "vendor/text" || body.Format != "float" || !body.Drop {
					t.Error("invalid embedding body")
				}
				if tc.order == nil {
					if body.Provider != nil {
						t.Error("unexpected routing policy")
					}
				} else if body.Provider == nil || body.Provider.Allow == nil || *body.Provider.Allow || !reflect.DeepEqual(body.Provider.Order, tc.order) {
					t.Error("wrong routing policy")
				}
				if n <= 2 && len(body.Input) != 16 || n == 3 && len(body.Input) != 1 {
					t.Error("wrong batch size", n, len(body.Input))
				}
				if n == 1 && (len(body.Input) == 0 || tokenizer.NumTokensFromString(body.Input[0]) != 8191) {
					t.Error("wrong token limit")
				}
				var data []map[string]any
				for i := len(body.Input) - 1; i >= 0; i-- {
					data = append(data, map[string]any{"index": i, "embedding": []float64{float64((n-1)*16 + i), 1}})
				}
				json.NewEncoder(w).Encode(map[string]any{"data": data, "usage": map[string]any{"prompt_tokens": n, "total_tokens": n}})
			}))
			defer server.Close()
			d := NewOpenRouterModel(map[string]string{"default": server.URL + "/proxy/v1/"}, URLSuffix{Embedding: "embeddings"})
			key := tc.key
			api := &APIConfig{APIKey: &key}
			usage := &common.ModelUsage{}
			input := make([]string, 33)
			long := strings.Repeat(" hello", 8200)
			input[0] = long
			got, err := d.Embed(t.Context(), stringPtr("vendor/text"), input, api, nil, usage)
			if err != nil || len(got) != 33 || calls.Load() != 3 || !usage.Reported || usage.TotalTokens != 6 || usage.InputTokens != 6 {
				t.Fatal("invalid result, batch count or usage", err, calls.Load(), usage.TotalTokens)
			}
			for i, v := range got {
				if v.Index != i || v.Embedding[0] != float64(i) {
					t.Fatal("out-of-order vector")
				}
			}
			if key != tc.key || api.Context != nil || input[0] != long {
				t.Fatal("caller state changed")
			}
		})
	}
}

func TestOpenRouterEmbeddingRejectsInvalidCredential(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { calls.Add(1); http.Error(w, "failure", 401) }))
	defer server.Close()
	d := NewOpenRouterModel(map[string]string{"default": server.URL}, URLSuffix{Embedding: "embeddings"})
	for _, key := range []string{"", " key", "key\n", "true", "null", "42", "NaN", "[]", "{}", `"hidden"`, `{"api_key":"hidden"`, `{"api_key":"hidden","api_key":"dup"}`, `{"api_key":"hidden","unknown":1}`, `{"api_key":"hidden","is_tools":null}`, `{"api_key":"hidden","provider_order":[null]}`, `{"api_key":"hidden","provider_order":false}`} {
		data, err := d.Embed(t.Context(), stringPtr("vendor/text"), []string{"query"}, &APIConfig{APIKey: &key}, nil, nil)
		if err == nil || strings.Contains(err.Error(), "hidden") || data != nil {
			t.Fatal("malformed credential accepted or exposed")
		}
	}
	if calls.Load() != 0 {
		t.Fatal("invalid credential reached provider")
	}
}

func TestOpenRouterEmbeddingBatchFailure(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if calls.Add(1) > 1 {
			http.Error(w, "private", 401)
			return
		}
		data := make([]string, 16)
		for i := range data {
			data[i] = fmt.Sprintf(`{"index":%d,"embedding":[0.1]}`, i)
		}
		fmt.Fprintf(w, `{"data":[%s],"usage":{"total_tokens":16}}`, strings.Join(data, ","))
	}))
	defer server.Close()
	d := NewOpenRouterModel(map[string]string{"default": server.URL}, URLSuffix{Embedding: "embeddings"})
	api := &APIConfig{APIKey: stringPtr("controlled-key")}
	usage := &common.ModelUsage{}
	data, err := d.Embed(t.Context(), stringPtr("vendor/text"), make([]string, 17), api, nil, usage)
	if err == nil || data != nil || usage.Reported || usage.TotalTokens != 0 || strings.Contains(err.Error(), "private") || calls.Load() != 2 {
		t.Fatal("partial success or wrong batch count", err, calls.Load())
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	api.Context = ctx
	_, err = d.Embed(ctx, stringPtr("vendor/text"), []string{"query"}, api, nil, nil)
	if !errors.Is(err, context.Canceled) || calls.Load() != 2 {
		t.Fatal("expected cancellation", err)
	}
}
