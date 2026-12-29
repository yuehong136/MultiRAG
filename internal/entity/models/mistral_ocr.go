package models

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"mime/multipart"
	"net/http"
	"net/textproto"
	"regexp"
	"slices"
	"strings"
	"time"

	"multirag/internal/common"
)

// MistralOCRModel is a PDF provider, separate from the Mistral chat/vision driver.
type MistralOCRModel struct {
	*DummyModel
	httpClient *http.Client
}

func NewMistralOCRModel(urls map[string]string, suffix URLSuffix) *MistralOCRModel {
	return &MistralOCRModel{NewDummyModel(maps.Clone(urls), suffix), &http.Client{Transport: hostedModelTransport(), CheckRedirect: rejectModelRedirect}}
}

func (*MistralOCRModel) Name() string { return "mistral_ocr" }

type MistralOCRDimensions struct {
	Width  float64 `json:"width"`
	Height float64 `json:"height"`
}

type MistralOCRBlock struct {
	Type         string   `json:"type"`
	Content      string   `json:"content"`
	TopLeftX     *float64 `json:"top_left_x"`
	TopLeftY     *float64 `json:"top_left_y"`
	BottomRightX *float64 `json:"bottom_right_x"`
	BottomRightY *float64 `json:"bottom_right_y"`
}

type MistralOCRPage struct {
	Index      int                  `json:"index"`
	Dimensions MistralOCRDimensions `json:"dimensions"`
	Blocks     []MistralOCRBlock    `json:"blocks"`
	Markdown   string               `json:"markdown"`
}

const mistralOCRBase = "https://api.mistral.ai/v1"

type mistralOCRConfig struct {
	key, base, format string
	keep              bool
}

func (m *MistralOCRModel) config(api *APIConfig) (mistralOCRConfig, error) {
	var cfg mistralOCRConfig
	if api == nil || api.APIKey == nil {
		return cfg, errors.New("Mistral OCR API key required")
	}
	base, err := resolveModelBaseURL(m.BaseURL, api.Region)
	if err != nil {
		return cfg, errors.New("missing Mistral OCR endpoint")
	}
	cfg = mistralOCRConfig{key: strings.TrimSpace(*api.APIKey), base: base, format: "html"}
	if strings.HasPrefix(cfg.key, "{") || strings.HasPrefix(cfg.key, "[") {
		var values map[string]any
		invalid := errors.New("invalid Mistral OCR configuration")
		if err := decodeStrictModelJSON(strings.NewReader(cfg.key), &values); err != nil {
			return cfg, invalid
		}
		if nested, ok := values["api_key"].(map[string]any); ok {
			delete(values, "api_key")
			maps.Copy(values, nested)
		}
		read := func(name string) string {
			value, ok := values[name]
			if !ok {
				value = values[strings.ToUpper(name)]
			}
			if value == nil {
				return ""
			}
			s, ok := value.(string)
			if !ok {
				err = invalid
			}
			return strings.TrimSpace(s)
		}
		cfg.key = read("api_key")
		if cfg.key == "" {
			cfg.key = read("mistral_ocr_api_key")
		}
		if url := strings.TrimRight(read("mistral_ocr_base_url"), "/"); url != "" {
			if base != mistralOCRBase && url != base {
				return cfg, invalid
			}
			cfg.base = url
		}
		if format := read("mistral_ocr_table_format"); format != "" {
			cfg.format = strings.ToLower(format)
		}
		flag, ok := values["mistral_ocr_keep_header_footer"]
		if !ok {
			flag = values["MISTRAL_OCR_KEEP_HEADER_FOOTER"]
		}
		if flag != nil {
			switch strings.ToLower(strings.TrimSpace(fmt.Sprint(flag))) {
			case "true", "yes", "1", "on":
				cfg.keep = true
			case "false", "no", "0", "off":
			default:
				return cfg, invalid
			}
		}
		if err != nil {
			return cfg, err
		}
	}
	if cfg.key == "" || strings.ContainsAny(cfg.key, "\r\n") || ValidateOCRURL(cfg.base) != nil || strings.Contains(cfg.base, "?") || (cfg.format != "html" && cfg.format != "markdown") {
		return cfg, errors.New("invalid Mistral OCR configuration")
	}
	return cfg, nil
}

