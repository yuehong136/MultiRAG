package tree

import (
	"errors"
	"math"
	"sort"
)

// watershed gives consecutive labels to the contiguous spans separated by
// strictly weaker adjacent links. Never split a tie to fill the ratio cap.
func watershed(embeddings [][]float64, quantile, ratio float64) ([]int, error) {
	n := len(embeddings)
	for _, v := range embeddings {
		if len(v) == 0 || len(v) != len(embeddings[0]) {
			return nil, errors.New("tree: invalid vector dimensions")
		}
		for _, n := range v {
			if math.IsNaN(n) || math.IsInf(n, 0) {
				return nil, errors.New("tree: non-finite vector")
			}
		}
	}
	switch {
	case n == 0:
		return nil, errors.New("tree: watershed requires at least one embedding")
	case n == 1:
		return []int{0}, nil
	case n == 2:
		return []int{0, 0}, nil
	}

	// L2-normalize so the dot product equals cosine similarity.
	normalized := normalizeRows(embeddings)

	// Adjacent cosine similarities (n-1 pairs).
	adj := make([]float64, n-1)
	for i := 0; i < n-1; i++ {
		adj[i] = dot(normalized[i], normalized[i+1])
	}

	ordered := append([]float64(nil), adj...)
	sort.Float64s(ordered)
	pct := min(99, max(1, math.RoundToEven(100*quantile)))
	threshold := percentile(ordered, pct)
	cap := max(1, int(math.RoundToEven(float64(n)*ratio)))
	if cap < len(ordered) {
		threshold = min(threshold, ordered[cap-1])
	}
	labels := make([]int, n)
	clusterID := 0
	for i := 1; i < n; i++ {
		if adj[i-1] >= threshold {
			labels[i] = clusterID
		} else {
			clusterID++
			labels[i] = clusterID
		}
	}
	return labels, nil
}

// normalizeRows returns a copy of rows with each row L2-normalized. Zero rows
// are left unchanged (their dot products are zero) so they cannot produce NaN.
func normalizeRows(rows [][]float64) [][]float64 {
	out := make([][]float64, len(rows))
	for i, r := range rows {
		scale := 0.0
		for _, v := range r {
			scale = max(scale, math.Abs(v))
		}
		row := make([]float64, len(r))
		if scale > 0 {
			norm := 0.0
			for j, v := range r {
				row[j] = v / scale
				norm += row[j] * row[j]
			}
			norm = math.Sqrt(norm)
			for j := range row {
				row[j] /= norm
			}
		}
		out[i] = row
	}
	return out
}

func dot(a, b []float64) float64 {
	var s float64
	for i := range a {
		s += a[i] * b[i]
	}
	return s
}

// percentile returns the p-th percentile of values using linear interpolation,
// matching numpy's default. p is clamped to [0,100].
func percentile(values []float64, p float64) float64 {
	if len(values) == 0 {
		return 0
	}
	cp := values
	if p < 0 {
		p = 0
	}
	if p > 100 {
		p = 100
	}
	rank := (p / 100.0) * float64(len(cp)-1)
	lo := int(math.Floor(rank))
	hi := int(math.Ceil(rank))
	if lo == hi {
		return cp[lo]
	}
	frac := rank - float64(lo)
	return cp[lo] + (cp[hi]-cp[lo])*frac
}
