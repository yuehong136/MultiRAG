//go:build cgo && pdf_native

package document

import (
	"multirag/internal/deepdoc/parser/pdf/pdfoxide"
)

func compressedPDFPageCount(data []byte) int64 {
	pages, err := pdfoxide.TotalPageNumber("", data)
	if err != nil {
		return 0
	}
	return int64(pages)
}
