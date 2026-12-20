// Package testpdf creates small PDFs for native parser and ingestion tests.
package testpdf

import (
	"fmt"
	"strings"
)

// Build creates one page per ASCII string with an embedded text layer.
func Build(pages ...string) []byte {
	objects := []string{"<< /Type /Catalog /Pages 2 0 R >>", "", "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"}
	var refs []string
	escape := strings.NewReplacer("\\", "\\\\", "(", "\\(", ")", "\\)")
	for _, page := range pages {
		var stream strings.Builder
		stream.WriteString("BT /F1 12 Tf 56 740 Td\n")
		for line := range strings.SplitSeq(page, "\n") {
			fmt.Fprintf(&stream, "(%s) Tj 0 -24 Td\n", escape.Replace(line))
		}
		stream.WriteString("ET\n")
		n := len(objects) + 1
		refs = append(refs, fmt.Sprintf("%d 0 R", n))
		objects = append(objects, fmt.Sprintf("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>", n+1),
			fmt.Sprintf("<< /Length %d >>\nstream\n%sendstream", stream.Len(), stream.String()))
	}
	objects[1] = fmt.Sprintf("<< /Type /Pages /Count %d /Kids [%s] >>", len(refs), strings.Join(refs, " "))
	var pdf, xref strings.Builder
	pdf.WriteString("%PDF-1.4\n")
	fmt.Fprintf(&xref, "xref\n0 %d\n0000000000 65535 f \n", len(objects)+1)
	for i, obj := range objects {
		fmt.Fprintf(&xref, "%010d 00000 n \n", pdf.Len())
		fmt.Fprintf(&pdf, "%d 0 obj\n%s\nendobj\n", i+1, obj)
	}
	start := pdf.Len()
	pdf.WriteString(xref.String())
	fmt.Fprintf(&pdf, "trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n", len(objects)+1, start)
	return []byte(pdf.String())
}
