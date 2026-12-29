package common

import (
	"fmt"
	"math"
	"math/rand/v2"
	"slices"
	"sort"
	"sync"
	"testing"
)

func TestMemStoreMatrixMatchesScalarAfterMutations(t *testing.T) {
	store := NewMemStore()
	store.Add(Product{ID: "first"})
	store.Add(Product{ID: "empty"})
	store.Upsert(Product{ID: "first", Vector: []float32{0, 0}})
	store.Delete("empty")
	r := rand.New(rand.NewPCG(12, 34))
	for i := range 73 {
		row := Product{ID: fmt.Sprint(i), Vector: make([]float32, 1+i%7)}
		for j := range row.Vector {
			row.Vector[j] = r.Float32()*2 - 1
		}
		store.Add(row)
	}
	store.Delete("17")
	store.Delete("2")
	store.Upsert(Product{ID: "4", Vector: []float32{0, 1}})
	for dim := 1; dim <= 8; dim++ {
		q := make([]float32, dim)
		for i := range q {
			q[i] = float32(i + 1)
		}
		for _, threshold := range []float64{0, .33, .8} {
			var want []Hit
			for i, p := range store.Snapshot() {
				if len(p.Vector) != len(q) || l2Norm(p.Vector) == 0 {
					continue
				}
				dot := 0.0
				for j, x := range q {
					dot += float64(x) * float64(p.Vector[j])
				}
				score := dot / (l2Norm(p.Vector) * l2Norm(q))
				if threshold <= 0 || score >= threshold {
					want = append(want, Hit{Index: i, ID: p.ID, Score: score})
				}
			}
			sort.SliceStable(want, func(i, j int) bool { return want[i].Score > want[j].Score })
			got := store.TopK(q, 0, threshold)
			if len(got) != len(want) {
				t.Fatalf("dim %d hits %v, want %v", dim, got, want)
			}
			for j, h := range got {
				if want[j].ID != h.ID || h.Index != want[j].Index || math.Abs(want[j].Score-h.Score) > 1e-12 {
					t.Fatal(h, want[j])
				}
			}
			idx, score := store.bestMatchLocked(q, threshold)
			if len(want) == 0 && idx != -1 || len(want) > 0 && (idx != want[0].Index || math.Abs(score-want[0].Score) > 1e-12) {
				t.Fatal(idx, score, want)
			}
		}
	}
	for _, row := range store.Snapshot() {
		store.Delete(row.ID)
	}
	if store.matDense != nil || store.cols != 0 || len(store.matData) != 0 {
		t.Fatal("matrix retained after final deletion")
	}
}

func TestMemStoreConcurrentReadersAndIdentity(t *testing.T) {
	store := NewMemStore()
	store.Add(Product{ID: "first", Vector: []float32{1, 0}})
	store.Add(Product{ID: "second", Vector: []float32{0, 1}})
	action, err := store.DedupeAdd(Product{ID: "third", Vector: []float32{1, 0}}, .9, func(p Product, score float64) (KeepAction, Product, error) {
		if p.ID != "first" || score != 1 {
			t.Fatal(p, score)
		}
		store.Delete("first")
		return KeepMerge, p, nil
	})
	if err != nil || action != KeepAdd || store.TopK([]float32{1, 0}, 1, 0)[0].ID != "third" {
		t.Fatal(action, err)
	}
	var group sync.WaitGroup
	for i := range 8 {
		group.Go(func() {
			for j := range 100 {
				key := fmt.Sprintf("worker-%d", i)
				store.Upsert(Product{ID: key, Vector: []float32{1, -1, float32(j)}})
				hits := store.TopK([]float32{0, 1}, 1, 0)
				if len(hits) != 1 || hits[0].ID != "second" {
					t.Error(hits)
				}
				store.Delete(key)
			}
		})
	}
	group.Wait()
	if !slices.Equal(store.Snapshot()[0].Vector, []float32{0, 1}) {
		t.Fatal("concurrent updates changed the wrong row")
	}
}

func BenchmarkMemStoreTopK(b *testing.B) {
	store := NewMemStore()
	vec := make([]float32, 768)
	for i := range 512 {
		vec[i] = 1
		store.Add(Product{ID: fmt.Sprint(i), Vector: vec})
	}
	b.ReportAllocs()
	b.ResetTimer()
	for b.Loop() {
		store.TopK(vec, 8, .1)
	}
}
