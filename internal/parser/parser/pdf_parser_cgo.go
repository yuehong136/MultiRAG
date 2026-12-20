//go:build cgo && pdf_native

package parser

import (
	"context"
	"errors"
	"fmt"

	deepdocpdf "multirag/internal/deepdoc/parser/pdf"
	deepdoctype "multirag/internal/deepdoc/parser/pdf/type"
)

func (p *PDFParser) ParseWithResult(filename string, data []byte) ParseResult {
	return p.ParseWithResultContext(context.Background(), filename, data)
}

// ParseWithResultContext propagates pipeline cancellation to page and OCR work.
func (p *PDFParser) ParseWithResultContext(ctx context.Context, filename string, data []byte) ParseResult {
	res := parsePDFWithDeepDoc(ctx, filename, data, func(ctx context.Context, data []byte, analyzer deepdoctype.DocAnalyzer) (*deepdoctype.ParseResult, error) {
		cfg := deepdoctype.DefaultParserConfig()
		cfg.SkipOCR = analyzer == nil
		return deepdocpdf.NewParser(cfg).Parse(ctx, data, analyzer)
	})
	if res.Err != nil && errors.Is(res.Err, deepdocpdf.ErrNoPDFData) {
		return ParseResult{Err: fmt.Errorf("%w: %s", ErrPDFEngineUnavailable, filename)}
	}
	if res.Err != nil && res.Err.Error() == "deepdoc/pdf: cgo required" {
		return ParseResult{Err: fmt.Errorf("%w: %s", ErrPDFEngineUnavailable, filename)}
	}
	return res
}
