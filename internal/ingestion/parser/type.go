// Package parser provides bounded local document text extraction.
package parser

import (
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
	Format   string `json:"format"`
	Text     string `json:"text"`
	Markdown string `json:"markdown"`
	Backend  string `json:"backend"`
}

// GetParser selects the backend for a detected local file type.
func GetParser(fileType utility.FileType, config map[string]string) (FileParser, error) {
	libType, ok := config["lib_type"]
	if !ok {
		return nil, fmt.Errorf("missing lib_type config")
	}
	for key := range config {
		if key != "lib_type" {
			return nil, fmt.Errorf("unknown parser configuration %q", key)
		}
	}
	switch fileType {
	case utility.FileTypePPTX:
		return NewPPTXParser(libType)
	case utility.FileTypePPT:
		return NewPPTParser(libType)
	case utility.FileTypeXLSX:
		return NewXLSXParser(libType)
	case utility.FileTypeXLS:
		return NewXLSParser(libType)
	case utility.FileTypeDOCX:
		return NewDOCXParser(libType)
	case utility.FileTypeDOC:
		return NewDOCParser(libType)
	case utility.FileTypeHTML:
		return NewHTMLParser(Official)
	case utility.FileTypeMarkdown:
		return NewMarkdownParser(GoMarkdown)
	default:
		return nil, fmt.Errorf("%w: file type %s", ErrUnsupported, fileType)
	}
}

// FileParser parses a local document using its selected backend.
type FileParser interface {
	Parse(filename string, data []byte) error
	String() string
}

type officeParser struct {
	format  utility.FileType
	libType string
	builtin func(*officeArchive) (*Result, error)
	result  *Result
}

func newOfficeParser(format utility.FileType, libType string, builtin func(*officeArchive) (*Result, error)) (officeParser, error) {
	if libType != OfficeOxide && !(libType == Builtin && builtin != nil) {
		return officeParser{}, fmt.Errorf("%w: library %q for %s", ErrUnsupported, libType, format)
	}
	return officeParser{format: format, libType: libType, builtin: builtin}, nil
}

func (p *officeParser) Parse(_ string, data []byte) error {
	p.result = nil
	if len(data) == 0 || len(data) > MaxDocumentBytes {
		return fmt.Errorf("document size must be 1..%d bytes", MaxDocumentBytes)
	}
	if p.libType == OfficeOxide {
		result, err := parseOfficeOxide(string(p.format), data)
		if err != nil {
			return err
		}
		p.result = result
		return nil
	}

	archive, err := openOfficeArchive(data)
	if err != nil {
		return err
	}
	result, err := p.builtin(archive)
	if err != nil {
		return err
	}
	result.Format, result.Backend = string(p.format), p.libType
	p.result = result
	return nil
}

func (p *officeParser) Result() *Result {
	return p.result
}

func (p *officeParser) String() string {
	return strings.ToUpper(string(p.format)) + "Parser"
}
