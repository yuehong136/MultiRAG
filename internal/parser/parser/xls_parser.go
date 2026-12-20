package parser

import (
	"context"
	"fmt"
	"multirag/internal/utility"
)

type XLSParser struct {
	officeParser
	ParseMethod                    string
	OutputFormat                   string
	TCADPAPIServer                 string
	TCADPAPIKey                    string
	TCADPTableResultType           string
	TCADPMarkdownImageResponseType string
}

func NewXLSParser() *XLSParser {
	return &XLSParser{officeParser: officeParser{format: utility.FileTypeXLS, libType: OfficeOxide, builtin: nil}}
}
func (p *XLSParser) ConfigureFromSetup(setup map[string]any) {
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

func (p *XLSParser) ParseWithResult(filename string, data []byte) ParseResult {
	return p.ParseWithResultContext(context.Background(), filename, data)
}

func (p *XLSParser) ParseWithResultContext(ctx context.Context, filename string, data []byte) ParseResult {
	method := normalizeXLSXParseMethod(p.ParseMethod)
	switch method {
	case "tcadp":
		return parseSpreadsheetWithTCADP(ctx,
			filename, data, "XLS",
			p.TCADPAPIServer, p.TCADPAPIKey,
			p.TCADPTableResultType, p.TCADPMarkdownImageResponseType,
			p.OutputFormat,
		)
	case "", "excelize":
		return spreadsheetResult(p.officeParser.ParseWithResult(filename, data), p.OutputFormat)
	default:
		return ParseResult{Err: fmt.Errorf("unsupported spreadsheet parse method: %q", p.ParseMethod)}
	}
}
