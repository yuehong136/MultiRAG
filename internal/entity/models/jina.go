// Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
// Licensed under the Apache License, Version 2.0.
package models

import (
	"context"
	"strings"

	"multirag/internal/common"
)

// JinaModel supports chat, tool calls, embeddings, rerank and public model discovery.
type JinaModel struct{ *openAIChatDriver }

func NewJinaModel(urls map[string]string, suffix URLSuffix) *JinaModel {
	d := newOpenAIChatDriver(urls, suffix, "jina", openAIChatBody)
	d.optionalDiscoveryKey = true
	return &JinaModel{d}
}

func (j *JinaModel) ChatWithMessages(ctx context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage) (*ChatResponse, error) {
	return j.openAIChatDriver.ChatWithMessages(ctx, name, messages, api, config, modelUsage)
}

func (j *JinaModel) ChatStreamlyWithSender(ctx context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage, sender func(*string, *string) error) error {
	api = api.withContext(ctx)

	// A tool-bound Agent streams the next model response, including its
	// final text answer. Plain Jina chat still uses the non-streaming API.
	if config == nil || config.Tools == nil {
		return j.DummyModel.ChatStreamlyWithSender(ctx, name, messages, api, config, modelUsage, sender)
	}
	return j.openAIChatDriver.ChatStreamlyWithSender(ctx, name, messages, api, config, modelUsage, sender)
}
func (j *JinaModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	api = api.withContext(ctx)

	options := embeddingHTTPOptions{}
	// Task-aware Jina models distinguish document and query embeddings. Older
	// v2/CLIP models retain their original payload without an unsupported task.
	if name != nil && (strings.HasPrefix(*name, "jina-embeddings-v3") || strings.HasPrefix(*name, "jina-embeddings-v4") || strings.HasPrefix(*name, "jina-embeddings-v5")) {
		task := "retrieval.passage"
		if config != nil && config.Query {
			task = "retrieval.query"
		}
		options.parameters = map[string]any{"task": task}
	}
	return embedHTTPWithConfig(j.httpClient, j.BaseURL, j.URLSuffix.Embedding, name, texts, api, config, options)
}
func (j *JinaModel) Rerank(ctx context.Context, name *string, query string, texts []string, api *APIConfig, config *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	api = api.withContext(ctx)

	return rerankHTTP(j.httpClient, j.BaseURL, j.URLSuffix.Rerank, name, query, texts, api, config, nil)
}

var _ ModelDriver = (*JinaModel)(nil)
