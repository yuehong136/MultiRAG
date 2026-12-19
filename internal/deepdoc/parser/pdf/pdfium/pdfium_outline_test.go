//go:build cgo && pdf_native

package pdfium

import (
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

// ── ExtractOutlines unit tests ────────────────────────────────────────

func TestExtractOutlines_Empty(t *testing.T) {
	// Create a minimal valid PDF without any outlines.
	minimal := []byte("%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n3 0 obj<</Type/Page/MediaBox[0 0 612 792]/Parent 2 0 R>>endobj\nxref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \ntrailer<</Size 4/Root 1 0 R>>\nstartxref\n190\n%%EOF")

	outlines := ExtractOutlines(minimal)
	if len(outlines) != 0 {
		t.Errorf("expected 0 outlines, got %d: %+v", len(outlines), outlines)
	}
}

func TestExtractOutlines_NilOrEmpty(t *testing.T) {
	if out := ExtractOutlines(nil); len(out) != 0 {
		t.Errorf("expected 0 outlines for nil, got %d", len(out))
	}
	if out := ExtractOutlines([]byte{}); len(out) != 0 {
		t.Errorf("expected 0 outlines for empty, got %d", len(out))
	}
}

func TestExtractOutlines_RealPDF(t *testing.T) {
	data, err := os.ReadFile(filepath.Join("..", "testdata", "pdfs", "03_multipage.pdf"))
	if err != nil {
		t.Fatal(err)
	}
	got := ExtractOutlines(data)
	want := []Outline{{"第一章", 0, 1}, {"Details", 1, 2}, {"Appendix", 0, 3}}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("bookmarks: got %+v, want %+v", got, want)
	}
}
