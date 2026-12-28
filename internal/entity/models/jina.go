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
	d.reasoningAlias, d.reasoningFallback = true, true
	return &JinaModel{d}
}

func (j *JinaModel) ChatWithMessages(ctx context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage) (*ChatResponse, error) {
	reply, err := j.openAIChatDriver.ChatWithMessages(ctx, name, messages, api, config, modelUsage)
	if err == nil && reply.ReasoningContent != nil && (config == nil || config.Tools == nil) {
		trimmed := strings.TrimPrefix(*reply.ReasoningContent, "\n")
		reply.ReasoningContent = &trimmed
	}
	return reply, err
}

func (j *JinaModel) ChatStreamlyWithSender(ctx context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage, sender func(*string, *string) error) error {
	api = api.withContext(ctx)

	// A tool-bound Agent streams the next model response, including its
	// final text answer. Plain Jina chat still uses the non-streaming API.
	if config == nil || config.Tools == nil {
		resetToolStream(config, modelUsage)
		return j.DummyModel.ChatStreamlyWithSender(ctx, name, messages, api, config, modelUsage, sender)
	}
	return j.openAIChatDriver.ChatStreamlyWithSender(ctx, name, messages, api, config, modelUsage, sender)
}
func (j *JinaModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	api = api.withContext(ctx)

	options := embeddingHTTPOptions{usage: modelUsage, multivector: true}
	// Task-aware Jina models distinguish document and query embeddings. Older
	// v2/CLIP models retain their original payload without an unsupported task.
	if name != nil && (strings.HasPrefix(*name, "jina-embeddings-v3") || strings.HasPrefix(*name, "jina-embeddings-v4") || strings.HasPrefix(*name, "jina-embeddings-v5")) {
		task := "retrieval.passage"
		if config != nil && config.Query {
			task = "retrieval.query"
		}
		options.parameters = map[string]any{"task": task}
		if strings.HasPrefix(*name, "jina-embeddings-v4") {
			options.parameters["return_multivector"] = true
		}
	}
	return embedHTTPWithConfig(j.httpClient, j.BaseURL, j.URLSuffix.Embedding, name, texts, api, config, options)
}
func (j *JinaModel) Rerank(ctx context.Context, name *string, query string, texts []string, api *APIConfig, config *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	api = api.withContext(ctx)

	return rerankHTTP(j.httpClient, j.BaseURL, j.URLSuffix.Rerank, name, query, texts, api, config, nil, rerankHTTPOptions{usage: modelUsage})
}

var _ ModelDriver = (*JinaModel)(nil)
