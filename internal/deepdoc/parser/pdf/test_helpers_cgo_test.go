//go:build cgo && pdf_native

package pdf

import (
	"os"
	"path/filepath"
	"testing"

	"multirag/internal/common"
	inf "multirag/internal/deepdoc/parser/pdf/inference"
	pdf "multirag/internal/deepdoc/parser/pdf/type"
)

// ── Shared CGO test helpers ──────────────────────────────────────────────────
// These helpers were previously duplicated across multiple test files with
// different build tags (integration, manual). Consolidating them into one file
// with the //go:build cgo tag makes them available to all cgo-tagged tests.

// mustConnectInferenceClient requires a reachable OSS service.
func mustConnectInferenceClient(t *testing.T) *inf.Client {
	t.Helper()
	url := common.GetEnv(common.EnvOSSDeepDocURL)
	if url == "" {
		url = "http://localhost:9390"
	}
	client, err := inf.NewClient(url)
	if err != nil {
		t.Fatal(err)
	}
	if !client.Health() {
		t.Fatalf("OssDeepDoc not available at %s", url)
	}
	return client
}

func mustReadPDF(t *testing.T, name string) []byte {
	t.Helper()
	pdfPath := filepath.Join("testdata", "pdfs", name)
	data, err := os.ReadFile(pdfPath)
	if err != nil {
		t.Fatalf("read fixture %s: %v", name, err)
	}
	return data
}

// mustOpenEngine opens a PDF from testdata/pdfs/ and returns a pdf.PDFEngine.
func mustOpenEngine(t *testing.T, name string) pdf.PDFEngine {
	t.Helper()
	eng, err := NewEngine(mustReadPDF(t, name))
	if err != nil {
		t.Fatalf("open engine %s: %v", name, err)
	}
	return eng
}
