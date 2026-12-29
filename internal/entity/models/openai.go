package models

import (
	"context"
	"strings"

	"multirag/internal/common"
)

// OpenAIModel supports chat, discovery and validated embeddings with optional dimensions.
type OpenAIModel struct{ *openAIChatDriver }

func NewOpenAIModel(baseURL map[string]string, suffix URLSuffix) *OpenAIModel {
	if suffix.Embedding == "" {
		suffix.Embedding = "embeddings"
	}
	d := newOpenAIChatDriver(baseURL, suffix, "openai", func(name string, msgs []Message, cfg *ChatConfig, stream bool) (map[string]interface{}, error) {
		body, err := openAIChatBody(name, msgs, cfg, stream)
		if err != nil {
			return nil, err
		}
		if stream {
			body["stream_options"] = map[string]any{"include_usage": true}
		}
		addBoundChatTools(body, cfg, stream)
		if cfg != nil {
			if cfg.FrequencyPenalty != nil {
				body["frequency_penalty"] = *cfg.FrequencyPenalty
			}
			if cfg.PresencePenalty != nil {
				body["presence_penalty"] = *cfg.PresencePenalty
			}
		}
		if strings.Contains(strings.ToLower(name), "qwen3") {
			body["enable_thinking"] = RequiresQwen3Thinking(name) || (cfg != nil && cfg.Thinking != nil && *cfg.Thinking)
		}
		return body, nil
	})
	d.httpClient.CheckRedirect = rejectModelRedirect
	return &OpenAIModel{d}
}

func (o *OpenAIModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	return embedHTTPWithConfig(o.httpClient, o.BaseURL, o.URLSuffix.Embedding, name, texts, local, config)
}

var _ ModelDriver = (*OpenAIModel)(nil)
