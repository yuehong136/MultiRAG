package parser

import (
	"archive/zip"
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"strings"

	"multirag/internal/common"
	"multirag/internal/utility"
)

func parsePDFWithTCADP(ctx context.Context, filename string, data []byte, parser *PDFParser) ParseResult {
	return parseTCADP(ctx, filename, data, "PDF", tcadpConfig{
		server: parser.TCADPAPIServer, apiKey: parser.TCADPAPIKey,
		tableResult: parser.TCADPTableResultType, markdownImage: parser.TCADPMarkdownImageResponseType,
		outputFormat: parser.OutputFormat,
	})
}

type tcadpConfig struct {
	server, apiKey, tableResult, markdownImage, outputFormat string
}

// All file types use identical authentication, download and bounded ZIP handling.
func parseTCADP(ctx context.Context, filename string, data []byte, fileType string, cfg tcadpConfig) ParseResult {
	if err := ctx.Err(); err != nil {
		return ParseResult{Err: err}
	}
	if len(data) == 0 {
		return emptyPDFResult(filename)
	}
	baseURL := strings.TrimSpace(cfg.server)
	if baseURL == "" {
		baseURL = strings.TrimSpace(common.GetEnv(common.EnvTCADPAPIServer))
	}
	if baseURL == "" {
		return ParseResult{Err: fmt.Errorf("parser: TCADP requires tcadp_apiserver or TCADP_APISERVER")}
	}
	apiKey := strings.TrimSpace(cfg.apiKey)
	if strings.TrimSpace(apiKey) == "" && strings.TrimSpace(cfg.server) == "" {
		apiKey = strings.TrimSpace(common.GetEnv(common.EnvTCADPAPIKey))
	}
	requestBody := map[string]any{
		"file_type":              fileType,
		"file_base64":            base64.StdEncoding.EncodeToString(data),
		"file_start_page_number": 1,
		"file_end_page_number":   1000,
		"config": map[string]any{
			"TableResultType":           cfg.tableResult,
			"MarkdownImageResponseType": cfg.markdownImage,
		},
	}
	client := pdfHTTPClient(baseURL, common.GetEnv(common.EnvTCADPAPIServer))
	resp, err := postPDFJSON(ctx, client, strings.TrimRight(baseURL, "/")+"/reconstruct_document", bearer(apiKey), requestBody)
	if err != nil {
		return ParseResult{Err: fmt.Errorf("parser: TCADP submit: %w", err)}
	}
	defer resp.Body.Close()
	raw, err := readPDFBody(resp.Body)
	if err != nil {
		return ParseResult{Err: fmt.Errorf("parser: TCADP read submit: %w", err)}
	}
	if resp.StatusCode >= 300 {
		return ParseResult{Err: fmt.Errorf("parser: TCADP HTTP %d", resp.StatusCode)}
	}
	var payload struct {
		DocumentRecognizeResultURL string `json:"DocumentRecognizeResultUrl"`
	}
	if err := json.Unmarshal(raw, &payload); err != nil {
		return ParseResult{Err: fmt.Errorf("parser: TCADP decode submit: %w", err)}
	}
	if payload.DocumentRecognizeResultURL == "" {
		return ParseResult{Err: fmt.Errorf("parser: TCADP returned no DocumentRecognizeResultUrl")}
	}
	downloadReq, err := http.NewRequestWithContext(ctx, http.MethodGet, payload.DocumentRecognizeResultURL, nil)
	if err != nil {
		return ParseResult{Err: fmt.Errorf("parser: invalid TCADP result URL")}
	}
	origin, _ := url.Parse(baseURL)
	if origin != nil && strings.EqualFold(origin.Host, downloadReq.URL.Host) && origin.Scheme == downloadReq.URL.Scheme && downloadReq.URL.User == nil {
		if auth := bearer(apiKey); auth != "" {
			downloadReq.Header.Set("Authorization", auth)
		}
	} else {
		host, ip, err := utility.AssertURLSafe(ctx, payload.DocumentRecognizeResultURL)
		if err != nil {
			return ParseResult{Err: fmt.Errorf("parser: unsafe TCADP result URL")}
		}
		client = utility.PinnedHTTPClient(host, ip, pdfHTTPTimeout)
		defer client.CloseIdleConnections()
	}
	downloadResp, err := doPDFRequest(client, downloadReq)
	if err != nil {
		return ParseResult{Err: fmt.Errorf("parser: TCADP download: %w", err)}
	}
	defer downloadResp.Body.Close()
	if downloadResp.StatusCode >= 300 {
		return ParseResult{Err: fmt.Errorf("parser: TCADP download HTTP %d", downloadResp.StatusCode)}
	}
	zipBytes, err := readPDFBody(downloadResp.Body)
	if err != nil {
		return ParseResult{Err: fmt.Errorf("parser: TCADP read zip: %w", err)}
	}
	items, pageCount, err := tcadpItemsFromZip(zipBytes)
	if err != nil {
		return ParseResult{Err: err}
	}
	return pdfItemsToResult(filename, items, cfg.outputFormat, pageCount)
}

