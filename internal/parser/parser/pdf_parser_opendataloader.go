package parser

import (
	"multirag/internal/common"

	"context"
	"encoding/json"
	"fmt"
	"html"
	"io"
	"maps"
	"mime"
	"mime/multipart"
	"net/http"
	"net/textproto"
	"slices"
	"strconv"
	"strings"
	"time"
)

func parsePDFWithOpenDataLoader(ctx context.Context, filename string, data []byte, parser *PDFParser) ParseResult {
	if len(data) == 0 {
		return emptyPDFResult(filename)
	}
	baseURL := strings.TrimSpace(parser.OpenDataLoaderAPIServer)
	if baseURL == "" {
		baseURL = strings.TrimSpace(common.GetEnv(common.EnvOpenDataLoaderAPIServer))
	}
	if baseURL == "" {
		return ParseResult{Err: fmt.Errorf("parser: OpenDataLoader requires opendataloader_apiserver or OPENDATALOADER_APISERVER")}
	}
	apiKey := strings.TrimSpace(parser.OpenDataLoaderAPIKey)
	if strings.TrimSpace(apiKey) == "" && strings.TrimSpace(parser.OpenDataLoaderAPIServer) == "" {
		apiKey = strings.TrimSpace(common.GetEnv(common.EnvOpenDataLoaderAPIKey))
	}

	bodyReader, contentType, err := openDataLoaderMultipart(filename, data, parser)
	if err != nil {
		return ParseResult{Err: err}
	}
	if parser.OpenDataLoaderTimeout > 0 {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, time.Duration(parser.OpenDataLoaderTimeout)*time.Second)
		defer cancel()
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, strings.TrimRight(baseURL, "/")+"/v1/convert/file", bodyReader)
	if err != nil {
		return ParseResult{Err: fmt.Errorf("parser: OpenDataLoader request: %w", err)}
	}
	req.Header.Set("Content-Type", contentType)
	if apiKey != "" {
		req.Header.Set("Authorization", "Bearer "+apiKey)
	}
	resp, err := doPDFRequest(pdfHTTPClient(baseURL, common.GetEnv(common.EnvOpenDataLoaderAPIServer)), req)
	if err != nil {
		return ParseResult{Err: fmt.Errorf("parser: OpenDataLoader submit: %w", err)}
	}
	defer resp.Body.Close()
	raw, err := readPDFBody(resp.Body)
	if err != nil {
		return ParseResult{Err: fmt.Errorf("parser: OpenDataLoader read: %w", err)}
	}
	if resp.StatusCode >= 300 {
		return ParseResult{Err: fmt.Errorf("parser: OpenDataLoader HTTP %d", resp.StatusCode)}
	}
	var response any
	if err := json.Unmarshal(raw, &response); err != nil {
		return ParseResult{Err: fmt.Errorf("parser: OpenDataLoader decode: %w", err)}
	}
	payload, _ := response.(map[string]any)
	switch strings.ToLower(stringValue(payload["status"])) {
	case "failed", "failure", "error":
		return ParseResult{Err: fmt.Errorf("parser: OpenDataLoader conversion failed")}
	}
	document, _ := payload["document"].(map[string]any)
	inner, _ := document["json_content"].(map[string]any)
	if encoded, ok := document["json_content"].(string); ok {
		if err := json.Unmarshal([]byte(encoded), &inner); err != nil {
			inner = nil
		}
	}
	for _, doc := range []map[string]any{inner, document, payload} {
		if items := openDataLoaderDoclingItems(doc); len(items) > 0 {
			pages, _ := doc["pages"].(map[string]any)
			return pdfItemsToResult(filename, items, parser.OutputFormat, len(pages))
		}
	}
	// Some hosted converters still return the flat envelope.
	if root := payload["json_doc"]; root != nil {
		if items := openDataLoaderItems(root); len(items) > 0 {
			return pdfItemsToResult(filename, items, parser.OutputFormat, openDataLoaderPageCount(root))
		}
	}
	for _, source := range []any{document["md_content"], payload["md_text"], response} {
		if md := stringValue(source); strings.TrimSpace(md) != "" {
			return parseMinerUMarkdownResult(ctx, filename, md, parser.OutputFormat, 1)
		}
	}
	return ParseResult{Err: fmt.Errorf("parser: OpenDataLoader returned no parsed content")}
}

func openDataLoaderDoclingItems(doc map[string]any) []map[string]any {
	var items []map[string]any
	pages, _ := doc["pages"].(map[string]any)
	for _, collection := range []string{"texts", "tables", "pictures"} {
		nodes, _ := doc[collection].([]any)
		for _, node := range nodes {
			raw, ok := node.(map[string]any)
			if !ok {
				continue
			}
			el := maps.Clone(raw)
			data, _ := raw["data"].(map[string]any)
			switch collection {
			case "texts":
				label := strings.ToLower(stringValue(raw["label"]))
				switch label {
				case "page_header", "page_footer":
					continue
				case "":
					label = "text"
				case "section_header":
					label = "heading"
				}
				el["type"] = label
			case "tables":
				maps.Copy(el, data)
				el["type"] = "table"
			case "pictures":
				el["type"] = "picture"
				el["content"] = data["description"]
				if stringValue(el["content"]) == "" {
					el["content"] = raw["caption"]
				}
			}
			item := openDataLoaderNodeToItem(el)
			if item == nil {
				continue
			}
			openDataLoaderProvenance(item, raw, pages)
			items = append(items, item)
		}
	}
	return items
}

