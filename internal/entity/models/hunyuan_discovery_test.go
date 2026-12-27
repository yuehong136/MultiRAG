package models

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"reflect"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"

	"multirag/internal/common"
)

func TestHunyuanDiscoveryRawIDsAndFailures(t *testing.T) {
	for _, tc := range []struct {
		body  string
		valid bool
		want  []string
	}{
		{`{"data":[{"id":"hunyuan-standard-256K","owned_by":"vendor"},{"id":"hunyuan-pro"},{"id":"Hunyuan-Custom"}]}`, true, []string{"hunyuan-standard-256K", "hunyuan-pro", "Hunyuan-Custom"}},
		{`{"data":[]}`, true, []string{}},
		{`{}`, false, nil},
		{`{"data":null}`, false, nil},
		{`{"data":[{"id":17}]}`, false, nil},
		{`{"data":[{"id":" padded"}]}`, false, nil},
		{`{"data":[{"id":"same"},{"id":"same"}]}`, false, nil},
		{`{"data":[],"error":{"message":"private-body"}}`, false, nil},
		{`{"data":[]} {}`, false, nil},
	} {
		t.Run(tc.body, func(t *testing.T) {
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodGet || r.URL.Path != "/v1/models" || r.ContentLength > 0 || r.Header.Get("Authorization") != "Bearer key" {
					t.Error("discovery changed the configured endpoint, bodyless GET or authentication")
				}
				fmt.Fprint(w, tc.body)
			}))
			driver := NewHunyuanModel(map[string]string{"default": server.URL + "/v1"}, URLSuffix{Models: "models"})
			api := &APIConfig{APIKey: stringPtr(" key ")}
			got, err := discoveredModelNames(driver.ListModels(t.Context(), api))
			if tc.valid && (err != nil || !reflect.DeepEqual(got, tc.want)) || !tc.valid && (err == nil || got != nil || strings.Contains(err.Error(), "private-body")) {
				t.Fatalf("discovery=%v error=%v", got, err)
			}
			if *api.APIKey != " key " {
				t.Fatal("caller credentials mutated")
			}
		})
	}
}