func (m *MistralOCRModel) KeepHeaderFooter(api *APIConfig) (bool, error) {
	cfg, err := m.config(api)
	return cfg.keep, err
}

// request only uses the configured endpoint. Signed links are passed to OCR,
// never fetched by the application or included in errors.
func (m *MistralOCRModel) request(ctx context.Context, cfg mistralOCRConfig, method, path, contentType string, body io.Reader, target any) error {
	if path == "" {
		return errors.New("missing Mistral OCR endpoint")
	}
	req, err := http.NewRequestWithContext(ctx, method, joinModelURL(cfg.base, path), body)
	if err != nil {
		return errors.New("invalid Mistral OCR endpoint")
	}
	req.Header.Set("Authorization", "Bearer "+cfg.key)
	if contentType != "" {
		req.Header.Set("Content-Type", contentType)
	}
	resp, err := m.httpClient.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		return errors.New("Mistral OCR request failed")
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 || (method == http.MethodGet && path == m.URLSuffix.Models && resp.StatusCode != http.StatusOK) {
		return fmt.Errorf("Mistral OCR request failed (HTTP %d)", resp.StatusCode)
	}
	if target != nil && !(method == http.MethodDelete && resp.StatusCode == http.StatusNoContent) {
		if err := readOCRJSON(resp, target); err != nil {
			if ctx.Err() != nil {
				return ctx.Err()
			}
			return errors.New("invalid Mistral OCR response")
		}
	}
	return ctx.Err()
}

func (m *MistralOCRModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	cfg, err := m.config(api)
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	var catalog map[string]any
	if err := m.request(ctx, cfg, http.MethodGet, m.URLSuffix.Models, "", nil, &catalog); err != nil {
		return err
	}
	if catalog == nil {
		return errors.New("invalid Mistral OCR catalog response")
	}
	return nil
}

var mistralFileID = regexp.MustCompile(`^[a-zA-Z0-9_-]{1,256}$`)

func (m *MistralOCRModel) upload(ctx context.Context, cfg mistralOCRConfig, data []byte) (string, error) {
	var buf bytes.Buffer
	w := multipart.NewWriter(&buf)
	if err := w.WriteField("purpose", "ocr"); err != nil {
		return "", err
	}
	part, err := w.CreatePart(textproto.MIMEHeader{
		"Content-Disposition": {`form-data; name="file"; filename="document.pdf"`},
		"Content-Type":        {"application/pdf"},
	})
	if err != nil {
		return "", err
	}
	if _, err = part.Write(data); err != nil {
		return "", err
	}
	if err = w.Close(); err != nil {
		return "", err
	}
	var file struct {
		ID string `json:"id"`
	}
	if err = m.request(ctx, cfg, http.MethodPost, "files", w.FormDataContentType(), &buf, &file); err != nil && !mistralFileID.MatchString(file.ID) {
		return "", err
	}
	if !mistralFileID.MatchString(file.ID) {
		return "", errors.New("invalid Mistral OCR file identifier")
	}
	return file.ID, err
}

