package tree

import (
	"math"
	"testing"
)

// cosEmbeddings places points on the unit circle so that the cosine similarity
// between consecutive points equals sims[i]. It lets tests assert exact
// watershed cut points from a known similarity profile.
func cosEmbeddings(sims []float64) [][]float64 {
	angles := make([]float64, len(sims)+1)
	for i, c := range sims {
		if c > 1 {
			c = 1
		}
		if c < -1 {
			c = -1
		}
		angles[i+1] = angles[i] + math.Acos(c)
	}
	emb := make([][]float64, len(angles))
	for i, a := range angles {
		emb[i] = []float64{math.Cos(a), math.Sin(a)}
	}
	return emb
}

func uniqueCount(labels []int) int {
	seen := map[int]struct{}{}
	for _, l := range labels {
		seen[l] = struct{}{}
	}
	return len(seen)
}

func TestWatershedEdgeCases(t *testing.T) {
	if _, err := watershed(nil, .3, .5); err == nil {
		t.Fatalf("expected error for empty input")
	}
	labels, err := watershed([][]float64{{1, 0}}, .3, .5)
	if err != nil || len(labels) != 1 || labels[0] != 0 {
		t.Fatalf("n=1: got %v err %v", labels, err)
	}
	// n=2: a single link has no strictly weaker peer.
	labels, err = watershed([][]float64{{1, 0}, {0, 1}}, .3, .5)
	if err != nil || len(labels) != 2 || labels[0] != 0 || labels[1] != 0 {
		t.Fatalf("n=2: got %v err %v", labels, err)
	}
}

func TestWatershedPercentileAndRatio(t *testing.T) {
	emb := cosEmbeddings([]float64{0.2, 0.4, 0.6, 0.8})
	for _, tc := range []struct {
		q, r float64
		want int
	}{
		{0, 1, 2}, {0.25, 1, 2}, {0.5, 1, 3}, {1, 1, 4}, {1, 0, 1}, {0.5, 0.5, 2}, {1, 0.7, 4},
	} {
		labels, err := watershed(emb, tc.q, tc.r)
		if err != nil || uniqueCount(labels) != tc.want {
			t.Fatal(tc, labels, err)
		}
	}
	for _, tied := range [][][]float64{
		{{0, 0}, {0, 0}, {0, 0}}, {{1, 0}, {0, 1}, {1, 0}, {1, 0}}, {{1e300, 1e300}, {1, 1}, {2, 2}},
	} {
		labels, err := watershed(tied, 1, 0.5)
		if err != nil || uniqueCount(labels) != 1 {
			t.Fatal(labels, err)
		}
	}
	for _, bad := range [][][]float64{{{}}, {{1}, {1, 2}}, {{math.NaN()}}, {{math.Inf(-1)}}} {
		if _, err := watershed(bad, 0.3, 0.5); err == nil {
			t.Fatal(bad)
		}
	}
}

func TestWatershedDeterministic(t *testing.T) {
	emb := cosEmbeddings([]float64{0.1, 0.9, 0.2, 0.8, 0.3})
	a, err := watershed(emb, .3, .5)
	if err != nil {
		t.Fatal(err)
	}
	b, err := watershed(emb, .3, .5)
	if err != nil {
		t.Fatal(err)
	}
	for i := range a {
		if a[i] != b[i] {
			t.Fatalf("non-deterministic at %d: %v vs %v", i, a, b)
		}
	}
}

func TestWatershedScaleInvariant(t *testing.T) {
	emb := cosEmbeddings([]float64{0.2, 0.4, 0.6, 0.8})
	scaled := make([][]float64, len(emb))
	for i, r := range emb {
		scaled[i] = []float64{r[0] * 5, r[1] * 5}
	}
	a, _ := watershed(emb, .5, 1)
	b, _ := watershed(scaled, .5, 1)
	for i := range a {
		if a[i] != b[i] {
			t.Fatalf("scale changed labels at %d: %v vs %v", i, a, b)
		}
	}
}
