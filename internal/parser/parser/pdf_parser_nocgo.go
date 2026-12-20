//go:build !cgo || !pdf_native

package parser

import (
	"context"
	"fmt"
)

func (p *PDFParser) parseDeepDoc(ctx context.Context, filename string, data []byte) ParseResult {
	if len(data) == 0 {
		return emptyPDFResult(filename)
	}
	return ParseResult{
		Err: fmt.Errorf("%w: %s", ErrPDFEngineUnavailable, filename),
	}
}
