package utility

import (
	"encoding/json"
	"math"
	"reflect"
	"testing"
)

func TestNormalizePDFPages(t *testing.T) {
	rows := []any{[]any{4, json.Number("4")}, []any{int64(2), float64(2)}, []any{1, 2}, []any{1, 1}}
	before, _ := json.Marshal(rows)
	got, err := NormalizePDFPages(rows)
	if err != nil || !reflect.DeepEqual(got, [][]int{{1, 2}, {4, 4}}) {
		t.Fatalf("normalized = %#v, %v", got, err)
	}
	after, _ := json.Marshal(rows)
	if string(before) != string(after) {
		t.Fatal("mutated the supplied graph")
	}
	again, err := NormalizePDFPages(got)
	if err != nil || !reflect.DeepEqual(again, got) {
		t.Fatalf("not idempotent: %#v, %v", again, err)
	}
	again[0][0] = 9
	if got[0][0] != 1 {
		t.Fatal("shared range")
	}
	for _, empty := range []any{nil, []any{}, [][]int{}} {
		if ranges, err := NormalizePDFPages(empty); err != nil || ranges != nil {
			t.Fatalf("empty: %#v, %v", ranges, err)
		}
	}
	merged, err := NormalizePDFPages([][]int{{2, 3}, {1, 1}, {4, math.MaxInt}, {math.MaxInt, math.MaxInt}})
	if err != nil || !reflect.DeepEqual(merged, [][]int{{1, math.MaxInt}}) {
		t.Fatalf("adjacent: %#v, %v", merged, err)
	}
	for _, invalid := range []any{"1-2", 42, []any{nil}, []any{[]any{1, 2}, []any{2, 1}}, []any{[]any{1}}, [][]int{{1, 2, 3}}} {
		if ranges, err := NormalizePDFPages(invalid); err == nil || ranges != nil {
			t.Errorf("accepted %v: %v", invalid, ranges)
		}
	}
	for _, bad := range []any{0, -1, true, "2", 2.1, nil, math.Inf(1), math.NaN(), math.Exp2(63), json.Number("9223372036854775808")} {
		if ranges, err := NormalizePDFPages([]any{[]any{1, bad}}); err == nil || ranges != nil {
			t.Errorf("accepted invalid page %v: %v", bad, ranges)
		}
	}
}
