//go:build cgo && pdf_native

package parser

import (
	"fmt"
	"reflect"
	"strings"
	"testing"

	"multirag/internal/parser/testpdf"
)

func TestPDFParserSelectedPagesPreserveNumbers(t *testing.T) {
	t.Setenv("DEEPDOC_URL", "")
	t.Setenv("OSSDEEPDOC_URL", "")
	data := testpdf.Build("First alpha", "Second beta", "Skipped gamma", "Fourth delta", "Skipped omega")
	for _, method := range []string{"plain_text", "DeepDOC"} {
		t.Run(method, func(t *testing.T) {
			p := NewPDFParser()
			p.ConfigureFromSetup(map[string]any{"parse_method": method, "pages": []any{[]any{4, 4}, []any{1, 2}, []any{2, 2}}})
			result := p.ParseWithResult(t.Context(), "pages.pdf", data)
			if result.Err != nil {
				t.Fatal(result.Err)
			}
			var numbers []int
			for _, item := range result.JSON {
				n, ok := item["page_number"].(int)
				if !ok || strings.Contains(fmt.Sprint(item["text"]), "Skipped") || (method == "DeepDOC" && (firstPageNumber(item["positions"]) != n || firstPageNumber(item["_pdf_positions"]) != n)) {
					t.Fatalf("unexpected page %v: %s", item["page_number"], item["text"])
				}
				if len(numbers) == 0 || numbers[len(numbers)-1] != n {
					numbers = append(numbers, n)
				}
			}
			if !reflect.DeepEqual(numbers, []int{1, 2, 4}) {
				t.Fatalf("selected pages = %v", numbers)
			}
			p.ConfigureFromSetup(map[string]any{"output_format": "markdown", "pages": [][]int{{4, 8}}})
			markdown := p.ParseWithResult(t.Context(), "pages.pdf", data)
			if markdown.Err != nil || !strings.Contains(markdown.Markdown, "Fourth") || strings.Contains(markdown.Markdown, "First") {
				t.Fatalf("markdown=%q err=%v", markdown.Markdown, markdown.Err)
			}
			p.ConfigureFromSetup(map[string]any{"output_format": "json", "pages": [][]int{{6, 10}}})
			empty := p.ParseWithResult(t.Context(), "pages.pdf", data)
			if empty.Err != nil || len(empty.JSON) != 0 {
				t.Fatalf("out of range: got %d, %v", len(empty.JSON), empty.Err)
			}
			p.ConfigureFromSetup(map[string]any{"pages": []any{}})
			all := p.ParseWithResult(t.Context(), "pages.pdf", data)
			if all.Err != nil || len(all.JSON) != 5 {
				t.Fatalf("empty selection: got %d, %v", len(all.JSON), all.Err)
			}
			for i, item := range all.JSON {
				if item["page_number"] != i+1 {
					t.Fatal(i, item["page_number"])
				}
			}
		})
	}
}
