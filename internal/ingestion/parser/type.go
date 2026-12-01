// Package parser provides bounded local document text extraction.
package parser

import (
	"errors"
	"fmt"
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

// GetParser selects a local tree parser for the detected file type.
func GetParser(fileType utility.FileType, config map[string]string) (FileParser, error) {
	if _, ok := config["lib_type"]; !ok {
		return nil, fmt.Errorf("missing lib_type config")
	}
	switch fileType {
	case utility.FileTypeHTML:
		return NewHTMLParser(Official)
	case utility.FileTypeMarkdown:
		return NewMarkdownParser(GoMarkdown)
	default:
		return nil, fmt.Errorf("%w: file type %s", ErrUnsupported, fileType)
	}
}

// FileParser parses a document and prints its tree.
type FileParser interface {
	Parse(filename string, data []byte) error
	String() string
}

// Parse selects a real backend from config. No fallback silently ignores options.
func Parse(filename string, data []byte, config map[string]string) (*Result, error) {
	if len(data) == 0 || len(data) > MaxDocumentBytes {
		return nil, fmt.Errorf("document size must be 1..%d bytes", MaxDocumentBytes)
	}
	for key := range config {
		if key != "lib_type" {
			return nil, fmt.Errorf("unknown parser configuration %q", key)
		}
	}
	backend := config["lib_type"]
	if backend == "" {
		return nil, fmt.Errorf("missing lib_type config")
	}
	format := utility.GetFileExtension(filename)
	switch backend {
	case Builtin:
		if format != "docx" && format != "pptx" && format != "xlsx" {
			return nil, fmt.Errorf("%w: builtin %s", ErrUnsupported, format)
		}
		archive, err := openOfficeArchive(data)
		if err != nil {
			return nil, err
		}
		var result *Result
		switch format {
		case "docx":
			result, err = parseDOCX(archive)
		case "pptx":
			result, err = parsePPTX(archive)
		case "xlsx":
			result, err = parseXLSX(archive)
		default:
			return nil, fmt.Errorf("%w: builtin %s", ErrUnsupported, format)
		}
		if err != nil {
			return nil, err
		}
		result.Format, result.Backend = format, backend
		return result, nil
	case OfficeOxide:
		switch format {
		case "doc", "docx", "xls", "ppt", "pptx", "xlsx":
			return parseOfficeOxide(format, data)
		default:
			return nil, fmt.Errorf("%w: office_oxide %s", ErrUnsupported, format)
		}
	default:
		return nil, fmt.Errorf("%w: library %q", ErrUnsupported, backend)
	}
}
