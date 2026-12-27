package utility

import (
	"cmp"
	"encoding/json"
	"fmt"
	"math"
	"slices"
)

// NormalizePDFPages returns independent one-based, inclusive ranges, or nil
// to parse all pages. A single malformed pair invalidates the selection.
func NormalizePDFPages(raw any) ([][]int, error) {
	var ranges [][]int
	switch rows := raw.(type) {
	case nil:
		return nil, nil
	case [][]int:
		for _, pair := range rows {
			if len(pair) != 2 || pair[0] < 1 || pair[1] < pair[0] {
				return nil, fmt.Errorf("pages must contain ordered positive [from, to] pairs")
			}
			ranges = append(ranges, slices.Clone(pair))
		}
	case []any:
		for _, row := range rows {
			pair, ok := row.([]any)
			if !ok || len(pair) != 2 {
				return nil, fmt.Errorf("pages must contain [from, to] pairs")
			}
			start, end := pdfPageNumber(pair[0]), pdfPageNumber(pair[1])
			if start < 1 || end < start {
				return nil, fmt.Errorf("pages must contain ordered positive integer page numbers")
			}
			ranges = append(ranges, []int{start, end})
		}
	default:
		return nil, fmt.Errorf("pages must be a list of [from, to] pairs")
	}
	slices.SortFunc(ranges, func(a, b []int) int { return cmp.Compare(a[0], b[0]) })
	merged := ranges[:0]
	for _, pair := range ranges {
		if n := len(merged); n > 0 && pair[0]-1 <= merged[n-1][1] {
			merged[n-1][1] = max(merged[n-1][1], pair[1])
		} else {
			merged = append(merged, pair)
		}
	}
	return merged, nil
}

// Zero is never a valid page number.
func pdfPageNumber(raw any) int {
	switch n := raw.(type) {
	case int:
		return n
	case int64:
		if n > 0 && n <= math.MaxInt {
			return int(n)
		}
	case json.Number:
		if value, err := n.Int64(); err == nil {
			return pdfPageNumber(value)
		}
		if value, err := n.Float64(); err == nil {
			return pdfPageNumber(value)
		}
	case float64:
		if n > 0 && n < float64(math.MaxInt)+1 && n == math.Trunc(n) {
			return int(n)
		}
	}
	return 0
}

// PDFPageIndexes intersects one-based inclusive ranges with the zero-based
// inclusive slice of a document assigned to this task. It never expands an
// unbounded request beyond the physical pages in that slice.
func PDFPageIndexes(ranges [][]int, first, last int) ([]int, error) {
	selected, err := NormalizePDFPages(ranges)
	if err != nil {
		return nil, err
	}
	if first < 0 || last < first {
		return nil, nil
	}
	if len(selected) == 0 {
		pages := make([]int, last-first+1)
		for i := range pages {
			pages[i] = first + i
		}
		return pages, nil
	}
	var pages []int
	for _, pair := range selected {
		end := min(pair[1]-1, last)
		for pg := max(pair[0]-1, first); pg <= end; pg++ {
			pages = append(pages, pg)
		}
	}
	return pages, nil
}
