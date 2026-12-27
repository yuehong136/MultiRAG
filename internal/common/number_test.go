package common

import (
	"math"
	"testing"
)

func TestCoalesceInt(t *testing.T) {
	if got := CoalesceInt(nil, 30); got != 30 {
		t.Fatalf("missing size returned %d", got)
	}
	for _, tc := range []struct{ value, want int }{{-2, 30}, {0, 30}, {1, 1}, {99, 99}} {
		if got := CoalesceInt(&tc.value, 30); got != tc.want {
			t.Errorf("CoalesceInt(%d, 30) = %d, want %d", tc.value, got, tc.want)
		}
	}
}

func TestIsZeroVector(t *testing.T) {
	for _, tc := range []struct {
		v    []float64
		want bool
	}{
		{nil, true}, {[]float64{}, true}, {[]float64{0, math.Copysign(0, -1)}, true},
		{[]float64{0, -1, 0}, false}, {[]float64{0, math.SmallestNonzeroFloat64}, false},
	} {
		if got := IsZeroVector(tc.v); got != tc.want {
			t.Errorf("IsZeroVector(%v) = %t, want %t", tc.v, got, tc.want)
		}
	}
}
