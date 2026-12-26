package parser

import (
	"context"
	"encoding/json"
	"encoding/xml"
	"fmt"
	"math"
	"strconv"
	"strings"

	"multirag/internal/utility"
)

type XLSXParser struct {
	table map[string]any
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
	p.table = tableSetup(setup)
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
		if p.table != nil {
			backend.libType = Builtin
			backend.builtin = func(a *officeArchive) (*Result, error) {
				return readXLSX(a, p.table)
			}
			result := backend.ParseWithResult(filename, data)
			if result.Err == nil {
				result.OutputFormat = "json"
				result.JSON = result.Office.tableRows
			}
			return result
		}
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
	return readXLSX(a, nil)
}

type xlsxCell struct {
	Ref    string     `xml:"r,attr"`
	Type   string     `xml:"t,attr"`
	Value  string     `xml:"v"`
	Inline richString `xml:"is"`
}

type xlsxRow struct {
	Ref   string     `xml:"r,attr"`
	Cells []xlsxCell `xml:"c"`
}

func readXLSX(a *officeArchive, setup map[string]any) (*Result, error) {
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
	projected := make([]map[string]any, 0)
	var sharedText []string
	if setup != nil {
		for _, item := range shared.Items {
			sharedText = append(sharedText, item.text())
		}
	}
	remainingCells := maxTableCells
	for sheetIndex, sheet := range workbook.Sheets {
		target, err := resolvePart(a, rels, sheet.ID, "xl", "worksheet")
		if err != nil {
			return nil, err
		}
		var content struct {
			XMLName xml.Name  `xml:"worksheet"`
			Rows    []xlsxRow `xml:"sheetData>row"`
		}
		if err := a.decode(target, &content); err != nil {
			return nil, err
		}
		if setup != nil {
			items, err := xlsxTableRows(content.Rows, sharedText, sheetIndex, setup, &remainingCells)
			if err != nil {
				return nil, err
			}
			for _, item := range items {
				encoded, err := json.Marshal(item)
				if err != nil || len(encoded) > a.outputRemaining {
					return nil, fmt.Errorf("Office cumulative output size exceeds limit")
				}
				a.outputRemaining -= len(encoded)
			}
			projected = append(projected, items...)
			continue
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
	if setup != nil {
		return &Result{tableRows: projected}, nil
	}
	return &Result{Text: plain.String(), Markdown: markdown.String(), sheets: sheets}, nil
}

// xlsxTableRows retains a row's physical position without expanding missing
// rows. Only a present row's occupied span is materialized, under a workbook
// budget independent of the coordinate limits.
func xlsxTableRows(source []xlsxRow, shared []string, sheetIndex int, setup map[string]any, remainingCells *int) ([]map[string]any, error) {
	var rows [][]any
	var indices []int
	last := 0
	remainingText := maxExpandedBytes
	for _, row := range source {
		number := last + 1
		if row.Ref != "" {
			n, err := strconv.Atoi(row.Ref)
			if err != nil || n <= last || n > maxTableRows {
				return nil, fmt.Errorf("invalid XLSX row reference")
			}
			number = n
		}
		if len(row.Cells) > maxTableColumns {
			return nil, fmt.Errorf("too many XLSX columns")
		}
		var values []any
		for i, cell := range row.Cells {
			col := len(values) + 1
			if cell.Ref != "" {
				x, y, err := xlsxCellPosition(cell.Ref)
				if err != nil {
					return nil, err
				}
				if i == 0 && row.Ref == "" {
					number = y
				}
				if y != number || x < col {
					return nil, fmt.Errorf("out-of-order XLSX cell reference")
				}
				col = x
			}
			growth := col - len(values)
			if col > maxTableColumns || growth > *remainingCells {
				return nil, fmt.Errorf("XLSX cell span exceeds worksheet limits")
			}
			*remainingCells -= growth
			value, err := cell.scalar(shared)
			if err != nil {
				return nil, err
			}
			if text, ok := value.(string); ok {
				remainingText -= len(text)
				if remainingText < 0 {
					return nil, fmt.Errorf("XLSX shared string expansion exceeds limit")
				}
			}
			values = append(values, make([]any, growth)...)
			values[col-1] = value
		}
		if number <= last || number > maxTableRows {
			return nil, fmt.Errorf("invalid XLSX row position")
		}
		last = number
		if len(values) > 0 {
			rows = append(rows, values)
			indices = append(indices, number-1)
		}
	}
	return tableRows(rows, sheetIndex, setup, indices...)
}

// A1 coordinates are one-based. Reject invalid spans before slice allocation.
func xlsxCellPosition(ref string) (int, int, error) {
	column, i := 0, 0
	for i < len(ref) && ref[i] >= 'A' && ref[i] <= 'Z' {
		column = column*26 + int(ref[i]-'A') + 1
		if column > maxTableColumns {
			return 0, 0, fmt.Errorf("invalid XLSX column reference")
		}
		i++
	}
	row, err := strconv.Atoi(ref[i:])
	if err != nil || column == 0 || row < 1 || row > maxTableRows {
		return 0, 0, fmt.Errorf("invalid XLSX cell reference")
	}
	return column, row, nil
}

func (cell xlsxCell) scalar(shared []string) (any, error) {
	switch cell.Type {
	case "s":
		i, err := strconv.Atoi(cell.Value)
		if err != nil || i < 0 || i >= len(shared) {
			return nil, fmt.Errorf("invalid XLSX shared string index")
		}
		return shared[i], nil
	case "inlineStr":
		return cell.Inline.text(), nil
	case "str", "d":
		return cell.Value, nil
	case "b":
		switch cell.Value {
		case "1", "true":
			return true, nil
		case "0", "false":
			return false, nil
		}
	case "", "n":
		if n, err := strconv.ParseInt(cell.Value, 10, 64); err == nil {
			// The chunk schema round-trips JSON numbers through float64.
			if n > 1<<53-1 || n < -(1<<53-1) {
				return cell.Value, nil
			}
			return n, nil
		}
		if v, err := strconv.ParseFloat(cell.Value, 64); err == nil && !math.IsNaN(v) && !math.IsInf(v, 0) {
			if !strings.ContainsAny(cell.Value, ".eE") {
				return cell.Value, nil
			}
			return v, nil
		}
	}
	// Ignore error cells and formulas with no cached result.
	return nil, nil
}
