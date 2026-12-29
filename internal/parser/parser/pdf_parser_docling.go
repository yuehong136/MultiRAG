package parser

import (
	"multirag/internal/common"

	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"strings"
)

func parsePDFWithDocling(ctx context.Context, filename string, data []byte, parser *PDFParser) ParseResult {
	if len(data) == 0 {
		return emptyPDFResult(filename)
	}
	serverURL := strings.TrimSpace(parser.DoclingServerURL)
	if serverURL == "" {
		serverURL = strings.TrimSpace(common.GetEnv(common.EnvDoclingServerURL))
	}
	if serverURL == "" {
		return ParseResult{Err: fmt.Errorf("parser: Docling requires docling_server_url or DOCLING_SERVER_URL")}
	}
	apiKey := strings.TrimSpace(parser.DoclingAPIKey)
	if strings.TrimSpace(apiKey) == "" && strings.TrimSpace(parser.DoclingServerURL) == "" {
		apiKey = strings.TrimSpace(common.GetEnv(common.EnvDoclingAPIKey))
	}

	baseURL := strings.TrimRight(serverURL, "/")
	client := pdfHTTPClient(baseURL, common.GetEnv(common.EnvDoclingServerURL))
	auth := ""
	if apiKey != "" {
		auth = "Bearer " + apiKey
	}
	encoded := base64.StdEncoding.EncodeToString(data)
	payloads := []struct {
		endpoint string
		body     func() map[string]any
	}{
		{
			endpoint: "/v1/convert/source",
			body:     func() map[string]any { return doclingChunkedPayload(filename, encoded, false) },
		},
		{
			endpoint: "/v1alpha/convert/source",
			body:     func() map[string]any { return doclingChunkedPayload(filename, encoded, true) },
		},
		{
			endpoint: "/v1/convert/source",
			body:     func() map[string]any { return doclingStandardPayload(filename, encoded, false) },
		},
		{
			endpoint: "/v1alpha/convert/source",
			body:     func() map[string]any { return doclingStandardPayload(filename, encoded, true) },
		},
	}

	var lastErr error
	for _, candidate := range payloads {
		if err := ctx.Err(); err != nil {
			return ParseResult{Err: err}
		}
		url := baseURL + candidate.endpoint
		resp, err := postPDFJSON(ctx, client, url, auth, candidate.body())
		if err != nil {
			lastErr = fmt.Errorf("%s: %w", candidate.endpoint, err)
			continue
		}
		body, readErr := func() ([]byte, error) {
			defer resp.Body.Close()
			return readPDFBody(resp.Body)
		}()
		if readErr != nil {
			lastErr = fmt.Errorf("%s: read response: %w", candidate.endpoint, readErr)
			continue
		}
		if resp.StatusCode >= 300 {
			lastErr = fmt.Errorf("%s: HTTP %d", candidate.endpoint, resp.StatusCode)
			continue
		}
		// Some servers silently ignore do_chunking and return a standard
		// document on the first request. Never resubmit a successful conversion.
		return parseDoclingResponse(ctx, filename, body, parser.OutputFormat)
	}
	if lastErr == nil {
		lastErr = fmt.Errorf("Docling remote convert failed")
	}
	return ParseResult{Err: fmt.Errorf("parser: Docling convert: %w", lastErr)}
}

func doclingStandardPayload(filename string, encoded string, alpha bool) map[string]any {
	source := map[string]any{"filename": filename, "base64_string": encoded}
	options := map[string]any{"from_formats": []string{"pdf"}, "to_formats": []string{"json", "md", "text"}}
	if alpha {
		return map[string]any{
			"options":      options,
			"file_sources": []map[string]any{source},
		}
	}
	source["kind"] = "file"
	return map[string]any{
		"options": options,
		"sources": []map[string]any{source},
	}
}

func doclingChunkedPayload(filename string, encoded string, alpha bool) map[string]any {
	payload := doclingStandardPayload(filename, encoded, alpha)
	payload["options"] = map[string]any{
		"from_formats": []string{"pdf"},
		"to_formats":   []string{"json", "md", "text"},
		"do_chunking":  true,
		"chunking_options": map[string]any{
			"max_tokens": 512,
			"overlap":    50,
			"tokenizer":  "sentencepiece",
		},
	}
	return payload
}

func parseDoclingResponse(ctx context.Context, filename string, body []byte, outputFormat string) ParseResult {
	var decoded any
	if err := json.Unmarshal(body, &decoded); err != nil {
		return ParseResult{Err: fmt.Errorf("parser: malformed Docling response: %w", err)}
	}
	payload, _ := decoded.(map[string]any)
	for _, container := range []any{decoded, payload["results"], payload["chunks"]} {
		chunks, _ := container.([]any)
		texts := make([]string, 0, len(chunks))
		for _, item := range chunks {
			chunk, _ := item.(map[string]any)
			text, _ := chunk["text"].(string)
			if strings.TrimSpace(text) == "" {
				nested, _ := chunk["chunk"].(map[string]any)
				text, _ = nested["text"].(string)
			}
			if text = strings.TrimSpace(text); text != "" {
				texts = append(texts, text)
			}
		}
		if len(texts) > 0 {
			return doclingTextsToResult(filename, texts, outputFormat, len(texts))
		}
	}
	var documents []any
	if doc, ok := payload["document"].(map[string]any); ok {
		documents = []any{doc}
	} else if docs, ok := payload["documents"].([]any); ok {
		documents = docs
	} else {
		documents, _ = payload["results"].([]any)
	}
	var texts []string
	markdown := false
	for _, item := range documents {
		doc, _ := item.(map[string]any)
		if inner, ok := doc["document"].(map[string]any); ok {
			doc = inner
		} else if inner, ok := doc["result"].(map[string]any); ok {
			doc = inner
		}
		md, _ := doc["md_content"].(string)
		txt, _ := doc["text_content"].(string)
		fallback, _ := doc["json_content"].(map[string]any)
		if strings.TrimSpace(md) == "" && strings.TrimSpace(txt) == "" {
			md, _ = fallback["md_content"].(string)
		}
		if md = strings.TrimSpace(md); md != "" {
			markdown = true
			texts = append(texts, md)
		} else if txt = strings.TrimSpace(txt); txt != "" {
			texts = append(texts, txt)
		}
	}
	if len(texts) == 0 {
		return ParseResult{Err: fmt.Errorf("parser: Docling response contained no usable document or chunks")}
	}
	if markdown {
		return parseMinerUMarkdownResult(ctx, filename, strings.Join(texts, "\n\n"), outputFormat, len(documents))
	}
	return doclingTextsToResult(filename, texts, outputFormat, len(documents))
}

func doclingTextsToResult(filename string, texts []string, outputFormat string, pageCount int) ParseResult {
	fileMeta := pdfFileMeta(filename, pageCount)
	switch strings.ToLower(strings.TrimSpace(outputFormat)) {
	case "", "json":
		items := make([]map[string]any, 0, len(texts))
		for _, text := range texts {
			items = append(items, map[string]any{
				"text":         text,
				"doc_type_kwd": "text",
			})
		}
		return ParseResult{
			OutputFormat: "json",
			File:         fileMeta,
			JSON:         items,
		}
	case "markdown":
		return ParseResult{
			OutputFormat: "markdown",
			File:         fileMeta,
			Markdown:     strings.Join(texts, "\n\n"),
		}
	default:
		return ParseResult{Err: fmt.Errorf("parser: unsupported PDF output_format %q", outputFormat)}
	}
}
