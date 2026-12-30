package models

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"net/http"
	"strings"
	"time"

	"multirag/internal/common"
)

// MoonshotModel implements Moonshot text chat, reasoning streams and discovery.
type MoonshotModel struct{ *openAIChatDriver }

func NewMoonshotModel(urls map[string]string, suffix URLSuffix) *MoonshotModel {
	d := newOpenAIChatDriver(urls, suffix, "moonshot", moonshotChatBody)
	d.parser = OpenAIParserConfig
	d.streamIdleTimeout = 60 * time.Second
	d.accept = "application/json"
	d.trimReasoning = true
	d.requireToolDone, d.requireStreamDone = true, true
	return &MoonshotModel{d}
}

func moonshotChatBody(modelName string, messages []Message, config *ChatConfig, stream bool) (map[string]interface{}, error) {
	modelName = strings.TrimSpace(modelName)
	if modelName == "" {
		return nil, fmt.Errorf("moonshot: model name is required")
	}
	body, err := thinkingChatBody(modelName, messages, config, stream)
	if err != nil {
		return nil, err
	}
	return body, nil
}

func (m *MoonshotModel) Embed(ctx context.Context, modelName *string, texts []string, apiConfig *APIConfig, embeddingConfig *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	apiConfig = apiConfig.withContext(ctx)

	suffix := m.URLSuffix.Embedding
	if suffix == "" {
		suffix = "embeddings"
	}
	return embedHTTPWithConfig(m.httpClient, m.BaseURL, suffix, modelName, texts, apiConfig, embeddingConfig)
}

func (m *MoonshotModel) get(suffix string, api *APIConfig) (*http.Response, error) {
	if api == nil || api.APIKey == nil || strings.TrimSpace(*api.APIKey) == "" {
		return nil, fmt.Errorf("moonshot: API key required")
	}
	if suffix == "" {
		return nil, fmt.Errorf("moonshot: endpoint missing")
	}
	base, err := resolveModelBaseURL(m.BaseURL, api.Region)
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(requestContext(api), http.MethodGet, joinModelURL(base, suffix), nil)
	if err != nil {
		return nil, fmt.Errorf("moonshot: invalid endpoint")
	}
	req.Header.Set("Authorization", "Bearer "+strings.TrimSpace(*api.APIKey))
	req.Header.Set("Accept", "application/json")
	resp, err := m.httpClient.Do(req)
	if err != nil {
		return nil, fmt.Errorf("moonshot: GET failed: %w", err)
	}
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		return nil, fmt.Errorf("moonshot: GET failed (HTTP %d)", resp.StatusCode)
	}
	return resp, nil
}

func (m *MoonshotModel) ListModels(ctx context.Context, api *APIConfig) ([]ListModelResponse, error) {
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	resp, err := m.get(m.URLSuffix.Models, local)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	names, err := strictProviderModelNames(resp.Body)
	if err == nil {
		err = requestContext(local).Err()
	}
	return ParseListModel(api, m.Name(), names, err)
}

func (m *MoonshotModel) Balance(ctx context.Context, api *APIConfig) (map[string]interface{}, error) {
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	resp, err := m.get(m.URLSuffix.Balance, local)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var payload struct {
		Data struct {
			AvailableBalance *float64 `json:"available_balance"`
		} `json:"data"`
		Error json.RawMessage `json:"error"`
	}
	if err := decodeBoundedModelJSON(resp.Body, &payload); err != nil || payload.Data.AvailableBalance == nil || len(payload.Error) > 0 && string(payload.Error) != "null" {
		return nil, fmt.Errorf("moonshot: invalid balance response")
	}
	amount := *payload.Data.AvailableBalance
	if math.IsNaN(amount) || math.IsInf(amount, 0) {
		return nil, fmt.Errorf("moonshot: invalid balance amount")
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	return map[string]interface{}{"balance": amount, "currency": "CNY"}, nil
}

func (m *MoonshotModel) CheckConnection(ctx context.Context, apiConfig *APIConfig) error {
	apiConfig = apiConfig.withContext(ctx)

	_, err := m.ListModels(ctx, apiConfig)
	return err
}

func (m *MoonshotModel) Rerank(ctx context.Context, modelName *string, query string, texts []string, apiConfig *APIConfig, rerankConfig *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	return nil, fmt.Errorf("%s: rerank is not supported", m.Name())
}
