package common

import (
	"math"
	"testing"
)

func TestAlmostEqual64(t *testing.T) {
	for _, tc := range []struct {
		a, b  float64
		equal bool
	}{
		{0, 0, true}, {1e-9, 0, true}, {-1e-9, 0, true}, {math.Nextafter(1e-9, 1), 0, false}, {7, 7.0001, false},
		{math.NaN(), 0, false}, {math.Inf(1), math.Inf(1), false}, {math.Inf(-1), 0, false},
	} {
		if AlmostEqual64(tc.a, tc.b) != tc.equal || AlmostEqual64(tc.b, tc.a) != tc.equal {
			t.Errorf("AlmostEqual64(%v,%v) want %v", tc.a, tc.b, tc.equal)
		}
	}
}
