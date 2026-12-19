//go:build cgo && pdf_native && integration

package parser

import (
	"strings"
	"testing"
)

// A scan without a text layer must yield words in both OCR paths.
func TestOCRMergeScannedPage(t *testing.T) {
	client := mustConnectOssDeepDoc(t)
	engine := mustOpenEngine(t, "scanned.pdf")
	defer engine.Close()
	img, err := engine.RenderPageImage(0, 216)
	if err != nil {
		t.Fatal(err)
	}
	detected, err := scanPageText(t.Context(), img, client, 0)
	if err != nil {
		t.Fatal(err)
	}
	merged := ocrMergeChars(t.Context(), img, nil, client, 0)
	for name, boxes := range map[string][]TextBox{"detected": detected, "merged": merged} {
		var words []string
		for _, box := range boxes {
			words = append(words, strings.ToLower(box.Text))
		}
		if !strings.Contains(strings.Join(words, " "), "quick brown fox") {
			t.Errorf("missing text in %s scan: %q", name, words)
		}
	}
}
