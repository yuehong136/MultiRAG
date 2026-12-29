package indexdoc

import (
	"math"
	"testing"
)

func TestGetEmbeddingTokenConsumption(t *testing.T) {
	for _, tc := range []struct {
		value any
		count int
		valid bool
	}{
		{nil, 0, false}, {0, 0, true}, {123, 123, true}, {float64(123), 123, true},
		{"123", 0, false}, {-1, 0, false}, {-1.0, 0, false}, {2.5, 0, false}, {true, 0, false}, {math.Inf(1), 0, false}, {math.NaN(), 0, false}, {math.MaxFloat64, 0, false},
	} {
		count, err := GetEmbeddingTokenConsumption(map[string]any{EmbeddingTokenConsumptionKey: tc.value})
		if count != tc.count || (err == nil) != tc.valid {
			t.Errorf("value %v returned %d, %v", tc.value, count, err)
		}
	}
	if count, err := GetEmbeddingTokenConsumption(nil); count != 0 || err != nil {
		t.Fatalf("missing key got %d, %v", count, err)
	}
}
