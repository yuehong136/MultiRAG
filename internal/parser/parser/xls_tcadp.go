package parser

import "context"

func parseSpreadsheetWithTCADP(ctx context.Context, filename string, data []byte, fileType string, tcadpAPIServer, tcadpAPIKey, tableResultType, markdownImageResponseType string, outputFormat string) ParseResult {
	return parseTCADP(ctx, filename, data, fileType, tcadpConfig{server: tcadpAPIServer, apiKey: tcadpAPIKey, tableResult: tableResultType, markdownImage: markdownImageResponseType, outputFormat: outputFormat})
}
