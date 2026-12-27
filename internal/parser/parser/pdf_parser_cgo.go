//go:build cgo && pdf_native

package parser

import (
	"context"
	"errors"
	"fmt"

	deepdocpdf "multirag/internal/deepdoc/parser/pdf"
	deepdoctype "multirag/internal/deepdoc/parser/pdf/type"
)

func (p *PDFParser) parseDeepDoc(ctx context.Context, filename string, data []byte) ParseResult {
	cfg := deepdoctype.DefaultParserConfig()
	cfg.Pages = p.Pages

	res := parsePDFWithDeepDocOptions(ctx, filename, data, pdfPostProcessOptions{
		outputFormat:       p.OutputFormat,
		zoom:               cfg.Zoom,
		enableMultiColumn:  p.EnableMultiColumn,
		flattenMediaToText: p.FlattenMediaToText,
		removeTOC:          p.RemoveTOC,
		removeHeaderFooter: p.RemoveHeaderFooter,
	}, func(ctx context.Context, data []byte, analyzer deepdoctype.DocAnalyzer) (*deepdoctype.ParseResult, error) {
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