// Docling page numbers are one-based. Convert bottom-left coordinates only
// when the response supplies a page height. Never invent a crop rectangle.
func openDataLoaderProvenance(item, raw, pages map[string]any) {
	entries, _ := raw["prov"].([]any)
	if len(entries) == 0 {
		return
	}
	prov, _ := entries[0].(map[string]any)
	number, ok := openDataLoaderInteger(prov["page_no"], 0)
	if !ok || number <= 0 {
		return
	}
	item["page_number"] = number
	box, _ := prov["bbox"].(map[string]any)
	left, lok := numericAny(box["l"])
	right, rok := numericAny(box["r"])
	top, tok := numericAny(box["t"])
	bottom, bok := numericAny(box["b"])
	if !lok || !rok || !tok || !bok {
		return
	}
	page, _ := pages[strconv.Itoa(number)].(map[string]any)
	size, _ := page["size"].(map[string]any)
	height, _ := numericAny(size["height"])
	if strings.EqualFold(stringValue(box["coord_origin"]), "BOTTOMLEFT") {
		if height <= 0 {
			return
		}
		top, bottom = height-top, height-bottom
	}
	left, right = max(0, min(left, right)), max(left, right)
	top, bottom = max(0, min(top, bottom)), max(top, bottom)
	if width, _ := numericAny(size["width"]); width > 0 {
		right = min(right, width)
	}
	if height > 0 {
		bottom = min(bottom, height)
	}
	if left >= right || top >= bottom {
		return
	}
	positions := [][]any{{number, left, right, top, bottom}}
	item["positions"], item["_pdf_positions"] = positions, positions
}

func openDataLoaderInteger(value any, fallback int) (int, bool) {
	if value == nil {
		return fallback, true
	}
	if s, ok := value.(string); ok {
		n, err := strconv.Atoi(s)
		return n, err == nil
	}
	n, ok := numericAny(value)
	return int(n), ok && float64(int(n)) == n
}

func openDataLoaderTableHTML(el map[string]any) string {
	cells, _ := el["table_cells"].([]any)
	rows, rok := openDataLoaderInteger(el["num_rows"], 0)
	cols, cok := openDataLoaderInteger(el["num_cols"], 0)
	if !rok || !cok || rows <= 0 || cols <= 0 {
		return ""
	}
	// Allocate only for cells that are present, not for untrusted dimensions.
	type cell struct {
		text             string
		rowspan, colspan int
	}
	grid := map[int]map[int]cell{}
	for _, raw := range cells {
		c, ok := raw.(map[string]any)
		if !ok {
			continue
		}
		row, okRow := openDataLoaderInteger(c["start_row_offset_idx"], 0)
		col, okCol := openDataLoaderInteger(c["start_col_offset_idx"], 0)
		rspan, okRSpan := openDataLoaderInteger(c["row_span"], 1)
		cspan, okCSpan := openDataLoaderInteger(c["col_span"], 1)
		if !okRow || !okCol || !okRSpan || !okCSpan || row < 0 || row >= rows || col < 0 || col >= cols {
			continue
		}
		if grid[row] == nil {
			grid[row] = map[int]cell{}
		}
		var text string
		if value := c["text"]; value != nil {
			text = html.EscapeString(fmt.Sprint(value))
		}
		grid[row][col] = cell{text, min(rows-row, max(1, rspan)), min(cols-col, max(1, cspan))}
	}
	if len(grid) == 0 {
		return ""
	}
	var out strings.Builder
	out.WriteString("<table>")
	type span struct{ end, left, right int }
	var occupied []span
	for _, row := range slices.Sorted(maps.Keys(grid)) {
		occupied = slices.DeleteFunc(occupied, func(s span) bool { return row >= s.end })
		out.WriteString("<tr>")
		next := 0
		for _, col := range slices.Sorted(maps.Keys(grid[row])) {
			if col < next || slices.ContainsFunc(occupied, func(s span) bool { return s.left <= col && col < s.right }) {
				continue
			}
			v := grid[row][col]
			out.WriteString("<td")
			if v.rowspan > 1 {
				fmt.Fprintf(&out, " rowspan=\"%d\"", v.rowspan)
				occupied = append(occupied, span{row + v.rowspan, col, col + v.colspan})
			}
			if v.colspan > 1 {
				fmt.Fprintf(&out, " colspan=\"%d\"", v.colspan)
			}
			next = col + v.colspan
			out.WriteString(">" + v.text + "</td>")
		}
		out.WriteString("</tr>")
	}
	out.WriteString("</table>")
	return out.String()
}

