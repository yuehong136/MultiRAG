//go:build cgo && pdf_native && integration

package pdf

import (
	"strings"
	"testing"

	pdf "multirag/internal/deepdoc/parser/pdf/type"
)

// A scan without a text layer must yield words in both OCR paths.
func TestOCRMergeScannedPage(t *testing.T) {
	client := mustConnectInferenceClient(t)
	engine := mustOpenEngine(t, "scanned.pdf")
	defer engine.Close()
	img, err := engine.RenderPageImage(0, 216)
	if err != nil {
		t.Fatal(err)
	}
	detected := newTestParser().ocrDetectAndRecognize(t.Context(), img, client, 0, "scan")
	if err != nil {
		t.Fatal(err)
	}
	merged := newTestParser().ocrMergeChars(t.Context(), img, nil, client, 0)
	for name, boxes := range map[string][]pdf.TextBox{"detected": detected, "merged": merged} {
		var words []string
		for _, box := range boxes {
			words = append(words, strings.ToLower(box.Text))
		}
		if !strings.Contains(strings.Join(words, " "), "quick brown fox") {
			t.Errorf("missing text in %s scan: %q", name, words)
		}
	}
}
