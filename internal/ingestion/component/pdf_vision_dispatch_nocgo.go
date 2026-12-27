//go:build !cgo || !pdf_native

package component

import (
	"context"
	"fmt"
)

func defaultRenderPDFVisionPages(context.Context, []byte, [][]int, func(pdfVisionPage) error) error {
	return fmt.Errorf("tenant-aware PDF IMAGE2TEXT backend requires cgo and pdf_native rendering support")
}
