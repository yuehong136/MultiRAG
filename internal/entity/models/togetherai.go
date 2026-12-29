package models

import (
	"context"
	"fmt"
	"net/http"
	"strings"

	"multirag/internal/common"
)

type TogetherAIModel struct{ *openAIChatDriver }

func NewTogetherAIModel(urls map[string]string, suffix URLSuffix) *TogetherAIModel {
	d := newOpenAIChatDriver(urls, suffix, "togetherai", togetherAIChatBody)
	d.parser = OpenAIParserConfig
	// Together can send two distinct reasoning fragments in the same delta.
	d.parser.ExtractStreamReasoning = nil
	d.reasoningAlias, d.rootFinishReason = true, true
	return &TogetherAIModel{d}
}

func togetherAIChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]any, error) {
	if stream && config != nil && config.Stream != nil && !*config.Stream {
		return nil, fmt.Errorf("togetherai: stream must be true")
	}
	body, err := openAIChatBody(name, messages, config, stream)
	if err != nil {
		return nil, err
	}
	if config != nil {
		if config.Thinking != nil {
			body["reasoning"] = map[string]any{"enabled": *config.Thinking}
		}
		if config.Effort != nil && strings.Contains(strings.ToLower(name), "gpt-oss") {
			body["reasoning_effort"] = *config.Effort
		}
	}
	return body, nil
}

func (t *TogetherAIModel) ListModels(ctx context.Context, api *APIConfig) ([]ListModelResponse, error) {
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	resp, err := t.request(http.MethodGet, t.URLSuffix.Models, local, nil)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var result *[]ModelListItem
	if err := decodeBoundedModelJSON(resp.Body, &result); err != nil || result == nil {
		return nil, fmt.Errorf("togetherai: invalid model list")
	}
	names, seen := make([]string, 0, len(*result)), map[string]bool{}
	for _, item := range *result {
		if strings.TrimSpace(item.ID) == "" || seen[item.ID] {
			return nil, fmt.Errorf("togetherai: invalid or duplicate model ID")
		}
		seen[item.ID] = true
		names = append(names, item.ID)
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	return ParseListModel(api, t.Name(), names, nil)
}

func (t *TogetherAIModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	api = api.withContext(ctx)

	_, err := t.ListModels(ctx, api)
	return err
}

func (t *TogetherAIModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	api = api.withContext(ctx)

	return embedHTTPWithConfig(t.httpClient, t.BaseURL, t.URLSuffix.Embedding, name, texts, api, config)
}

var _ ModelDriver = (*TogetherAIModel)(nil)