func TestHunyuanDiscoveryPreflightHasNoHTTP(t *testing.T) {
	var calls atomic.Int32
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		calls.Add(1)
		fmt.Fprint(w, `{"data":[]}`)
	}))
	driver := NewHunyuanModel(map[string]string{"default": server.URL}, URLSuffix{Models: "models"})
	for _, api := range []*APIConfig{nil, {}, {APIKey: stringPtr(" ")}, {APIKey: stringPtr("key"), Region: stringPtr("unknown")}} {
		if rows, err := discoveredModelNames(driver.ListModels(t.Context(), api)); err == nil || rows != nil {
			t.Fatal("invalid discovery configuration accepted")
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if rows, err := discoveredModelNames(driver.ListModels(ctx, &APIConfig{APIKey: stringPtr("key"), Context: ctx})); !errors.Is(err, context.Canceled) || rows != nil {
		t.Fatal("cancelled discovery accepted", rows, err)
	}
	if calls.Load() != 0 {
		t.Fatal("rejected discovery reached HTTP")
	}
}

func TestHunyuanTextEmbeddingBatches(t *testing.T) {
	for _, tc := range []struct {
		name            string
		size, dimension int
		fused           bool
	}{
		{"kinfra-text-embedding-0.6b", 33, 1024, false}, {"kinfra-text-embedding-4b", 33, 2560, false},
		{"kinfra-vl-embedding-2b", 3, 2048, true}, {"kinfra-vl-embedding-8b", 3, 4096, true},
		{"custom-vl-embedding", 33, 2, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var calls atomic.Int32
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				var body struct {
					Model      string
					Input      json.RawMessage
					Dimensions *int
				}
				endpoint := "/private/v1/embeddings"
				if tc.fused {
					endpoint += "/multimodal"
				}
				if json.NewDecoder(r.Body).Decode(&body) != nil || body.Model != tc.name || body.Dimensions != nil || r.URL.Path != endpoint || r.Method != "POST" || r.Header.Get("Authorization") != "Bearer fake" {
					t.Error("unexpected embedding request")
					w.WriteHeader(400)
					return
				}
				var values []string
				if tc.fused {
					var input []map[string]string
					if json.Unmarshal(body.Input, &input) != nil || len(input) != 1 || input[0]["type"] != "text" || len(input[0]) != 2 {
						t.Error("expected a single text part")
						w.WriteHeader(400)
						return
					}
					values = []string{input[0]["text"]}
				} else if json.Unmarshal(body.Input, &values) != nil || len(values) == 0 || len(values) > 32 {
					t.Error("text batch expected")
					w.WriteHeader(400)
					return
				}
				data := make([]map[string]any, len(values))
				for i, value := range values {
					vec := make([]float64, tc.dimension)
					vec[0], _ = strconv.ParseFloat(value, 64)
					vec[1] = 1
					data[len(values)-i-1] = map[string]any{"embedding": vec, "index": i}
				}
				_ = json.NewEncoder(w).Encode(map[string]any{"data": data, "usage": map[string]int{"total_tokens": len(data), "prompt_tokens": len(data)}})
			}))
			defer server.Close()
			driver := NewHunyuanModel(map[string]string{"intl": server.URL + "/private/v1"}, URLSuffix{Embedding: "embeddings"})
			api := &APIConfig{APIKey: stringPtr("fake"), Region: stringPtr("intl")}
			inputs := make([]string, tc.size)
			for i := range inputs {
				inputs[i] = strconv.Itoa(i)
			}
			var usage common.ModelUsage
			vectors, err := driver.Embed(t.Context(), &tc.name, inputs, api, nil, &usage)
			if err != nil || len(vectors) != len(inputs) || !usage.Reported || usage.TotalTokens != len(inputs) || calls.Load() != map[bool]int32{true: 3, false: 2}[tc.fused] {
				t.Fatal("incomplete batch", calls.Load(), len(vectors), usage.TotalTokens, err)
			}
			for i, vec := range vectors {
				if vec.Index != i || len(vec.Embedding) != tc.dimension || vec.Embedding[0] != float64(i) {
					t.Fatal("lost input order", i)
				}
			}
		})
	}
}

func TestHunyuanEmbeddingFailureAndPreflight(t *testing.T) {
	var calls atomic.Int32
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n := calls.Add(1)
		if n == 2 {
			http.Error(w, "private endpoint details", 400)
			return
		}
		payload := map[string]any{"data": []any{map[string]any{"index": 0, "embedding": make([]float64, 2048)}}}
		if n != 4 {
			payload["usage"] = map[string]int{"total_tokens": 2}
		}
		_ = json.NewEncoder(w).Encode(payload)
	}))
	defer server.Close()
	driver := NewHunyuanModel(map[string]string{"default": server.URL + "/v1"}, URLSuffix{Embedding: "embeddings"})
	api := &APIConfig{APIKey: stringPtr("fixture")}
	var usage common.ModelUsage
	short := "kinfra-text-embedding-4b"
	if _, err := driver.Embed(t.Context(), &short, []string{"one", strings.Repeat("文", 2001)}, api, nil, &usage); err == nil {
		t.Fatal("accepted oversize input")
	}
	fused := "kinfra-vl-embedding-2b"
	if _, err := driver.Embed(t.Context(), &fused, []string{"one"}, api, &EmbeddingConfig{Dimension: 128}, &usage); err == nil {
		t.Fatal("custom dimension accepted")
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := driver.Embed(ctx, &fused, []string{"one"}, api, nil, &usage); err == nil || calls.Load() != 0 {
		t.Fatal("preflight made a request")
	}
	result, err := driver.Embed(t.Context(), &fused, []string{"one", "two", "three"}, api, nil, &usage)
	if err == nil || len(result) > 0 || usage.Reported || strings.Contains(err.Error(), "private endpoint details") || calls.Load() != 2 {
		t.Fatal("partial failure returned data or sensitive detail", calls.Load())
	}
	result, err = driver.Embed(t.Context(), &fused, []string{"one", "two"}, api, &EmbeddingConfig{Dimension: 2048}, &usage)
	if err != nil || len(result) != 2 || usage.Reported {
		t.Fatal("reported incomplete usage or rejected fixed dimension", err)
	}
}
