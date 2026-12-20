//go:build !cgo || !pdf_native

package parser

import (
	"context"
	"fmt"
)

func parsePDFWithPlainText(ctx context.Context, filename string, data []byte, parser *PDFParser) ParseResult {
	if len(data) == 0 {
		return emptyPDFResult(filename)
	}
	return ParseResult{Err: fmt.Errorf("%w: %s", ErrPDFEngineUnavailable, filename)}
}
