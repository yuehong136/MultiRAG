//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

// Package io provides a PDF writer backed by signintech/gopdf.
//
// WritePDF renders the supplied content with gopdf. The writer registers a
// Latin font and, when available, a separate CJK fallback font, then switches
// fonts per text segment. This avoids the blank-page failure where ASCII text
// is sent through a CJK fallback font that does not expose ASCII glyphs.
package io

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"
	"unicode"

	"github.com/signintech/gopdf"
)

// PDFOptions is the public contract for the PDF writer.
type PDFOptions struct {
	FontSize       int
	HeaderText     string
	FooterText     string
	WatermarkText  string
	AddPageNumbers bool
	AddTimestamp   bool
	FontFamily     string
}

var ErrPDFFontNotConfigured = errors.New("PDF font not configured: install a TTF such as DejaVu Sans or Noto Sans CJK SC")

const (
	pdfLatinFontFamily = "MultiRAGLatin"
	pdfCJKFontFamily   = "MultiRAGCJK"
)

var defaultPDFLatinFontPaths = []string{
	"/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
	"/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
	"/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
	"/usr/share/fonts/truetype/freefont/FreeSans.ttf",
	"/System/Library/Fonts/Supplemental/Arial.ttf",
	"C:/Windows/Fonts/arial.ttf",
}

var defaultPDFCJKFontPaths = []string{
	"/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
	"/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttf",
	"/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
}

type pdfFontSet struct {
	latinFamily, cjkFamily string
	missing                *bool
}

// WritePDF renders the content to a PDF byte stream. Break lines by measured
// glyph width so a long source paragraph cannot run off the page.
func WritePDF(content string, opts PDFOptions) ([]byte, error) {
	if opts.FontSize <= 0 {
		opts.FontSize = 12
	}
	pdf := &gopdf.GoPdf{}
	pdf.Start(gopdf.Config{PageSize: *gopdf.PageSizeA4})
	fonts, err := ensurePDFFonts(pdf, opts.FontSize)
	if err != nil {
		return nil, err
	}
	const margin = 36.0
	const bodyTop = 72.0
	lineHeight := float64(opts.FontSize) * 1.5
	y := bodyTop
	pageNumber := 0
	newPage := func() error {
		if pageNumber > 0 {
			if err := drawFooter(pdf, fonts, opts, pageNumber); err != nil {
				return err
			}
		}
		pageNumber++
		pdf.AddPage()
		y = bodyTop
		if err := drawWatermark(pdf, fonts, opts); err != nil {
			return err
		}
		return drawHeader(pdf, fonts, opts)
	}
	if err := newPage(); err != nil {
		return nil, err
	}
	for _, line := range splitLines(content) {
		x := margin
		if y > 760 {
			if err := newPage(); err != nil {
				return nil, err
			}
		}
		for _, segment := range splitByPDFFont(strings.ReplaceAll(line, "\t", "    ")) {
			family := fonts.latinFamily
			if segment.cjk {
				family = fonts.cjkFamily
			}
			if err := pdf.SetFont(family, "", opts.FontSize); err != nil {
				return nil, err
			}
			start := 0
			pdf.SetXY(x, y)
			for i, r := range segment.text {
				width, err := pdf.MeasureTextWidth(string(r))
				if err != nil {
					return nil, err
				}
				if x+width > gopdf.PageSizeA4.W-margin && x > margin {
					if err := pdf.Text(segment.text[start:i]); err != nil {
						return nil, err
					}
					start = i
					x = margin
					y += lineHeight
					if y > 760 {
						if err := newPage(); err != nil {
							return nil, err
						}
						if err := pdf.SetFont(family, "", opts.FontSize); err != nil {
							return nil, err
						}
					}
					pdf.SetXY(x, y)
				}
				x += width
			}
			if err := pdf.Text(segment.text[start:]); err != nil {
				return nil, err
			}
		}
		y += lineHeight
	}
	if err := drawFooter(pdf, fonts, opts, pageNumber); err != nil {
		return nil, err
	}
	if *fonts.missing {
		return nil, fmt.Errorf("%w: the selected fonts do not contain all requested characters", ErrPDFFontNotConfigured)
	}
	return pdf.GetBytesPdfReturnErr()
}

func ensurePDFFonts(pdf *gopdf.GoPdf, size int) (pdfFontSet, error) {
	latinPath := resolvePDFLatinFontPath()
	if latinPath == "" {
		return pdfFontSet{}, ErrPDFFontNotConfigured
	}
	missing := false
	opt := gopdf.TtfOption{OnGlyphNotFound: func(r rune) { missing = true }}
	if err := pdf.AddTTFFontWithOption(pdfLatinFontFamily, latinPath, opt); err != nil {
		return pdfFontSet{}, fmt.Errorf("PDF: add latin font from %s: %w", latinPath, err)
	}
	if err := pdf.SetFont(pdfLatinFontFamily, "", size); err != nil {
		return pdfFontSet{}, fmt.Errorf("PDF: set latin font: %w", err)
	}

	fonts := pdfFontSet{missing: &missing, latinFamily: pdfLatinFontFamily, cjkFamily: pdfLatinFontFamily}
	cjkPath := resolvePDFCJKFontPath()
	if cjkPath == "" || cjkPath == latinPath {
		return fonts, nil
	}
	if err := pdf.AddTTFFontWithOption(pdfCJKFontFamily, cjkPath, opt); err != nil {
		return pdfFontSet{}, fmt.Errorf("PDF: add CJK font: %w", err)
	}
	if err := pdf.SetFont(pdfCJKFontFamily, "", size); err != nil {
		return pdfFontSet{}, fmt.Errorf("PDF: set CJK font: %w", err)
	}
	fonts.cjkFamily = pdfCJKFontFamily

	return fonts, nil
}

