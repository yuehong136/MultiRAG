//go:build cgo && pdf_native

package parser

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"testing"
)

func TestPDFParser_ParseWithResult_CGOInvalidPDF(t *testing.T) {
	t.Setenv("DEEPDOC_URL", "")
	t.Setenv("OSSDEEPDOC_URL", "")

	pdf := NewPDFParser()
	res := pdf.ParseWithResult(t.Context(), "bad.pdf", []byte("not a valid pdf"))
	if res.Err == nil {
		t.Fatal("want parse error for invalid PDF bytes, got nil")
	}
}

func TestPDFParser_ParseWithResult_CGOEmpty(t *testing.T) {
	pdf := NewPDFParser()
	res := pdf.ParseWithResult(t.Context(), "empty.pdf", nil)
	if res.Err != nil {
		t.Fatalf("empty input: want nil err, got %v", res.Err)
	}
	if res.OutputFormat != "json" {
		t.Fatalf("OutputFormat = %q, want json", res.OutputFormat)
	}
	if got, want := res.File["name"], "empty.pdf"; got != want {
		t.Fatalf("File.name = %v, want %v", got, want)
	}
	if got := res.File["page_count"]; got != 0 {
		t.Fatalf("File.page_count = %v, want 0", got)
	}
	outline, ok := res.File["outline"].([]map[string]any)
	if !ok {
		t.Fatalf("File.outline type = %T, want []map[string]any", res.File["outline"])
	}
	if len(outline) != 0 {
		t.Fatalf("File.outline len = %d, want 0", len(outline))
	}
	if len(res.JSON) != 1 {
		t.Fatalf("JSON len = %d, want 1", len(res.JSON))
	}
	if text, _ := res.JSON[0]["text"].(string); strings.TrimSpace(text) != "" {
		t.Fatalf("JSON[0].text = %q, want empty", text)
	}
}

// A real, single-page PDF with an embedded text stream and no image or OCR.
func embeddedTextPDF() []byte {
	stream := "BT /F1 18 Tf 72 700 Td (Native PDF extraction) Tj ET"
	objects := []string{
		"<< /Type /Catalog /Pages 2 0 R >>",
		"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
		"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
		"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
		fmt.Sprintf("<< /Length %d >>\nstream\n%s\nendstream", len(stream), stream),
	}
	var file strings.Builder
	file.WriteString("%PDF-1.4\n")
	offsets := make([]int, len(objects))
	for i, obj := range objects {
		offsets[i] = file.Len()
		fmt.Fprintf(&file, "%d 0 obj\n%s\nendobj\n", i+1, obj)
	}
	xref := file.Len()
	fmt.Fprintf(&file, "xref\n0 %d\n0000000000 65535 f \n", len(objects)+1)
	for _, at := range offsets {
		fmt.Fprintf(&file, "%010d 00000 n \n", at)
	}
	fmt.Fprintf(&file, "trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n", len(objects)+1, xref)
	return []byte(file.String())
}

func TestPDFEmbeddedTextAndExplicitAnalyzerFailure(t *testing.T) {
	t.Setenv("DEEPDOC_URL", "")
	t.Setenv("OSSDEEPDOC_URL", "")
	p := NewPDFParser()
	data := embeddedTextPDF()
	parsed := p.ParseWithResult(t.Context(), "sample.pdf", data)
	if parsed.Err != nil || parsed.File["page_count"] != 1 || parsed.File["parse_method"] != "embedded_text" || !strings.Contains(fmt.Sprint(parsed.JSON), "Native PDF extraction") {
		t.Fatalf("native parse: %v %v %v", parsed.Err, parsed.File, parsed.JSON)
	}
	t.Setenv("DEEPDOC_URL", "invalid-address")
	if result := p.ParseWithResult(t.Context(), "sample.pdf", data); !errors.Is(result.Err, ErrPDFEngineUnavailable) || result.JSON != nil {
		t.Fatalf("invalid inference config must fail: %v", result.Err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if result := p.ParseWithResult(ctx, "sample.pdf", data); !errors.Is(result.Err, context.Canceled) {
		t.Fatalf("expected cancellation, got %v", result.Err)
	}
}
