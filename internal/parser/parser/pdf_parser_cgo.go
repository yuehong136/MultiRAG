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
	cfg := deepdoctype.DefaultParserConfig()
	cfg.SkipOCR = false
	parser := deepdocpdf.NewParser(cfg)
	res := parsePDFWithDeepDoc(context.Background(), filename, data, parser.Parse)
	if res.Err != nil && errors.Is(res.Err, deepdocpdf.ErrNoPDFData) {
		return ParseResult{Err: fmt.Errorf("%w: %s", ErrPDFEngineUnavailable, filename)}
	}
	if res.Err != nil && res.Err.Error() == "deepdoc/pdf: cgo required" {
		return ParseResult{Err: fmt.Errorf("%w: %s", ErrPDFEngineUnavailable, filename)}
	}
	return res
}
