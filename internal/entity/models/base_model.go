package models

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
)

// BaseModel reuses the driver's configured transport. Callers retain the
// context deadline until the entire response or stream has been consumed.
type BaseModel struct {
	httpClient *http.Client
	httpError  func(*http.Response) error
	authHeader func(http.Header, string)
}

func apiKeyHeader(header http.Header, key string) {
	header.Set("api-key", key)
}

func (b *BaseModel) applyAuth(header http.Header, apiConfig *APIConfig) {
	if apiConfig == nil || apiConfig.APIKey == nil {
		return
	}
	key := strings.TrimSpace(*apiConfig.APIKey)
	if key == "" {
		return
	}
	if b.authHeader != nil {
		b.authHeader(header, key)
		return
	}
	header.Set("Authorization", "Bearer "+key)
}

func (b *BaseModel) doGetRequest(ctx context.Context, url string, apiConfig *APIConfig) (*http.Response, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return nil, fmt.Errorf("invalid model endpoint")
	}
	b.applyAuth(req.Header, apiConfig)
	return b.send(req)
}

func (b *BaseModel) newJSONPostRequest(ctx context.Context, url string, apiConfig *APIConfig, reqBody map[string]any) (*http.Request, error) {
	body, err := json.Marshal(reqBody)
	if err != nil {
		return nil, fmt.Errorf("failed to marshal request: %w", err)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, url, bytes.NewReader(body))
	if err != nil {
		return nil, fmt.Errorf("invalid model endpoint")
	}
	req.Header.Set("Content-Type", "application/json")
	if reqBody["stream"] == true {
		req.Header.Set("Accept", "text/event-stream")
	}
	b.applyAuth(req.Header, apiConfig)
	return req, nil
}

func (b *BaseModel) doRequest(ctx context.Context, url string, apiConfig *APIConfig, reqBody map[string]any) (io.ReadCloser, error) {
	req, err := b.newJSONPostRequest(ctx, url, apiConfig, reqBody)
	if err != nil {
		return nil, err
	}
	resp, err := b.send(req)
	if err != nil {
		return nil, err
	}
	return resp.Body, nil
}

// send keeps the configured transport and the caller's cancellation deadline.
// On failures neither provider bodies nor credential-bearing URLs leave the driver.
func (b *BaseModel) send(req *http.Request) (*http.Response, error) {
	ctx := req.Context()
	resp, err := b.httpClient.Do(req)
	if err != nil {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		// A transport can enforce a shorter budget than the operation.
		for _, cause := range []error{context.DeadlineExceeded, context.Canceled} {
			if errors.Is(err, cause) {
				return nil, cause
			}
		}
		return nil, fmt.Errorf("model request failed")
	}
	if resp.StatusCode != http.StatusOK {
		defer resp.Body.Close()
		if b.httpError != nil {
			return nil, b.httpError(resp)
		}
		return nil, fmt.Errorf("API request failed with status %d", resp.StatusCode)
	}
	return resp, nil
}

func (b *BaseModel) doStreamRequest(ctx context.Context, url string, apiConfig *APIConfig, reqBody map[string]any, handler func(io.Reader) error) error {
	body, err := b.doRequest(ctx, url, apiConfig, reqBody)
	if err != nil {
		return err
	}
	defer body.Close()
	return handler(body)
}

// ParseListModel enriches the provider's callable IDs in their original order.
func ParseListModel(api *APIConfig, provider string, names []string, err error) ([]ListModelResponse, error) {
	if err != nil {
		return nil, err
	}
	rows := make([]ListModelResponse, 0, len(names))
	if api == nil || api.Catalog == nil {
		for _, name := range names {
			rows = append(rows, ListModelResponse{Name: name})
		}
		return rows, nil
	}
	for _, model := range api.Catalog.DescribeSupportedModels(provider, names) {
		row := ListModelResponse{Name: model.Name, MaxTokens: model.MaxTokens, MaxOutput: model.MaxOutput, Thinking: model.Thinking, Tools: model.Tools, MaxDimension: model.MaxDimension}
		if model.ModelTypes != nil {
			row.ModelTypes = *model.ModelTypes
		}
		if model.Dimensions != nil {
			row.Dimensions = *model.Dimensions
		}
		rows = append(rows, row)
	}
	return rows, nil
}
