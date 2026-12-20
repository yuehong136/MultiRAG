//go:build cgo && pdf_native

package pdf

import (
	"context"
	"reflect"
	"testing"

	pdf "multirag/internal/deepdoc/parser/pdf/type"
)

// Exercise both native bindings with deterministic local inference.
func TestParser_NativePageOrder(t *testing.T) {
	checkNativePageOrder(t, &MockDocAnalyzer{Healthy: true})
}

func checkNativePageOrder(t *testing.T, client pdf.DocAnalyzer) {
	t.Helper()
	fixtures := []string{
		"03_multipage.pdf",
		"06_table_content.pdf",
		"07_mixed_content.pdf",
		"19_multipage_chunk.pdf",
	}

	runParse := func(t *testing.T, name string, poolSize int) *pdf.ParseResult {
		t.Helper()
		setPoolSize(t, poolSize)
		p := NewParser(pdf.DefaultParserConfig())
		result, err := p.Parse(context.Background(), mustReadPDF(t, name), client)
		if err != nil {
			t.Fatalf("fixture=%s poolSize=%d: Parse: %v", name, poolSize, err)
		}
		t.Cleanup(func() { result.Close() })
		return result
	}

	for _, name := range fixtures {
		t.Run(name, func(t *testing.T) {
			baseline := runParse(t, name, 1)
			parallel := runParse(t, name, 4)

			if !reflect.DeepEqual(stableSections(baseline.Sections), stableSections(parallel.Sections)) {
				t.Fatalf("fixture=%s: Sections diverged between poolSize=1 and poolSize=4", name)
			}
			if !reflect.DeepEqual(stableTables(baseline.Tables), stableTables(parallel.Tables)) {
				t.Fatalf("fixture=%s: Tables diverged between poolSize=1 and poolSize=4", name)
			}
			if !reflect.DeepEqual(baseline.Metrics, parallel.Metrics) {
				t.Fatalf("fixture=%s: Metrics diverged: %#v vs %#v", name, baseline.Metrics, parallel.Metrics)
			}
			if !reflect.DeepEqual(baseline.PageHeight, parallel.PageHeight) {
				t.Fatalf("fixture=%s: PageHeight diverged between poolSize=1 and poolSize=4", name)
			}
		})
	}
}
