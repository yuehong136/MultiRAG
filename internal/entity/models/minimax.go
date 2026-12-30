package models

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"

	"multirag/internal/common"
)

// MinimaxModel implements Minimax text chat and reasoning streams with request cancellation.
type MinimaxModel struct{ *openAIChatDriver }

func NewMinimaxModel(urls map[string]string, suffix URLSuffix) *MinimaxModel {
	d := newOpenAIChatDriver(urls, suffix, "minimax", minimaxChatBody)
	d.parser = OpenAIParserConfig
	d.accept = "application/json"
	d.trimReasoning = true
	d.requireToolDone = true
	d.httpError = minimaxHTTPError
	return &MinimaxModel{d}
}

func minimaxChatBody(modelName string, messages []Message, config *ChatConfig, stream bool) (map[string]interface{}, error) {
	modelName = strings.TrimSpace(modelName)
	if modelName == "" {
		return nil, fmt.Errorf("minimax: model name is required")
	}
	body, err := boundChatBody(modelName, messages, config, stream)
	if err != nil {
		return nil, err
	}
	if config != nil && config.Thinking != nil {
		mode := "disabled"
		if *config.Thinking {
			mode = "adaptive"
			body["reasoning_split"] = true
		}
		body["thinking"] = map[string]string{"type": mode}
	}
	return body, nil
}

func (m *MinimaxModel) Embed(ctx context.Context, modelName *string, texts []string, apiConfig *APIConfig, embeddingConfig *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	return nil, fmt.Errorf("embedding is not implemented for %s", m.Name())
}

// The Web credential bundle is local metadata. Only the key is a bearer
// credential and only GroupId belongs in the URL.
func minimaxAuth(req *http.Request, key string) (string, error) {
	if !strings.HasPrefix(key, "{") && !strings.HasPrefix(key, "[") && !strings.HasPrefix(key, "\\\"") {
		return key, nil
	}
	var bundle struct {
		Key     string `json:"api_key"`
		GroupID string `json:"group_id"`
	}
	if json.Unmarshal([]byte(key), &bundle) != nil || strings.TrimSpace(bundle.Key) == "" {
		return "", fmt.Errorf("invalid MiniMax credentials")
	}
	if group := strings.TrimSpace(bundle.GroupID); group != "" {
		values := req.URL.Query()
		values.Set("GroupId", group)
		req.URL.RawQuery = values.Encode()
	}
	return strings.TrimSpace(bundle.Key), nil
}

func (m *MinimaxModel) ListModels(ctx context.Context, apiConfig *APIConfig) ([]ListModelResponse, error) {
	local, cancel := modelCallConfig(ctx, apiConfig)
	defer cancel()
	resp, err := m.request(http.MethodGet, m.URLSuffix.Models, local, nil)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var result struct {
		minimaxStatus
		Error json.RawMessage  `json:"error"`
		Data  *[]ModelListItem `json:"data"`
	}
	if err := decodeBoundedModelJSON(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("minimax: decode model list: %w", err)
	}
	if err := result.minimaxStatus.err(result.Error); err != nil {
		return nil, err
	}
	if len(result.Error) != 0 && string(result.Error) != "null" {
		return nil, fmt.Errorf("minimax: provider returned an error")
	}
	if result.Data == nil {
		return nil, fmt.Errorf("minimax: missing model list")
	}
	names := make([]string, 0, len(*result.Data))
	for _, model := range *result.Data {
		if strings.TrimSpace(model.ID) == "" {
			return nil, fmt.Errorf("minimax: missing model ID")
		}
		names = append(names, strings.TrimSpace(model.ID))
	}
	return ParseListModel(apiConfig, m.Name(), names, nil)
}

func (m *MinimaxModel) Balance(ctx context.Context, apiConfig *APIConfig) (map[string]interface{}, error) {
	return nil, fmt.Errorf("balance query is not implemented for %s", m.Name())
}

func (m *MinimaxModel) CheckConnection(ctx context.Context, apiConfig *APIConfig) error {
	apiConfig = apiConfig.withContext(ctx)

	names, err := m.ListModels(ctx, apiConfig)
	if err != nil {
		return err
	}
	if len(names) == 0 {
		return fmt.Errorf("minimax: empty model list")
	}
	return nil
}

func (m *MinimaxModel) Rerank(ctx context.Context, modelName *string, query string, texts []string, apiConfig *APIConfig, rerankConfig *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	return nil, fmt.Errorf("%s: rerank is not supported", m.Name())
}

// MiniMax returns business errors even on HTTP 200. Keep retry signals and
// numeric codes, never the provider's free-form text or the request body.
type minimaxStatus struct {
	BaseResponse *struct {
		StatusCode int    `json:"status_code"`
		StatusMsg  string `json:"status_msg"`
	} `json:"base_resp"`
}

func modelLimitReason(message string) string {
	value := strings.ToLower(message)
	switch {
	case strings.Contains(value, "frequency limit"):
		return "frequency limit reached (rate limit)"
	case strings.Contains(value, "rate limit"), strings.Contains(value, "rate_limit"), strings.Contains(value, "too many requests"), strings.TrimSpace(value) == "429":
		return "rate limit exceeded"
	}
	return ""
}

func (s minimaxStatus) err(raw json.RawMessage) error {
	if base := s.BaseResponse; base != nil && base.StatusCode != 0 {
		reason := modelLimitReason(base.StatusMsg)
		if reason == "" {
			reason = "provider error"
		}
		return fmt.Errorf("minimax: %s (status_code %d)", reason, base.StatusCode)
	}
	if modelResponseHasError(raw) {
		var detail struct {
			Message string          `json:"message"`
			Type    string          `json:"type"`
			Code    json.RawMessage `json:"code"`
		}
		if json.Unmarshal(raw, &detail) == nil {
			for _, value := range []string{detail.Message, detail.Type, strings.Trim(string(detail.Code), `"`)} {
				if reason := modelLimitReason(value); reason != "" {
					return fmt.Errorf("provider: %s", reason)
				}
			}
		}
	}
	return nil
}

func minimaxHTTPError(resp *http.Response) error {
	var body struct {
		minimaxStatus
		Error json.RawMessage `json:"error"`
	}
	if raw, err := io.ReadAll(io.LimitReader(resp.Body, 64<<10)); err == nil && json.Unmarshal(raw, &body) == nil {
		if err := body.minimaxStatus.err(body.Error); err != nil {
			return fmt.Errorf("minimax HTTP %d: %w", resp.StatusCode, err)
		}
	}
	return fmt.Errorf("minimax: request failed (HTTP %d)", resp.StatusCode)
}
