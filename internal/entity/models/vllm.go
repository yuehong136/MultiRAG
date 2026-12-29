// Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at http://www.apache.org/licenses/LICENSE-2.0
package models

import (
	"context"
	"fmt"
	"multirag/internal/common"
	"strings"
)

type VLLMModel struct{ *openAIChatDriver }

func NewVLLMModel(baseURL map[string]string, suffix URLSuffix) *VLLMModel {
	d := newOpenAIChatDriver(baseURL, suffix, "VLLM", vllmBody)
	d.parser = OpenAIParserConfig
	d.strictDiscovery = true
	d.optionalAPIKey = true
	d.requireStreamDone = true
	d.httpClient.Transport = localModelTransport()
	return &VLLMModel{d}
}

func vllmBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]interface{}, error) {
	body, err := aliyunChatBody(name, messages, config, stream)
	if err != nil {
		return nil, err
	}
	delete(body, "enable_thinking")
	explicit := config != nil && config.Thinking != nil
	if explicit || strings.Contains(strings.ToLower(name), "qwen3") {
		body["chat_template_kwargs"] = map[string]bool{"enable_thinking": RequiresQwen3Thinking(name) || (explicit && *config.Thinking)}
	}
	return body, nil
}

func (v *VLLMModel) CheckConnection(ctx context.Context, config *APIConfig) error {
	config = config.withContext(ctx)

	names, err := v.ListModels(ctx, config)
	if err != nil {
		return err
	}
	if len(names) == 0 {
		return fmt.Errorf("vllm: model list is empty")
	}
	return nil
}

// Embed uses the same OpenAI-compatible namespace as vLLM chat and discovery.
func (v *VLLMModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	api = api.withContext(ctx)

	return embedHTTPWithConfig(v.httpClient, v.BaseURL, v.URLSuffix.Embedding, name, texts, api, config, embeddingHTTPOptions{optionalAPIKey: true, fallbackRegion: true})
}
