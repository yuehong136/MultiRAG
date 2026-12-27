package models

import (
	"context"
	"encoding/json"
	"errors"
	"math"
	"reflect"
	"testing"

	"multirag/internal/common"
)

type indexedEmbeddingDriver struct {
	ModelDriver
	data  []EmbeddingData
	calls int
}

func (d *indexedEmbeddingDriver) Embed(ctx context.Context, _ *string, _ []string, _ *APIConfig, _ *EmbeddingConfig, _ *common.ModelUsage) ([]EmbeddingData, error) {
	d.calls++
	return d.data, nil
}

func TestBoundIndexedEmbeddings(t *testing.T) {
	for _, tc := range []struct {
		name  string
		data  []EmbeddingData
		valid bool
	}{
		{"reordered zero components", []EmbeddingData{{Index: 1, TokenCount: 5, Embedding: []float64{1, 0}}, {Index: 0, Embedding: []float64{0, 2}}}, true},
		{"duplicate", []EmbeddingData{{Index: 0, Embedding: []float64{1}}, {Index: 0, Embedding: []float64{2}}}, false},
		{"out of range", []EmbeddingData{{Index: 0, Embedding: []float64{1}}, {Index: 2, Embedding: []float64{2}}}, false},
		{"negative", []EmbeddingData{{Index: -1, Embedding: []float64{1}}, {Index: 1, Embedding: []float64{2}}}, false},
		{"missing", []EmbeddingData{{Index: 0, Embedding: []float64{1}}}, false},
		{"empty", []EmbeddingData{{Index: 0, Embedding: nil}, {Index: 1, Embedding: []float64{2}}}, false},
		{"nonfinite", []EmbeddingData{{Index: 0, Embedding: []float64{math.NaN()}}, {Index: 1, Embedding: []float64{2}}}, false},
		{"dimension", []EmbeddingData{{Index: 0, Embedding: []float64{1}}, {Index: 1, Embedding: []float64{2, 3}}}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			driver := &indexedEmbeddingDriver{data: tc.data}
			bound := NewEmbeddingModel(driver, nil, nil)
			data, err := bound.Embed(t.Context(), []string{"a", "b"})
			if (err == nil) != tc.valid || !tc.valid && data != nil {
				t.Fatal(data, err)
			}
			if tc.valid && !reflect.DeepEqual(data, []EmbeddingData{{Index: 0, Embedding: []float64{0, 2}}, {Index: 1, TokenCount: 5, Embedding: []float64{1, 0}}}) {
				t.Fatal("global input identity lost", data)
			}
		})
	}
	driver := &indexedEmbeddingDriver{}
	bound := NewEmbeddingModel(driver, nil, nil)
	bound.EmbeddingConfig = &EmbeddingConfig{Dimension: -1}
	if _, err := bound.Embed(t.Context(), []string{"a"}); err == nil || driver.calls != 0 {
		t.Fatal("invalid dimension reached provider")
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	bound.EmbeddingConfig = nil
	bound.APIConfig = &APIConfig{Context: ctx}
	if _, err := bound.Embed(ctx, []string{"a"}); !errors.Is(err, context.Canceled) || driver.calls != 0 {
		t.Fatal("cancelled request reached provider", err)
	}
}

func TestEmbeddingDataJSONRejectsAbsentAndNull(t *testing.T) {
	for _, body := range []string{`{"index":0,"embedding":[0,1],"token_count":-1}`, `null`, `{}`, `{"index":null,"embedding":[1]}`, `{"index":0}`, `{"index":0,"embedding":[null]}`, `{"index":0,"embedding":[]}`, `{"index":0.5,"embedding":[1]}`, `{"index":0,"embedding":[1e400]}`} {
		var data EmbeddingData
		if err := json.Unmarshal([]byte(body), &data); err == nil {
			t.Fatal("malformed data accepted", body)
		}
	}
	var data EmbeddingData
	if err := json.Unmarshal([]byte(`{"index":0,"embedding":[0,1],"token_count":3}`), &data); err != nil || !reflect.DeepEqual(data, EmbeddingData{Index: 0, TokenCount: 3, Embedding: []float64{0, 1}}) {
		t.Fatal(data, err)
	}
}
