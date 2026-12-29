// Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
// Licensed under the Apache License, Version 2.0.
package models

import (
	"context"
	"fmt"
	"time"

	"multirag/internal/common"
)

// LocalAIModel uses a tenant endpoint, optional authentication, and no media capability.
type LocalAIModel struct{ *openAIChatDriver }

func NewLocalAIModel(urls map[string]string, suffix URLSuffix) *LocalAIModel {
	d := newOpenAIChatDriver(urls, suffix, "LocalAI", localAIChatBody)
	d.parser = OpenAIParserConfig
	d.optionalAPIKey = true
	d.httpClient.Transport = localModelTransport()
	d.thinkingAlias = true
	d.streamIdleTimeout = 60 * time.Second
	return &LocalAIModel{d}
}

func localAIChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]interface{}, error) {
	body, err := openAIChatBody(name, messages, config, stream)
	if err != nil {
		return nil, err
	}
	if config != nil {
		if stream && config.Stream != nil && !*config.Stream {
			return nil, fmt.Errorf("LocalAI: stream must be true")
		}
		if config.Thinking != nil {
			body["enable_thinking"] = *config.Thinking
		}
		if config.Effort != nil && *config.Effort != "" {
			body["reasoning_effort"] = *config.Effort
		}
	}
	return body, nil
}
func (l *LocalAIModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	api = api.withContext(ctx)

	return embedHTTPWithConfig(l.httpClient, l.BaseURL, l.URLSuffix.Embedding, name, texts, api, config, embeddingHTTPOptions{optionalAPIKey: true})
}
func (l *LocalAIModel) Rerank(ctx context.Context, name *string, query string, texts []string, api *APIConfig, config *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	api = api.withContext(ctx)

	return rerankHTTP(l.httpClient, l.BaseURL, l.URLSuffix.Rerank, name, query, texts, api, config, map[string]any{"return_documents": nil}, rerankHTTPOptions{optionalAPIKey: true})
}
func (l *LocalAIModel) ListModels(ctx context.Context, api *APIConfig) ([]ListModelResponse, error) {
	api = api.withContext(ctx)

	names, err := listProviderModels(l.httpClient, l.BaseURL, l.URLSuffix.Models, api, false)
	return ParseListModel(api, l.Name(), names, err)
}
func (l *LocalAIModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	api = api.withContext(ctx)
	_, err := l.ListModels(ctx, api)
	return err
}
func (l *LocalAIModel) Balance(ctx context.Context, api *APIConfig) (map[string]interface{}, error) {
	return nil, fmt.Errorf("%w: LocalAI balance", ErrUnsupportedCapability)
}

var _ ModelDriver = (*LocalAIModel)(nil)
