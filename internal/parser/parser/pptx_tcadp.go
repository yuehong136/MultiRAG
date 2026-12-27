package parser

import (
	"context"
	"fmt"
	"strings"

	"multirag/internal/utility"
)

// Slides keep the local Office parser unless TCADP was selected explicitly.
type slideParser struct {
	officeParser
	remote *tcadpConfig
}

func (p *slideParser) ConfigureFromSetup(setup map[string]any) {
	p.remote = nil
	if p.format == utility.FileTypePPTX {
		p.libType = DefaultOfficeBackend
		if setup["output_format"] == "json" {
			// Preserve actual slide boundaries for PresentationChunker.
			p.libType = Builtin
		}
	}
	method, _ := setup["parse_method"].(string)
	if normalizePDFParseMethod(method) != "tcadp" {
		return
	}
	value := func(key, def string) string {
		if v, ok := setup[key].(string); ok && v != "" {
			return v
		}
		return def
	}
	p.remote = &tcadpConfig{
		server: value("tcadp_apiserver", ""), apiKey: value("tcadp_api_key", ""),
		tableResult: value("table_result_type", "1"), markdownImage: value("markdown_image_response_type", "1"),
		outputFormat: value("output_format", "json"),
	}
}

func (p *slideParser) ParseWithResult(ctx context.Context, filename string, data []byte) ParseResult {
	if p.remote == nil {
		return p.officeParser.ParseWithResult(ctx, filename, data)
	}
	if p.remote.outputFormat != "json" {
		return ParseResult{Err: fmt.Errorf("parser: TCADP slides require JSON output")}
	}
	return parseTCADP(ctx, filename, data, strings.ToUpper(string(p.format)), *p.remote)
}
