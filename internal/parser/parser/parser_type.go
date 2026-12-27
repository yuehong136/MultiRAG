// Package parser provides bounded local document text extraction.
package parser

import (
	"context"
	"errors"
	"fmt"
	"strings"

	"multirag/internal/utility"
)

const MaxDocumentBytes = 32 << 20
const Builtin = "builtin"
const OfficeOxide = "office_oxide"

var ErrUnsupported = errors.New("unsupported local parser")

// Result carries the extracted Office text and Markdown.
type Result struct {
	Format    string   `json:"format"`
	Text      string   `json:"text"`
	Markdown  string   `json:"markdown"`
	Backend   string   `json:"backend"`
	Slides    []string `json:"-"`
	sheets    [][][]string
	tableRows []map[string]any
}

// GetParser returns the ParseResultProducer for the given file type.
// Each format picks a single backend — the Python dispatcher does
// not pass any lib_type knob for these families, so the Go side
// mirrors that with one constructor per format. Constructors mirror
// the NewPDFParser shape (no error return): none of them have inputs
// that could fail, so the error slot is dead weight.
func GetParser(fileType utility.FileType) (ParseResultProducer, error) {
	switch fileType {
	case utility.FileTypePPTX:
		return NewPPTXParser(), nil
	case utility.FileTypePPT:
		return NewPPTParser(), nil
	case utility.FileTypeXLSX:
		return NewXLSXParser(), nil
	case utility.FileTypeXLS:
		return NewXLSParser(), nil
	case utility.FileTypeCSV:
		return NewCSVParser(), nil
	case utility.FileTypeDOCX:
		return NewDOCXParser(), nil
	case utility.FileTypeDOC:
		return NewDOCParser(), nil
	case utility.FileTypePDF:
		return NewPDFParser(), nil
	case utility.FileTypeHTML:
		return NewHTMLParser(), nil
	case utility.FileTypeMarkdown:
		return NewMarkdownParser(GoMarkdown)
	case utility.FileTypeTXT:
		return NewTextParser(), nil
	case utility.FileTypeEPUB:
		return NewEPUBParser(), nil
	case utility.FileTypeJSON:
		return NewJSONParser(), nil
	case utility.FileTypeEMAIL:
		return NewEmailParser(), nil
	case utility.FileTypeVISUAL:
		return NewPictureParser(), nil
	case utility.FileTypeAURAL:
		return NewAudioParser(), nil
	default:
		return nil, fmt.Errorf("%w: file type %s", ErrUnsupported, fileType)
	}
}

// FileParser parses a local document using its selected backend.
type officeParser struct {
	format  utility.FileType
	libType string
	builtin func(*officeArchive) (*Result, error)
}

func (p *officeParser) parse(data []byte) (*Result, error) {
	if len(data) == 0 || len(data) > MaxDocumentBytes {
		return nil, fmt.Errorf("document size must be 1..%d bytes", MaxDocumentBytes)
	}
	if p.libType == OfficeOxide {
		return parseOfficeOxide(string(p.format), data)
	}
	archive, err := openOfficeArchive(data)
	if err != nil {
		return nil, err
	}
	result, err := p.builtin(archive)
	if err != nil {
		return nil, err
	}
	result.Format, result.Backend = string(p.format), p.libType
	return result, nil
}
func (p *officeParser) ParseWithResult(ctx context.Context, filename string, data []byte) ParseResult {
	if err := ctx.Err(); err != nil {
		return ParseResult{Err: err}
	}

	result, err := p.parse(data)
	if err != nil {
		return ParseResult{Err: err}
	}
	return ParseResult{OutputFormat: "markdown", Markdown: result.Markdown, Office: result, File: map[string]any{"name": filename, "format": result.Format, "backend": result.Backend}}
}
func (p *officeParser) String() string {
	return strings.ToUpper(string(p.format)) + "Parser"
}