func tcadpItemsFromZip(zipBytes []byte) ([]map[string]any, int, error) {
	reader, err := zip.NewReader(bytes.NewReader(zipBytes), int64(len(zipBytes)))
	if err != nil {
		return nil, 0, fmt.Errorf("parser: TCADP zip: %w", err)
	}
	items := make([]map[string]any, 0)
	pageCount := 0
	remaining := uint64(maxPDFResponseBytes)
	for _, file := range reader.File {
		if file.UncompressedSize64 > remaining {
			return nil, 0, fmt.Errorf("parser: TCADP result too large")
		}
		remaining -= file.UncompressedSize64
		if strings.HasSuffix(file.Name, ".md") {
			rc, err := file.Open()
			if err != nil {
				return nil, 0, err
			}
			body, err := readPDFBody(rc)
			rc.Close()
			if err != nil {
				return nil, 0, err
			}
			items = append(items, map[string]any{"text": strings.TrimSpace(string(body)), "doc_type_kwd": "text", "layout": "text"})
			if strings.TrimSpace(string(body)) != "" && pageCount == 0 {
				pageCount = 1
			}
			continue
		}
		if !strings.HasSuffix(file.Name, ".json") {
			continue
		}
		rc, err := file.Open()
		if err != nil {
			return nil, 0, err
		}
		var raw any
		body, err := readPDFBody(rc)
		rc.Close()
		if err == nil {
			err = json.Unmarshal(body, &raw)
		}
		if err != nil {
			return nil, 0, err
		}
		rows := tcadpAnyToItems(raw)
		for _, row := range rows {
			if page, ok := row["page_number"].(int); ok {
				pageCount = max(pageCount, page)
			}
		}
		items = append(items, rows...)
	}
	if len(items) == 0 {
		return nil, 0, fmt.Errorf("parser: TCADP zip contained no supported content")
	}
	return items, pageCount, nil
}

func tcadpAnyToItems(raw any) []map[string]any {
	switch v := raw.(type) {
	case []any:
		items := make([]map[string]any, 0)
		for _, item := range v {
			items = append(items, tcadpAnyToItems(item)...)
		}
		return items
	case map[string]any:
		text := strings.TrimSpace(stringValue(v["content"]))
		contentType := strings.ToLower(strings.TrimSpace(stringValue(v["type"])))
		emit := func(content, docType, layout string) []map[string]any {
			row := map[string]any{"text": content, "layout": layout, "doc_type_kwd": docType}
			for _, key := range []string{"page_number", "page_num", "page_no", "page_index", "page_idx", "page"} {
				n := numberValue(v[key])
				if page := int(n); page > 0 && float64(page) == n {
					// Canonical nested positions are one-based. A flat slice
					// here would be interpreted as a historical engine index.
					row["page_number"] = page
					row["positions"] = [][]any{{page, 0, 0, 0, 0}}
					break
				}
			}
			return []map[string]any{row}
		}
		switch contentType {
		case "table":
			if text == "" {
				text = tcadpTableRowsText(v["table_data"])
			}
			if text == "" {
				return nil
			}
			return emit(text, "table", "table")
		case "image":
			caption := strings.TrimSpace(stringValue(v["caption"]))
			if caption == "" {
				caption = "[Image]"
			}
			return emit(caption, "image", "figure")
		case "equation":
			if text == "" {
				return nil
			}
			return emit("$$"+text+"$$", "text", "equation")
		default:
			if text == "" {
				return nil
			}
			return emit(text, "text", "text")
		}
	}
	return nil
}

func tcadpTableRowsText(raw any) string {
	table, ok := raw.(map[string]any)
	if !ok {
		return ""
	}
	rows, ok := table["rows"].([]any)
	if !ok {
		return ""
	}
	lines := make([]string, 0, len(rows))
	for _, rowRaw := range rows {
		row, ok := rowRaw.([]any)
		if !ok {
			continue
		}
		cols := make([]string, 0, len(row))
		for _, col := range row {
			cols = append(cols, stringValue(col))
		}
		lines = append(lines, strings.Join(cols, " | "))
	}
	return strings.Join(lines, "\n")
}

func bearer(apiKey string) string {
	if strings.TrimSpace(apiKey) == "" {
		return ""
	}
	return "Bearer " + apiKey
}
