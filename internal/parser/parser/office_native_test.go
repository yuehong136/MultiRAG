//go:build office_oxide

package parser

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"multirag/internal/testsupport"
	"multirag/internal/utility"
)

func TestOfficeNativeExtraction(t *testing.T) {
	testsupport.NewCase(t)
	fixtures := os.Getenv("MULTIRAG_OFFICE_FIXTURES")
	if fixtures == "" {
		t.Fatal("native extraction requires registered MULTIRAG_OFFICE_FIXTURES")
	}
	for _, name := range []string{"sample.docx", "sample.xlsx", "sample.pptx", "sample.xls", "sample.ppt", "sample.doc"} {
		data, err := os.ReadFile(filepath.Join(fixtures, name))
		if err != nil {
			t.Fatal(err)
		}
		kind := utility.GetFileType(name)
		p, err := GetParser(kind)
		if err != nil {
			t.Fatal(err)
		}
		parsed := p.ParseWithResult(name, data)
		if parsed.Err != nil || parsed.Office == nil {
			t.Errorf("%s extraction failed: %v", name, parsed.Err)
			continue
		}
		result := parsed.Office
		if result.Format != string(kind) || parsed.File["format"] != string(kind) || parsed.File["name"] != name {
			t.Errorf("%s: native format %q, file metadata %v", name, result.Format, parsed.File)
		}
		if strings.TrimSpace(result.Text) == "" || strings.TrimSpace(result.Markdown) == "" || result.Backend != OfficeOxide {
			t.Errorf("%s empty native output: %#v", name, result)
		}
		t.Logf("%s: format=%s text_bytes=%d markdown_bytes=%d", name, result.Format, len(result.Text), len(result.Markdown))
	}
}
