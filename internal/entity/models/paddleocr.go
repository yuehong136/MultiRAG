package models

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"mime"
	"mime/multipart"
	"net/http"
	"net/textproto"
	"net/url"
	"strings"
	"time"

	"multirag/internal/common"
)

const (
	paddleOCRBaseURL  = "https://paddleocr.aistudio-app.com"
	paddleOCRJobsPath = "/api/v2/ocr/jobs"
)

type PaddleOCRModel struct {
	*DummyModel
	httpClient   *http.Client
	pollInterval time.Duration
}

func NewPaddleOCRModel(base map[string]string, suffix URLSuffix) *PaddleOCRModel {
	return &PaddleOCRModel{DummyModel: NewDummyModel(base, suffix), httpClient: &http.Client{Transport: hostedModelTransport(), CheckRedirect: rejectModelRedirect}, pollInterval: 3 * time.Second}
}
func (p *PaddleOCRModel) Name() string { return "paddleocr" }

// jobConfig unwraps only this provider's JSON credential contract. Explicit SQL
// instance endpoints take priority over a key payload's endpoint.
func (p *PaddleOCRModel) jobConfig(name string, api *APIConfig) (string, *APIConfig, error) {
	if api == nil || api.APIKey == nil || strings.TrimSpace(*api.APIKey) == "" {
		return "", nil, fmt.Errorf("PaddleOCR access token required")
	}
	base, err := resolveModelBaseURL(p.BaseURL, api.Region)
	if err != nil {
		return "", nil, err
	}
	if p.URLSuffix.OCR == "" {
		return "", nil, fmt.Errorf("PaddleOCR endpoint required")
	}
	endpoint := base
	appendSuffix := true
	token := strings.TrimSpace(*api.APIKey)
	if strings.HasPrefix(token, "[") || strings.HasPrefix(token, `"`) {
		return "", nil, fmt.Errorf("PaddleOCR configuration must be an object")
	}
	if strings.HasPrefix(token, "{") {
		var raw map[string]json.RawMessage
		if err := json.Unmarshal([]byte(token), &raw); err != nil || raw == nil {
			return "", nil, fmt.Errorf("invalid PaddleOCR configuration")
		}
		if nested, ok := raw["api_key"]; ok {
			if err := json.Unmarshal(nested, &raw); err != nil || raw == nil {
				return "", nil, fmt.Errorf("invalid PaddleOCR api_key configuration")
			}
		}
		get := func(key string) (string, error) {
			for _, key := range []string{key, strings.ToUpper(key)} {
				if value, ok := raw[key]; ok {
					var text string
					if err := json.Unmarshal(value, &text); err != nil {
						return "", fmt.Errorf("invalid PaddleOCR configuration field")
					}
					return strings.TrimSpace(text), nil
				}
			}
			return "", nil
		}
		token, err = get("paddleocr_access_token")
		if err != nil || token == "" {
			return "", nil, fmt.Errorf("PaddleOCR access token required in configuration")
		}
		algorithm, err := get("paddleocr_algorithm")
		if err != nil {
			return "", nil, err
		}
		if algorithm != "" && algorithm != name {
			return "", nil, fmt.Errorf("PaddleOCR algorithm conflicts with selected model")
		}
		keyBase, err := get("paddleocr_base_url")
		if err != nil {
			return "", nil, err
		}
		keyURL, err := get("paddleocr_api_url")
		if err != nil {
			return "", nil, err
		}
		if normalized := strings.TrimRight(base, "/"); normalized == paddleOCRBaseURL || normalized == paddleOCRBaseURL+"/api" {
			if keyBase != "" {
				endpoint = keyBase
			} else if keyURL != "" {
				endpoint = keyURL
				appendSuffix = false
			}
		}
	}
	parsed, err := url.Parse(endpoint)
	if err != nil || parsed.Scheme != "http" && parsed.Scheme != "https" || parsed.Hostname() == "" || parsed.User != nil || parsed.Fragment != "" {
		return "", nil, fmt.Errorf("invalid PaddleOCR job endpoint")
	}
	suffix := "/" + strings.TrimLeft(p.URLSuffix.OCR, "/")
	path := strings.TrimRight(parsed.Path, "/")
	if !strings.HasSuffix(path, suffix) && !strings.HasSuffix(path, paddleOCRJobsPath) && (appendSuffix || path == "" || path == "/api") {
		// Accept instances saved against the old factory URL ending in /api.
		if suffix == paddleOCRJobsPath {
			path = strings.TrimSuffix(path, "/api")
		}
		path += suffix
	}
	if path != parsed.Path {
		parsed.Path, parsed.RawPath = path, ""
	}
	resolved := *api
	resolved.APIKey = &token
	return parsed.String(), &resolved, nil
}