func resolvePDFLatinFontPath() string {
	return resolvePDFFontPath("MULTIRAG_PDF_LATIN_FONT_PATH", defaultPDFLatinFontPaths)
}

func resolvePDFCJKFontPath() string {
	if explicit := strings.TrimSpace(os.Getenv("MULTIRAG_PDF_FONT_PATH")); explicit != "" {
		return normalizeExistingFontPath(explicit)
	}
	return resolvePDFFontPath("MULTIRAG_PDF_CJK_FONT_PATH", defaultPDFCJKFontPaths)
}

func resolvePDFFontPath(envKey string, candidates []string) string {
	if explicit := strings.TrimSpace(os.Getenv(envKey)); explicit != "" {
		return normalizeExistingFontPath(explicit)
	}
	for _, candidate := range candidates {
		if path := normalizeExistingFontPath(candidate); path != "" {
			return path
		}
	}
	return ""
}

func normalizeExistingFontPath(candidate string) string {
	path := strings.TrimSpace(candidate)
	if path == "" {
		return ""
	}
	if !filepath.IsAbs(path) {
		if abs, err := filepath.Abs(path); err == nil {
			path = abs
		}
	}
	info, err := os.Stat(path)
	if err == nil && !info.IsDir() {
		return path
	}
	return ""
}

func drawHeader(pdf *gopdf.GoPdf, fonts pdfFontSet, opts PDFOptions) error {
	if opts.HeaderText == "" {
		return nil
	}
	size := overlayFontSize(opts)
	pdf.SetX(36)
	pdf.SetY(24)
	return drawPDFText(pdf, fonts, opts.HeaderText, size)
}

func drawFooter(pdf *gopdf.GoPdf, fonts pdfFontSet, opts PDFOptions, pageNumber int) error {
	if opts.FooterText == "" && !opts.AddTimestamp && !opts.AddPageNumbers {
		return nil
	}
	size := overlayFontSize(opts)
	pdf.SetX(36)
	pdf.SetY(800)
	parts := []string{}
	if opts.FooterText != "" {
		parts = append(parts, opts.FooterText)
	}
	if opts.AddTimestamp {
		parts = append(parts, time.Now().UTC().Format("2006-01-02 15:04"))
	}
	if opts.AddPageNumbers {
		parts = append(parts, fmt.Sprintf("Pages %d", pageNumber))
	}
	return drawPDFText(pdf, fonts, strings.Join(parts, " | "), size)
}

func drawWatermark(pdf *gopdf.GoPdf, fonts pdfFontSet, opts PDFOptions) error {
	if opts.WatermarkText == "" {
		return nil
	}
	pdf.SetTextColor(200, 200, 200)
	pdf.SetX(120)
	pdf.SetY(360)
	defer pdf.SetTextColor(0, 0, 0)
	return drawPDFText(pdf, fonts, opts.WatermarkText, 48)
}

func overlayFontSize(opts PDFOptions) int {
	size := opts.FontSize - 2
	if size < 1 {
		return 1
	}
	return size
}

func drawPDFText(pdf *gopdf.GoPdf, fonts pdfFontSet, text string, size int) error {
	if text == "" {
		return nil
	}
	for _, segment := range splitByPDFFont(text) {
		family := fonts.latinFamily
		if segment.cjk {
			family = fonts.cjkFamily
		}
		if err := pdf.SetFont(family, "", size); err != nil {
			return err
		}
		if err := pdf.Text(segment.text); err != nil {
			return err
		}
	}
	return nil
}

type pdfTextSegment struct {
	text string
	cjk  bool
}

func splitByPDFFont(text string) []pdfTextSegment {
	runes := []rune(text)
	if len(runes) == 0 {
		return nil
	}
	out := []pdfTextSegment{}
	start := 0
	current := needsCJKFont(runes[0])
	for i := 1; i < len(runes); i++ {
		next := needsCJKFont(runes[i])
		if next == current {
			continue
		}
		out = append(out, pdfTextSegment{text: string(runes[start:i]), cjk: current})
		start = i
		current = next
	}
	out = append(out, pdfTextSegment{text: string(runes[start:]), cjk: current})
	return out
}

func needsCJKFont(r rune) bool {
	return unicode.In(r, unicode.Han, unicode.Hangul, unicode.Hiragana, unicode.Katakana) ||
		(r >= 0x3000 && r <= 0x303f) ||
		(r >= 0xff00 && r <= 0xffef)
}

// splitLines is a conservative wrapper that splits on \n and
// preserves blank lines as empty strings.
func splitLines(content string) []string {
	if content == "" {
		return []string{""}
	}
	lines := strings.Split(content, "\n")
	for i, l := range lines {
		lines[i] = strings.TrimRight(l, "\r")
	}
	return lines
}