func openDataLoaderMultipart(filename string, data []byte, parser *PDFParser) (io.Reader, string, error) {
	var body strings.Builder
	writer := multipart.NewWriter(&body)
	header := textproto.MIMEHeader{}
	header.Set("Content-Disposition", mime.FormatMediaType("form-data", map[string]string{"name": "files", "filename": filename}))
	header.Set("Content-Type", "application/pdf")
	part, err := writer.CreatePart(header)
	if err != nil {
		return nil, "", fmt.Errorf("parser: OpenDataLoader create form file: %w", err)
	}
	if _, err := part.Write(data); err != nil {
		return nil, "", fmt.Errorf("parser: OpenDataLoader write PDF: %w", err)
	}
	if err := writer.WriteField("to_formats", `["json", "md"]`); err != nil {
		return nil, "", fmt.Errorf("parser: OpenDataLoader formats: %w", err)
	}
	if parser.OpenDataLoaderHybrid != "" {
		_ = writer.WriteField("hybrid", parser.OpenDataLoaderHybrid)
	}
	if parser.OpenDataLoaderImageOutput != "" {
		_ = writer.WriteField("image_output", parser.OpenDataLoaderImageOutput)
	}
	if parser.OpenDataLoaderSanitize != nil {
		if *parser.OpenDataLoaderSanitize {
			_ = writer.WriteField("sanitize", "true")
		} else {
			_ = writer.WriteField("sanitize", "false")
		}
	}
	if err := writer.Close(); err != nil {
		return nil, "", fmt.Errorf("parser: OpenDataLoader finalize form: %w", err)
	}
	return strings.NewReader(body.String()), writer.FormDataContentType(), nil
}

func openDataLoaderItems(root any) []map[string]any {
	items := []map[string]any{}
	var walk func(any)
	walk = func(node any) {
		switch v := node.(type) {
		case map[string]any:
			if item := openDataLoaderNodeToItem(v); item != nil {
				items = append(items, item)
			}
			for _, child := range v {
				walk(child)
			}
		case []any:
			for _, child := range v {
				walk(child)
			}
		}
	}
	walk(root)
	return items
}

func openDataLoaderNodeToItem(el map[string]any) map[string]any {
	rawType, _ := el["type"].(string)
	t := strings.ToLower(strings.TrimSpace(rawType))
	if t == "" {
		return nil
	}
	text := strings.TrimSpace(stringValue(el["content"]))
	if text == "" {
		text = strings.TrimSpace(stringValue(el["text"]))
	}
	switch t {
	case "table":
		html := strings.TrimSpace(stringValue(el["html"]))
		if html == "" {
			html = strings.TrimSpace(stringValue(el["html_content"]))
		}
		if html == "" {
			html = openDataLoaderTableHTML(el)
		}
		if html != "" {
			text = html
		}
		if text == "" {
			text = openDataLoaderCellsText(el["cells"])
		}
		if text == "" {
			return nil
		}
		return map[string]any{"text": text, "doc_type_kwd": "table", "layout": "table"}
	case "image", "picture", "figure":
		if text == "" {
			text = "[Image]"
		}
		return map[string]any{"text": text, "doc_type_kwd": "image", "layout": "figure"}
	case "formula", "equation":
		if text == "" {
			return nil
		}
		return map[string]any{"text": text, "doc_type_kwd": "text", "layout": "equation"}
	default:
		if text == "" {
			return nil
		}
		layout := "text"
		if t == "title" || t == "heading" {
			layout = "title"
		}
		return map[string]any{"text": text, "doc_type_kwd": "text", "layout": layout}
	}
}

func openDataLoaderCellsText(raw any) string {
	cells, ok := raw.([]any)
	if !ok {
		return ""
	}
	rows := make(map[int][]string)
	for _, cellRaw := range cells {
		cell, ok := cellRaw.(map[string]any)
		if !ok {
			continue
		}
		index := cell["row"]
		if index == nil {
			index = cell["row_index"]
		}
		row, valid := openDataLoaderInteger(index, 0)
		if !valid {
			row = 0
		}
		value := stringValue(cell["content"])
		if value == "" {
			value = stringValue(cell["text"])
		}
		rows[row] = append(rows[row], value)
	}
	parts := make([]string, 0, len(rows))
	for _, i := range slices.Sorted(maps.Keys(rows)) {
		parts = append(parts, strings.Join(rows[i], " | "))
	}
	return strings.Join(parts, "\n")
}

func openDataLoaderPageCount(root any) int {
	pages := collectPDFPageNumbers(root)
	if len(pages) > 0 {
		return len(pages)
	}
	if root != nil {
		return 1
	}
	return 0
}

func stringValue(v any) string {
	s, _ := v.(string)
	return s
}

func numberValue(v any) float64 {
	switch n := v.(type) {
	case float64:
		return n
	case int:
		return float64(n)
	}
	return 0
}
