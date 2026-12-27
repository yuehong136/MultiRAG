//go:build cgo && pdf_native

package pagespdfiumtest

import (
	"maps"
	"slices"
	"testing"

	deepdoc "multirag/internal/deepdoc/parser/pdf"
	"multirag/internal/deepdoc/parser/pdf/pdfium"
	pdf "multirag/internal/deepdoc/parser/pdf/type"
	"multirag/internal/parser/testpdf"
)

func TestSelectedPageRendering(t *testing.T) {
	data := testpdf.Build("First alpha", "Second beta", "Skipped gamma", "Fourth delta", "Skipped omega")
	engine, err := deepdoc.NewEngine(data)
	if err != nil {
		t.Fatal(err)
	}
	config := pdf.DefaultParserConfig()
	config.Pages, config.SkipOCR = [][]int{{4, 4}, {1, 2}}, true
	result, err := deepdoc.NewParser(config).ParseRaw(t.Context(), engine, nil)
	if err != nil {
		_ = engine.Close()
		t.Fatal(err)
	}
	defer result.Close()
	indexes := slices.Sorted(maps.Keys(result.PageHeight))
	if !slices.Equal(indexes, []int{0, 1, 3}) {
		t.Fatal(indexes)
	}
	for _, i := range indexes {
		width, height, err := pdfium.PageSize(data, i)
		if err != nil || width <= 0 || height <= 0 || result.PageHeight[i] != height || result.PageWidth[i] != width {
			t.Fatal(i, width, height, err, result.PageHeight, result.PageWidth)
		}
		image, err := pdfium.RenderPage(data, i, 72)
		if err != nil || float64(image.Rect.Dx()) != width || float64(image.Rect.Dy()) != height {
			t.Fatal(i, err)
		}
	}
}
