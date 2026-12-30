// Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
// Licensed under the Apache License, Version 2.0.
package models

import (
	"context"
	"net/url"
	"strings"

	"multirag/internal/common"
)

// JinaModel supports chat, tool calls, embeddings, rerank and public model discovery.
type JinaModel struct{ *openAIChatDriver }

func NewJinaModel(urls map[string]string, suffix URLSuffix) *JinaModel {
	d := newOpenAIChatDriver(urls, suffix, "jina", jinaChatBody)
	d.optionalDiscoveryKey, d.trimReasoning, d.inlineThink = true, true, true
	d.strictDiscovery = true
	d.parser = OpenAIParserConfig
	return &JinaModel{d}
}

func jinaChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]any, error) {
	body, err := openAIChatBody(name, messages, config, stream)
	if err == nil && config != nil && config.Thinking != nil {
		body["enable_thinking"] = *config.Thinking
	}
	return body, err
}

// Only Jina's hosted endpoint needs a user turn in place of leading
// system messages. Copy the affected turn, including multimodal content.
func prepareJinaMessages(base string, messages []Message) []Message {
	endpoint, err := url.Parse(base)
	if err != nil || !strings.EqualFold(endpoint.Hostname(), "api.jina.ai") {
		return messages
	}
	var rules []string
	for _, m := range messages {
		if m.Role != "system" {
			break
		}
		text, ok := m.Content.(string)
		if !ok {
			return messages
		}
		rules = append(rules, text)
	}
	if len(rules) == 0 {
		return messages
	}
	out := append([]Message(nil), messages[len(rules):]...)
	prefix := strings.Join(rules, "\n\n")
	if len(out) == 0 || out[0].Role != "user" {
		return append([]Message{{Role: "user", Content: prefix}}, out...)
	}
	if content, ok := out[0].Content.(string); ok {
		out[0].Content = prefix + "\n\n" + content
	} else if parts, err := ContentParts(out[0].Content); err == nil {
		out[0].Content = append([]map[string]any{{"type": "text", "text": prefix}}, parts...)
	}
	return out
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