func (p *PaddleOCRModel) jobJSON(method, endpoint string, api *APIConfig, contentType string, body io.Reader, target any) error {
	req, err := http.NewRequestWithContext(requestContext(api), method, endpoint, body)
	if err != nil {
		return fmt.Errorf("invalid PaddleOCR request")
	}
	req.Header.Set("Authorization", "Bearer "+*api.APIKey)
	req.Header.Set("Client-Platform", "ragflow")
	if contentType != "" {
		req.Header.Set("Content-Type", contentType)
	}
	client := *p.httpClient
	client.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	resp, err := client.Do(req)
	if err != nil {
		if err := requestContext(api).Err(); err != nil {
			return err
		}
		return fmt.Errorf("PaddleOCR job request failed")
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK && !(method == http.MethodPost && resp.StatusCode == http.StatusAccepted) {
		return fmt.Errorf("PaddleOCR job request failed (HTTP %d)", resp.StatusCode)
	}
	raw, err := readMediaBody(resp.Body, MaxMediaBytes)
	if err != nil {
		return err
	}
	var envelope struct {
		ErrorCode *int            `json:"errorCode"`
		Code      *int            `json:"code"`
		Error     json.RawMessage `json:"error"`
	}
	if err := json.Unmarshal(raw, &envelope); err != nil {
		return fmt.Errorf("invalid PaddleOCR response")
	}
	if envelope.Code != nil && *envelope.Code != 0 || envelope.ErrorCode != nil && *envelope.ErrorCode != 0 || len(envelope.Error) > 0 && string(envelope.Error) != "null" {
		return fmt.Errorf("PaddleOCR provider error")
	}
	if err := json.Unmarshal(raw, target); err != nil {
		return fmt.Errorf("invalid PaddleOCR job result")
	}
	return requestContext(api).Err()
}

func (p *PaddleOCRModel) OCRFile(ctx context.Context, name *string, content []byte, api *APIConfig, config *OCRConfig, modelUsage *common.ModelUsage) (*OCRResponse, error) {
	api = api.withContext(ctx)

	return p.ocr(name, content, "", api)
}
func (p *PaddleOCRModel) OCRURL(ctx context.Context, name *string, fileURL string, api *APIConfig, config *OCRConfig, modelUsage *common.ModelUsage) (*OCRResponse, error) {
	api = api.withContext(ctx)

	return p.ocr(name, nil, fileURL, api)
}
func (p *PaddleOCRModel) ocr(name *string, content []byte, fileURL string, api *APIConfig) (*OCRResponse, error) {
	if err := ocrInputBody(name, content, fileURL); err != nil {
		return nil, err
	}
	local, cancel := modelLongOpConfig(requestContext(api), api)
	defer cancel()
	endpoint, resolved, err := p.jobConfig(*name, local)
	if err != nil {
		return nil, err
	}
	options := map[string]bool{"useDocOrientationClassify": false, "useDocUnwarping": false}
	if *name != "PP-OCRv5" && *name != "PP-OCRv6" {
		options["useChartRecognition"] = false
	}
	var body bytes.Buffer
	contentType := "application/json"
	if fileURL != "" {
		if err := json.NewEncoder(&body).Encode(map[string]any{"model": *name, "fileUrl": fileURL, "optionalPayload": options}); err != nil {
			return nil, err
		}
	} else {
		w := multipart.NewWriter(&body)
		if err := w.WriteField("model", *name); err != nil {
			return nil, err
		}
		raw, _ := json.Marshal(options)
		if err := w.WriteField("optionalPayload", string(raw)); err != nil {
			return nil, err
		}
		filename, fileContentType := "document.pdf", "application/pdf"
		if detected := http.DetectContentType(content); strings.HasPrefix(detected, "image/") {
			fileContentType = detected
			if extensions, _ := mime.ExtensionsByType(detected); len(extensions) > 0 {
				filename = "image" + extensions[0]
			}
		}
		header := make(textproto.MIMEHeader)
		header.Set("Content-Disposition", mime.FormatMediaType("form-data", map[string]string{"name": "file", "filename": filename}))
		header.Set("Content-Type", fileContentType)
		part, err := w.CreatePart(header)
		if err != nil {
			return nil, err
		}
		if _, err := part.Write(content); err != nil {
			return nil, err
		}
		if err := w.Close(); err != nil {
			return nil, err
		}
		contentType = w.FormDataContentType()
	}
	var submit struct {
		Data *struct {
			JobID string `json:"jobId"`
		} `json:"data"`
	}
	if err := p.jobJSON(http.MethodPost, endpoint, resolved, contentType, &body, &submit); err != nil {
		return nil, err
	}
	if submit.Data == nil {
		return nil, fmt.Errorf("missing PaddleOCR job")
	}
	if err := ValidateTaskID(submit.Data.JobID); err != nil {
		return nil, fmt.Errorf("invalid PaddleOCR job ID")
	}
	pollURL, _ := url.Parse(endpoint)
	pollURL.Path += "/" + submit.Data.JobID
	interval := p.pollInterval
	for attempt := 0; attempt < 120; attempt++ {
		var status struct {
			Data *struct {
				State         string `json:"state"`
				ResultJSONURL string `json:"resultJsonUrl"`
				ResultURL     struct {
					JSONURL string `json:"jsonUrl"`
				} `json:"resultUrl"`
			} `json:"data"`
		}
		if err := p.jobJSON(http.MethodGet, pollURL.String(), resolved, "", nil, &status); err != nil {
			return nil, err
		}
		if status.Data == nil {
			return nil, fmt.Errorf("missing PaddleOCR status")
		}
		switch status.Data.State {
		case "done":
			resultURL := status.Data.ResultURL.JSONURL
			if resultURL == "" {
				resultURL = status.Data.ResultJSONURL
			}
			return p.downloadResult(endpoint, resultURL, resolved)
		case "failed", "expired", "canceled", "cancelled":
			return nil, fmt.Errorf("PaddleOCR job %s", status.Data.State)
		case "pending", "running":
		default:
			return nil, fmt.Errorf("unknown PaddleOCR job state")
		}
		// The first job status request is immediate. Match the Go upstream
		// progression: start at 3s, grow before waiting, and cap at 15s.
		interval = min(time.Duration(float64(interval)*1.5), 15*time.Second)
		timer := time.NewTimer(interval)
		select {
		case <-requestContext(resolved).Done():
			timer.Stop()
			return nil, requestContext(resolved).Err()
		case <-timer.C:
		}
	}
	return nil, fmt.Errorf("PaddleOCR job polling limit exceeded")
}

type paddleJsonlLine struct {
	Error     json.RawMessage `json:"error"`
	ErrorCode *int            `json:"errorCode"`
	Code      *int            `json:"code"`
	Result    *struct {
		LayoutParsingResults []struct {
			Markdown *struct {
				Text *string `json:"text"`
			} `json:"markdown"`
			PrunedResult *struct {
				Blocks *[]struct {
					Content *string `json:"block_content"`
				} `json:"parsing_res_list"`
			} `json:"prunedResult"`
		} `json:"layoutParsingResults"`
		OcrResults []struct {
			PrunedResult *struct {
				RecTexts *[]*string `json:"rec_texts"`
			} `json:"prunedResult"`
		} `json:"ocrResults"`
	} `json:"result"`
}

func readPaddleJSONL(reader io.Reader) (*OCRResponse, error) {
	limited := &io.LimitedReader{R: reader, N: MaxMediaBytes + 1}
	scanner := bufio.NewScanner(limited)
	scanner.Buffer(make([]byte, 64*1024), MaxMediaBytes+1)
	var fullMarkdown strings.Builder
	for scanner.Scan() {
		raw := bytes.TrimSpace(scanner.Bytes())
		if len(raw) == 0 {
			continue
		}
		var line paddleJsonlLine
		if err := json.Unmarshal(raw, &line); err != nil || line.Result == nil {
			return nil, fmt.Errorf("invalid PaddleOCR JSONL row")
		}
		if line.Code != nil && *line.Code != 0 || line.ErrorCode != nil && *line.ErrorCode != 0 || len(line.Error) > 0 && string(line.Error) != "null" {
			return nil, fmt.Errorf("PaddleOCR JSONL provider error")
		}
		layout, ocr := line.Result.LayoutParsingResults, line.Result.OcrResults
		if len(layout) == 0 && len(ocr) == 0 {
			return nil, fmt.Errorf("missing PaddleOCR page results")
		}
		for i := range max(len(layout), len(ocr)) {
			// A row can contain both representations of the same page.
			if i < len(layout) {
				page := layout[i]
				if page.Markdown != nil && page.Markdown.Text != nil && strings.TrimSpace(*page.Markdown.Text) != "" {
					fullMarkdown.WriteString(*page.Markdown.Text)
					fullMarkdown.WriteString("\n\n")
					continue
				}
				if page.PrunedResult != nil && page.PrunedResult.Blocks != nil {
					before := fullMarkdown.Len()
					for _, block := range *page.PrunedResult.Blocks {
						if block.Content == nil {
							return nil, fmt.Errorf("missing PaddleOCR block content")
						}
						if strings.TrimSpace(*block.Content) != "" {
							fullMarkdown.WriteString(*block.Content)
							fullMarkdown.WriteString("\n\n")
						}
					}
					if fullMarkdown.Len() > before {
						continue
					}
				} else if (page.Markdown == nil || page.Markdown.Text == nil) && i >= len(ocr) {
					return nil, fmt.Errorf("missing PaddleOCR layout text")
				}
			}
			if i >= len(ocr) {
				continue
			}
			pruned := ocr[i].PrunedResult
			if pruned == nil || pruned.RecTexts == nil {
				return nil, fmt.Errorf("missing PaddleOCR recognition text")
			}
			for _, rawText := range *pruned.RecTexts {
				if rawText == nil {
					return nil, fmt.Errorf("invalid PaddleOCR recognition text")
				}
				if text := strings.TrimSpace(*rawText); text != "" {
					fullMarkdown.WriteString(text)
					fullMarkdown.WriteString("\n")
				}
			}
		}
	}
	if err := scanner.Err(); err != nil {
		return nil, err
	}
	if limited.N == 0 {
		return nil, fmt.Errorf("PaddleOCR JSONL exceeds limit")
	}
	return ocrText([]string{fullMarkdown.String()})
}

var _ OCRDriver = (*PaddleOCRModel)(nil)
var _ OCRURLDriver = (*PaddleOCRModel)(nil)
