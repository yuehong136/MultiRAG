package pdf

import (
	"context"
	"errors"
	"image"
	"maps"
	"slices"
	"sync"
	"testing"

	pdf "multirag/internal/deepdoc/parser/pdf/type"
)

type pageSelectionEngine struct {
	*MockEngine
	mu       sync.Mutex
	read     []int
	rendered []int
}

func (e *pageSelectionEngine) ExtractChars(pg int) ([]pdf.TextChar, error) {
	e.mu.Lock()
	e.read = append(e.read, pg)
	e.mu.Unlock()
	return e.MockEngine.ExtractChars(pg)
}

func (e *pageSelectionEngine) RenderPageImage(pg int, dpi float64) (image.Image, error) {
	e.mu.Lock()
	e.rendered = append(e.rendered, pg)
	e.mu.Unlock()
	return e.MockEngine.RenderPageImage(pg, dpi)
}

func TestPageSelectionRestrictsReadsBeforeRendering(t *testing.T) {
	for _, tc := range []struct {
		ranges      [][]int
		first, last int
		want        []int
	}{
		{nil, 0, -1, []int{0, 1, 2, 3, 4}},
		{[][]int{}, 2, 3, []int{2, 3}},
		{[][]int{{4, 4}, {2, 2}, {1, 2}}, 0, -1, []int{0, 1, 3}},
		{[][]int{{1, 2}, {4, 99}}, 1, 3, []int{1, 3}},
		{[][]int{{6, 99}}, 0, -1, nil},
		{[][]int{{1, 1}}, 2, 4, nil},
	} {
		engine := &pageSelectionEngine{MockEngine: makeMultiPageEngine(5)}
		cfg := pdf.DefaultParserConfig()
		cfg.FromPage, cfg.ToPage, cfg.Pages = tc.first, tc.last, tc.ranges
		result, err := NewParser(cfg).ParseRaw(t.Context(), engine, nil)
		if err != nil {
			t.Fatal(err)
		}
		slices.Sort(engine.read)
		if !slices.Equal(engine.read, tc.want) || !slices.Equal(slices.Sorted(maps.Keys(result.PageHeight)), tc.want) {
			t.Fatal(tc, engine.read, result.PageHeight)
		}
		for _, page := range engine.rendered {
			if !slices.Contains(tc.want, page) {
				t.Fatal("unselected page rendered", page)
			}
		}
	}
	engine := &pageSelectionEngine{MockEngine: makeMultiPageEngine(5)}
	cfg := pdf.DefaultParserConfig()
	cfg.Pages = [][]int{{1, 2}, {4, 3}}
	parser := NewParser(cfg)
	if _, err := parser.ParseRaw(t.Context(), engine, nil); err == nil || len(engine.read) != 0 {
		t.Fatal(err, engine.read)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := parser.ParseRaw(ctx, engine, nil); !errors.Is(err, context.Canceled) || len(engine.read) != 0 {
		t.Fatal(err, engine.read)
	}
}
