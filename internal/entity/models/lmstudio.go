// Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at http://www.apache.org/licenses/LICENSE-2.0
package models

import (
	"context"
	"fmt"
	"net/http"
	"strings"

	"multirag/internal/common"
)

// LMStudioModel implements standard OpenAI-compatible LM Studio chat and discovery.
type LMStudioModel struct{ *openAIChatDriver }

func NewLMStudioModel(urls map[string]string, suffix URLSuffix) *LMStudioModel {
	d := newOpenAIChatDriver(urls, suffix, "LM-Studio", lmStudioBody)
	d.parser = OpenAIParserConfig
	d.sseEvents = true
	d.optionalAPIKey = true
	d.httpClient.Transport = localModelTransport()
	d.splitReasoning = true
	return &LMStudioModel{d}
}

func lmStudioBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]interface{}, error) {
	if strings.TrimSpace(name) == "" {
		return nil, fmt.Errorf("lmstudio: model name is required")
	}
	body, err := aliyunChatBody(name, messages, config, stream)
	if err != nil {
		return nil, err
	}
	delete(body, "enable_thinking")
	if config != nil && config.Thinking != nil {
		mode := "disabled"
		if *config.Thinking {
			mode = "enabled"
		}
		body["thinking"] = map[string]string{"type": mode}
	}

	return body, nil
}

func (l *LMStudioModel) ListModels(ctx context.Context, config *APIConfig) ([]ListModelResponse, error) {
	local, cancel := modelCallConfig(ctx, config)
	defer cancel()
	resp, err := l.request(http.MethodGet, l.URLSuffix.Models, local, nil)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var result ModelList
	if err := decodeBoundedModelJSON(resp.Body, &result); err != nil {
		return nil, err
	}
	if modelResponseHasError(result.Error) {
		return nil, fmt.Errorf("lmstudio: model list error")
	}
	if result.Models == nil {
		return nil, fmt.Errorf("lmstudio: missing model list")
	}
	names := make([]string, 0, len(result.Models))
	for _, item := range result.Models {
		if strings.TrimSpace(item.ID) == "" {
			return nil, fmt.Errorf("lmstudio: invalid model ID")
		}
		names = append(names, item.ID)
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	return ParseListModel(config, l.Name(), names, nil)
}

func (l *LMStudioModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	api = api.withContext(ctx)

	return embedHTTPWithConfig(l.httpClient, l.BaseURL, l.URLSuffix.Embedding, name, texts, api, config, embeddingHTTPOptions{optionalAPIKey: true, fallbackRegion: true})
}
func (l *LMStudioModel) Rerank(ctx context.Context, name *string, query string, texts []string, api *APIConfig, rerankConfig *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	return nil, fmt.Errorf("lmstudio: rerank is not implemented")
}
func (l *LMStudioModel) Balance(ctx context.Context, api *APIConfig) (map[string]interface{}, error) {
	return nil, fmt.Errorf("lmstudio: balance is not implemented")
}
func (l *LMStudioModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	api = api.withContext(ctx)

	_, err := l.ListModels(ctx, api)
	return err
}

var _ ModelDriver = (*LMStudioModel)(nil)
