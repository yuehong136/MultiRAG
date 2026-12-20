package models

import "strings"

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
		if cfg != nil {
			if cfg.Tools != nil {
				body["tools"] = cfg.Tools
				body["tool_choice"] = "auto"
				if cfg.ToolChoice != nil {
					body["tool_choice"] = *cfg.ToolChoice
				}
			}
			if cfg.FrequencyPenalty != nil {
				body["frequency_penalty"] = *cfg.FrequencyPenalty
			}
			if cfg.PresencePenalty != nil {
				body["presence_penalty"] = *cfg.PresencePenalty
			}
		}
		if strings.Contains(strings.ToLower(name), "qwen3") && (cfg == nil || cfg.Thinking == nil) {
			body["enable_thinking"] = false
		}
		return body, nil
	})
	d.httpClient.CheckRedirect = rejectModelRedirect
	return &OpenAIModel{d}
}

func (o *OpenAIModel) Embed(name *string, texts []string, api *APIConfig, config *EmbeddingConfig) ([]EmbeddingData, error) {
	local, cancel := modelCallConfig(api)
	defer cancel()
	return embedHTTPWithConfig(o.httpClient, o.BaseURL, o.URLSuffix.Embedding, name, texts, local, config)
}

var _ ModelDriver = (*OpenAIModel)(nil)
