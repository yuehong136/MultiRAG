//go:build cgo && pdf_native

package component

import (
	"bytes"
	"context"
	"encoding/base64"
	"fmt"
	"image/png"

	deepdocpdf "multirag/internal/deepdoc/parser/pdf"
	"multirag/internal/utility"
)

const pdfVisionZoom = 3.0

func defaultRenderPDFVisionPages(ctx context.Context, binary []byte, pages [][]int, visit func(pdfVisionPage) error) error {
	engine, err := deepdocpdf.NewEngine(binary)
	if err != nil {
		return err
	}
	defer engine.Close()

	pageCount, err := engine.PageCount()
	if err != nil {
		return err
	}
	if pageCount == 0 {
		return fmt.Errorf("PDF contains no pages")
	}
	indexes, err := utility.PDFPageIndexes(pages, 0, pageCount-1)
	if err != nil {
		return err
	}
	for _, pageIdx := range indexes {
		if err := ctx.Err(); err != nil {
			return err
		}
		img, err := deepdocpdf.RenderPageToImage(engine, pageIdx)
		if err != nil {
			return fmt.Errorf("page %d: %w", pageIdx+1, err)
		}
		var buf bytes.Buffer
		if err := png.Encode(&buf, img); err != nil {
			return fmt.Errorf("page %d encode png: %w", pageIdx+1, err)
		}
		bounds := img.Bounds()
		if err := visit(pdfVisionPage{
			PageNumber: pageIdx + 1,
			WidthPts:   float64(bounds.Dx()) / pdfVisionZoom,
			HeightPts:  float64(bounds.Dy()) / pdfVisionZoom,
			ImageURL:   "data:image/png;base64," + base64.StdEncoding.EncodeToString(buf.Bytes()),
		}); err != nil {
			return err
		}
	}
	return nil
}
