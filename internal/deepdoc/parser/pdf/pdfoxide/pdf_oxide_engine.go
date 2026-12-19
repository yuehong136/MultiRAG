//go:build cgo && pdf_native

package pdfoxide

import (
	"image"

	"multirag/internal/deepdoc/parser/pdf/pdfium"
)

// Char represents a single character extracted from a PDF page.
type Char struct {
	X0, X1      float64
	Top, Bottom float64
	Text        string
	FontName    string
	FontSize    float64
	PageNumber  int
}

// Engine wraps pdf_oxide to extract chars and render pages.
type Engine struct {
	doc     *Document
	rawData []byte
}

// NewEngine opens a PDF from bytes and returns an Engine.
func NewEngine(pdfBytes []byte) (*Engine, error) {
	doc, err := OpenBytes(pdfBytes)
	if err != nil {
		return nil, err
	}
	return &Engine{doc: doc, rawData: pdfBytes}, nil
}

func (e *Engine) RawData() []byte { return e.rawData }

func (e *Engine) ExtractChars(pageNum int) ([]Char, error) {
	chars, err := e.doc.GetDedupePageChars(pageNum, 0.5)
	if err != nil {
		return nil, err
	}

	// Resolve inherited rotation and the visible rectangle from the same
	// page tree used for rendering, even with compressed or unordered objects.
	bounds, err := pdfium.PageGeometry(e.rawData, pageNum)
	if err != nil {
		return nil, err
	}
	_, rawHeight, err := e.doc.PageSize(pageNum)
	if err != nil {
		return nil, err
	}
	width, height := bounds.Right-bounds.Left, bounds.Top-bounds.Bottom
	result := make([]Char, len(chars))
	for i, c := range chars {
		x0, x1 := c.X0-bounds.Left, c.X1-bounds.Left
		top, bottom := c.Top-rawHeight+bounds.Top, c.Bottom-rawHeight+bounds.Top
		switch bounds.Rotation {
		case 90:
			x0, x1, top, bottom = height-bottom, height-top, x0, x1
		case 180:
			x0, x1, top, bottom = width-x1, width-x0, height-bottom, height-top
		case 270:
			x0, x1, top, bottom = top, bottom, width-x1, width-x0
		}
		result[i] = Char{
			X0: x0, X1: x1, Top: top, Bottom: bottom,
			Text: c.Text, FontName: c.Fontname, FontSize: c.Size,
			PageNumber: pageNum,
		}
	}
	return result, nil
}

// RenderPageImage uses pdfium for page rendering — pdfium correctly
// applies /Rotate so the output matches character coordinates and DLA.
// There is no pdf_oxide fallback because pdf_oxide does not apply
// /Rotate, producing images in a different coordinate space.
func (e *Engine) RenderPageImage(pageNum int, dpi float64) (image.Image, error) {
	return pdfium.RenderPage(e.rawData, pageNum, dpi)
}

func (e *Engine) RenderPage(pageNum int, dpi float64) ([]byte, error) {
	result, err := e.doc.RenderPage(pageNum, dpi)
	if err != nil {
		return nil, err
	}
	return result.Data, nil
}

// PageSize returns the effective page dimensions via pdfium, which
// correctly applies /Rotate.  pdf_oxide's own PageSize returns raw
// (unrotated) dimensions.
func (e *Engine) PageSize(pageNum int) (float64, float64, error) {
	w, h, err := pdfium.PageSize(e.rawData, pageNum)
	if err != nil {
		return e.doc.PageSize(pageNum)
	}
	return w, h, nil
}
func (e *Engine) PageCount() (int, error) { return e.doc.PageCount() }
func (e *Engine) Close() error            { e.doc.Close(); return nil }
