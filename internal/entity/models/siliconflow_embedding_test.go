package models

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"reflect"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"multirag/internal/tokenizer"
)

func TestSiliconFlowEmbeddingsHTTP(t *testing.T) { testHostedEmbeddingsHTTP(t, "SiliconFlow") }

func TestSiliconFlowEmbeddingBatchBoundariesAndDimensions(t *testing.T) {
	for _, size := range []int{0, 1, 32, 33, 65} {
		t.Run(strconv.Itoa(size), func(t *testing.T) {
			var batches []int
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body struct {
					Model      string
					Input      []string
					Dimensions int
					Query      *bool
				}
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Error(err)
				}
				if body.Model != "embed" || body.Dimensions != 2 || body.Query != nil || r.URL.Path != "/v1/embeddings" || r.Header.Get("Authorization") != "Bearer fixture" {
					t.Error("embedding request lost configuration", body, r.URL.Path)
				}
				batches = append(batches, len(body.Input))
				data := make([]map[string]any, 0, len(body.Input))
				for i := len(body.Input) - 1; i >= 0; i-- {
					value, err := strconv.Atoi(body.Input[i])
					if err != nil {
						t.Error(err)
					}
					data = append(data, map[string]any{"index": i, "embedding": []float64{float64(value), 0}})
				}
				// Real SiliconFlow responses carry an object string, not a string array.
				json.NewEncoder(w).Encode(map[string]any{"object": "list", "data": data})
			}))
			defer server.Close()
			driver := NewSiliconFlowModel(map[string]string{"default": server.URL + "/v1"}, URLSuffix{Embedding: "embeddings"})
			api := &APIConfig{APIKey: stringPtr("fixture")}
			config := &EmbeddingConfig{Query: true, Dimension: 2}
			model := NewEmbeddingModel(driver, stringPtr("embed"), api)
			model.EmbeddingConfig = config
			texts, want := make([]string, size), make([][]float64, size)
			for i := range texts {
				texts[i], want[i] = strconv.Itoa(i), []float64{float64(i), 0}
			}
			vectors, err := embeddingVectorsForTest(model.Embed(t.Context(), texts))
			var wantBatches []int
			for start := 0; start < size; start += 32 {
				wantBatches = append(wantBatches, min(32, size-start))
			}
			if err != nil || !reflect.DeepEqual(vectors, want) || !reflect.DeepEqual(batches, wantBatches) || config.Dimension != 2 || !config.Query || api.Context != nil {
				t.Fatal(vectors, batches, err)
			}
		})
	}
}

func TestSiliconFlowEmbeddingDimensionValidation(t *testing.T) {
	var calls atomic.Int32
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		fmt.Fprint(w, `{"data":[{"index":0,"embedding":[1]}]}`)
	}))
	defer server.Close()
	driver := NewSiliconFlowModel(map[string]string{"default": server.URL}, URLSuffix{Embedding: "embeddings"})
	for _, dimension := range []int{-1, 2} {
		vectors, err := embeddingVectorsForTest(driver.Embed(t.Context(), stringPtr("model"), []string{"a"}, &APIConfig{APIKey: stringPtr("fixture")}, &EmbeddingConfig{Dimension: dimension}, nil))
		if err == nil || vectors != nil {
			t.Fatal("invalid dimension yielded success", dimension, vectors, err)
		}
	}
	if calls.Load() != 1 {
		t.Fatal("negative dimensions reached provider", calls.Load())
	}
}

func TestSiliconFlowEmbeddingLaterBatchFailure(t *testing.T) {
	for _, failure := range []string{"http", "duplicate", "dimension", "null"} {
		t.Run(failure, func(t *testing.T) {
			var calls atomic.Int32
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				call := calls.Add(1)
				var body struct{ Input []string }
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Error(err)
				}
				if call == 2 && failure == "http" {
					w.WriteHeader(http.StatusServiceUnavailable)
					return
				}
				data := make([]map[string]any, len(body.Input))
				for i := range data {
					index, vector := i, any([]float64{0, 1})
					if call == 2 {
						switch failure {
						case "duplicate":
							index = 0
						case "dimension":
							vector = []float64{1}
						case "null":
							vector = []any{nil, 1}
						}
					}
					data[i] = map[string]any{"index": index, "embedding": vector}
				}
				json.NewEncoder(w).Encode(map[string]any{"data": data})
			}))
			defer server.Close()
			driver := NewSiliconFlowModel(map[string]string{"default": server.URL}, URLSuffix{Embedding: "embeddings"})
			vectors, err := embeddingVectorsForTest(driver.Embed(t.Context(), stringPtr("model"), make([]string, 65), &APIConfig{APIKey: stringPtr("fixture")}, nil, nil))
			if err == nil || vectors != nil || calls.Load() != 2 {
				t.Fatal("later failure returned partial success or issued another batch", vectors, err, calls.Load())
			}
		})
	}
}

