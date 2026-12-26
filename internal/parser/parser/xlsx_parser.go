package parser

import (
	"context"
	"encoding/xml"
	"fmt"
	"strconv"
	"strings"

	"multirag/internal/utility"
)

type XLSXParser struct {
	officeParser
	ParseMethod                    string
	OutputFormat                   string
	TCADPAPIServer                 string
	TCADPAPIKey                    string
	TCADPTableResultType           string
	TCADPMarkdownImageResponseType string
}

func NewXLSXParser() *XLSXParser {
	return &XLSXParser{officeParser: officeParser{format: utility.FileTypeXLSX, libType: DefaultOfficeBackend, builtin: parseXLSX}}
}
func (p *XLSXParser) ConfigureFromSetup(setup map[string]any) {
	if p == nil || setup == nil {
		return
	}
	if v, ok := setup["parse_method"].(string); ok && v != "" {
		p.ParseMethod = v
	}
	if v, ok := setup["output_format"].(string); ok && v != "" {
		p.OutputFormat = v
	}
	if v, ok := setup["tcadp_apiserver"].(string); ok && v != "" {
		p.TCADPAPIServer = v
	}
	if v, ok := setup["tcadp_api_key"].(string); ok {
		p.TCADPAPIKey = v
	}
	if v, ok := setup["table_result_type"].(string); ok && v != "" {
		p.TCADPTableResultType = v
	}
	if v, ok := setup["markdown_image_response_type"].(string); ok && v != "" {
		p.TCADPMarkdownImageResponseType = v
	}
}

func normalizeXLSXParseMethod(raw string) string {
	method := strings.ToLower(strings.TrimSpace(raw))
	// A shared dataset setup can carry a PDF method into the spreadsheet
	// branch. Only TCADP has a spreadsheet endpoint of its own.
	pdfMethod := normalizePDFParseMethod(strings.TrimSuffix(method, " parser"))
	if pdfMethod == "tcadp" {
		return "tcadp"
	}
	if _, ok := supportedPDFParseMethods[pdfMethod]; ok {
		return ""
	}
	return method
}

func (p *XLSXParser) ParseWithResult(filename string, data []byte) ParseResult {
	return p.ParseWithResultContext(context.Background(), filename, data)
}

func (p *XLSXParser) ParseWithResultContext(ctx context.Context, filename string, data []byte) ParseResult {
	method := normalizeXLSXParseMethod(p.ParseMethod)
	switch method {
	case "tcadp":
		return parseSpreadsheetWithTCADP(ctx,
			filename, data, "XLSX",
			p.TCADPAPIServer, p.TCADPAPIKey,
			p.TCADPTableResultType, p.TCADPMarkdownImageResponseType,
			p.OutputFormat,
		)
	case "", "excelize":
		backend := p.officeParser
		if p.OutputFormat == "html" {
			// The built-in reader retains cell boundaries; the native Office
			// backend only exposes a flattened Markdown string.
			backend.libType = Builtin
		}
		return spreadsheetResult(backend.ParseWithResult(filename, data), p.OutputFormat)
	default:
		return ParseResult{Err: fmt.Errorf("unsupported spreadsheet parse method: %q", p.ParseMethod)}
	}
}

func spreadsheetResult(result ParseResult, format string) ParseResult {
	if result.Err != nil || format != "html" || result.Office == nil || len(result.Office.sheets) == 0 {
		return result
	}
	var out strings.Builder
	for _, sheet := range result.Office.sheets {
		out.WriteString(recordsToHTMLTableChunks(sheet, csvDefaultChunkRows))
	}
	result.OutputFormat = "html"
	result.HTML = out.String()
	result.Markdown = ""
	return result
}

type richString struct {
	Text string `xml:"t"`
	Runs []struct {
		Text string `xml:"t"`
	} `xml:"r"`
}

func (s richString) text() string {
	var b strings.Builder
	b.WriteString(s.Text)
	for _, r := range s.Runs {
		b.WriteString(r.Text)
	}
	return b.String()
}
func parseXLSX(a *officeArchive) (*Result, error) {
	var workbook struct {
		XMLName xml.Name `xml:"workbook"`
		Sheets  []struct {
			Name string `xml:"name,attr"`
			ID   string `xml:"http://schemas.openxmlformats.org/officeDocument/2006/relationships id,attr"`
		} `xml:"sheets>sheet"`
	}
	if err := a.decode("xl/workbook.xml", &workbook); err != nil {
		return nil, err
	}
	var rels relationships
	if err := a.decode("xl/_rels/workbook.xml.rels", &rels); err != nil {
		return nil, err
	}
	var shared struct {
		XMLName xml.Name     `xml:"sst"`
		Items   []richString `xml:"si"`
	}
	if a.files["xl/sharedStrings.xml"] != nil {
		if err := a.decode("xl/sharedStrings.xml", &shared); err != nil {
			return nil, err
		}
	}
	var plain, markdown strings.Builder
	sheetCount := 0
	var sheets [][][]string
	for _, sheet := range workbook.Sheets {
		target, err := resolvePart(a, rels, sheet.ID, "xl", "worksheet")
		if err != nil {
			return nil, err
		}
		var content struct {
			XMLName xml.Name `xml:"worksheet"`
			Rows    []struct {
				Cells []struct {
					Ref    string     `xml:"r,attr"`
					Type   string     `xml:"t,attr"`
					Value  string     `xml:"v"`
					Inline richString `xml:"is"`
				} `xml:"c"`
			} `xml:"sheetData>row"`
		}
		if err := a.decode(target, &content); err != nil {
			return nil, err
		}
		if sheetCount > 0 {
			if err := a.emit(&plain, "\n\n"); err != nil {
				return nil, err
			}
			if err := a.emit(&markdown, "\n\n"); err != nil {
				return nil, err
			}
		}
		if err := a.emit(&plain, sheet.Name, "\n"); err != nil {
			return nil, err
		}
		if err := a.emit(&markdown, "## ", sheet.Name, "\n\n"); err != nil {
			return nil, err
		}
		var rows [][]string
		for rowIndex, row := range content.Rows {
			if rowIndex > 0 {
				if err := a.emit(&plain, "\n"); err != nil {
					return nil, err
				}
				if err := a.emit(&markdown, "\n"); err != nil {
					return nil, err
				}
			}
			values := make([]string, 0, len(row.Cells))
			for cellIndex, cell := range row.Cells {
				value := cell.Value
				switch cell.Type {
				case "s":
					i, err := strconv.Atoi(value)
					if err != nil || i < 0 || i >= len(shared.Items) {
						return nil, fmt.Errorf("invalid XLSX shared string index")
					}
					value = shared.Items[i].text()
				case "inlineStr":
					value = cell.Inline.text()
				}
				values = append(values, value)
				if cellIndex > 0 {
					if err := a.emit(&plain, "\t"); err != nil {
						return nil, err
					}
					if err := a.emit(&markdown, "\t"); err != nil {
						return nil, err
					}
				}
				if err := a.emit(&plain, cell.Ref, "=", value); err != nil {
					return nil, err
				}
				if err := a.emit(&markdown, cell.Ref, "=", value); err != nil {
					return nil, err
				}
			}
			if len(values) > 0 {
				rows = append(rows, values)
			}
		}
		if len(rows) > 0 {
			sheets = append(sheets, rows)
		}
		sheetCount++
	}
	return &Result{Text: plain.String(), Markdown: markdown.String(), sheets: sheets}, nil
}