// ParsePDF uses zero-based document pages. nil requests all pages while a
// non-nil empty selection must not upload any document bytes.
func (m *MistralOCRModel) ParsePDF(ctx context.Context, name *string, data []byte, api *APIConfig, pages []int) (result []MistralOCRPage, err error) {
	if err = ctx.Err(); err != nil {
		return nil, err
	}
	if pages != nil && len(pages) == 0 {
		return []MistralOCRPage{}, nil
	}
	if name == nil || strings.TrimSpace(*name) == "" || !bytes.HasPrefix(data, []byte("%PDF-")) {
		return nil, errors.New("Mistral OCR requires a model and a PDF")
	}
	cfg, err := m.config(api)
	if err != nil {
		return nil, err
	}
	payload := map[string]any{"model": strings.TrimSpace(*name), "include_blocks": true, "include_image_base64": false, "table_format": cfg.format}
	if len(pages) > 0 {
		pages = slices.Clone(pages)
		slices.Sort(pages)
		if pages[0] < 0 {
			return nil, errors.New("invalid Mistral OCR page selection")
		}
		pages = slices.Compact(pages)
		payload["pages"] = pages
	}
	ctx, cancel := context.WithTimeout(ctx, longOpCallTimeout)
	defer cancel()
	var document string
	if len(data) <= 20<<20 {
		document = "data:application/pdf;base64," + base64.StdEncoding.EncodeToString(data)
	} else {
		id, uploadErr := m.upload(ctx, cfg, data)
		if id == "" {
			return nil, uploadErr
		}
		path := "files/" + id
		defer func() {
			cleanup, stop := context.WithTimeout(context.WithoutCancel(ctx), 10*time.Second)
			defer stop()
			var deletion struct {
				Deleted *bool `json:"deleted"`
			}
			failed := m.request(cleanup, cfg, http.MethodDelete, path, "", nil, &deletion)
			if failed != nil || deletion.Deleted != nil && !*deletion.Deleted {
				result = nil
				err = errors.Join(err, errors.New("Mistral OCR file cleanup failed"))
			}
		}()
		if uploadErr != nil {
			return nil, uploadErr
		}
		var signed struct {
			URL string `json:"url"`
		}
		if err = m.request(ctx, cfg, http.MethodGet, path+"/url?expiry=24", "", nil, &signed); err != nil {
			return nil, err
		}
		if ValidateOCRURL(signed.URL) != nil {
			return nil, errors.New("invalid Mistral OCR signed URL")
		}
		document = signed.URL
	}
	payload["document"] = map[string]string{"type": "document_url", "document_url": document}
	body, err := json.Marshal(payload)
	if err != nil {
		return nil, err
	}
	var response struct {
		Pages []struct {
			Index *int `json:"index"`
			MistralOCRPage
		} `json:"pages"`
	}
	if err = m.request(ctx, cfg, http.MethodPost, m.URLSuffix.OCR, "application/json", bytes.NewReader(body), &response); err != nil {
		return nil, err
	}
	if len(response.Pages) == 0 {
		return nil, errors.New("empty Mistral OCR response")
	}
	seen := make(map[int]bool, len(response.Pages))
	for _, page := range response.Pages {
		if page.Index == nil || *page.Index < 0 || seen[*page.Index] {
			return nil, errors.New("invalid Mistral OCR page index")
		}
		if len(pages) > 0 {
			if _, selected := slices.BinarySearch(pages, *page.Index); !selected {
				return nil, errors.New("Mistral OCR returned an unrequested page")
			}
		}
		seen[*page.Index] = true
		value := page.MistralOCRPage
		value.Index = *page.Index
		result = append(result, value)
	}
	slices.SortFunc(result, func(a, b MistralOCRPage) int { return a.Index - b.Index })
	return result, nil
}

func (m *MistralOCRModel) OCRFile(ctx context.Context, name *string, data []byte, api *APIConfig, _ *OCRConfig, _ *common.ModelUsage) (*OCRResponse, error) {
	pages, err := m.ParsePDF(ctx, name, data, api, nil)
	if err != nil {
		return nil, err
	}
	keep, err := m.KeepHeaderFooter(api)
	if err != nil {
		return nil, err
	}
	var parts []string
	for _, page := range pages {
		if len(page.Blocks) == 0 {
			parts = append(parts, page.Markdown)
			continue
		}
		for _, block := range page.Blocks {
			if !keep && (block.Type == "header" || block.Type == "footer") {
				continue
			}
			parts = append(parts, block.Content)
		}
	}
	return ocrText(parts)
}

var _ OCRDriver = (*MistralOCRModel)(nil)
