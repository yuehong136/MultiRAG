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
		parsed := p.ParseWithResult(t.Context(), name, data)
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
		if name == "sample.ppt" {
			// Old native releases returned document properties instead of slide text.
			body, err := os.ReadFile(filepath.Join(fixtures, "sample.ppt.txt"))
			if err != nil {
				t.Fatal(err)
			}
			want := strings.Join(strings.Fields(string(body)), " ")
			if want == "" || strings.Join(strings.Fields(result.Text), " ") != want {
				t.Errorf("PPT plain text should contain only the slide body (%d bytes, expected %d)", len(result.Text), len(want))
			}
			for _, line := range strings.Split(strings.TrimSpace(string(body)), "\n") {
				if !strings.Contains(result.Markdown, strings.TrimSpace(line)) {
					t.Error("PPT Markdown lost slide text")
				}
			}
		}
		t.Logf("%s: format=%s text_bytes=%d markdown_bytes=%d", name, result.Format, len(result.Text), len(result.Markdown))
	}
}