func TestSiliconFlowEmbeddingLaterBatchCancellation(t *testing.T) {
	started := make(chan struct{})
	var calls atomic.Int32
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		call := calls.Add(1)
		var body struct{ Input []string }
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
		io.Copy(io.Discard, r.Body)
		r.Body.Close()
		if call == 2 {
			close(started)
			<-r.Context().Done()
			return
		}
		data := make([]map[string]any, len(body.Input))
		for i := range data {
			data[i] = map[string]any{"index": i, "embedding": []float64{0, 1}}
		}
		json.NewEncoder(w).Encode(map[string]any{"data": data})
	}))
	defer server.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	driver := NewSiliconFlowModel(map[string]string{"default": server.URL}, URLSuffix{Embedding: "embeddings"})
	result := make(chan error, 1)
	go func() {
		vectors, err := embeddingVectorsForTest(driver.Embed(ctx, stringPtr("model"), make([]string, 65), &APIConfig{APIKey: stringPtr("fixture"), Context: ctx}, nil, nil))
		if vectors != nil {
			result <- fmt.Errorf("cancellation returned partial embeddings")
			return
		}
		result <- err
	}()
	select {
	case <-started:
		cancel()
	case <-ctx.Done():
		t.Fatal("second batch did not reach HTTP boundary")
	}
	select {
	case err := <-result:
		if !errors.Is(err, context.Canceled) || calls.Load() != 2 {
			t.Fatal(err, calls.Load())
		}
	case <-time.After(3 * time.Second):
		t.Fatal("later batch ignored cancellation")
	}
}

func TestSiliconFlowEmbeddingTokenLimits(t *testing.T) {
	for _, tc := range []struct {
		name            string
		maxTokens, want int
	}{
		{"BAAI/bge-large-zh-v1.5", 0, 256}, {"BAAI/bge-large-en-v1.5", 0, 256}, {"BAAI/bge-m3", 0, 4096}, {"Pro/BAAI/bge-m3", 0, 4096}, {"other/bge-m3", 0, 4100}, {"BAAI/bge-m3", 100, 95},
	} {
		t.Run(tc.name+"/max-"+strconv.Itoa(tc.maxTokens), func(t *testing.T) {
			raw := strings.Repeat(" token", 4100)
			multilingual := strings.Repeat("多语言输入🚀🙂", 1600)
			inputs := []string{raw, multilingual, "  "}
			original := append([]string(nil), inputs...)
			requests := 0
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				requests++
				var body struct {
					Input []string
					Model string
				}
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil || len(body.Input) != 3 {
					t.Error("missing body", err)
					http.Error(w, "invalid", 400)
					return
				}
				if body.Model != tc.name || body.Input[0] != strings.Repeat(" token", tc.want) || body.Input[2] != " " {
					t.Error("incorrect model, prefix or blank", body.Model, len(body.Input[0]), body.Input[2])
				}
				limit := tc.want
				if tc.name == "other/bge-m3" {
					limit = 8192 * 95 / 100
				}
				if got := tokenizer.NumTokensFromString(body.Input[1]); got > limit || got < limit-4 || !strings.HasPrefix(multilingual, body.Input[1]) {
					t.Error("invalid utf8 prefix", got, limit)
				}
				fmt.Fprint(w, `{"data":[{"index":0,"embedding":[1,2]},{"index":1,"embedding":[3,4]},{"index":2,"embedding":[5,6]}],"usage":{"total_tokens":7}}`)
			}))
			defer server.Close()
			driver := NewSiliconFlowModel(map[string]string{"default": server.URL + "/v1"}, URLSuffix{Embedding: "embeddings"})
			model := NewEmbeddingModel(driver, &tc.name, &APIConfig{APIKey: stringPtr("fixture")})
			model.MaxTokens = tc.maxTokens
			vectors, err := embeddingVectorsForTest(model.Embed(t.Context(), inputs))
			if err != nil || !reflect.DeepEqual(inputs, original) || !reflect.DeepEqual(vectors, [][]float64{{1, 2}, {3, 4}, {5, 6}}) || requests != 1 {
				t.Fatal(err, vectors, requests)
			}
			model.MaxTokens = 1
			if _, err := model.Embed(t.Context(), []string{"🚀"}); err == nil || requests != 1 {
				t.Fatal("character cannot fit", err, requests)
			}
		})
	}
}
