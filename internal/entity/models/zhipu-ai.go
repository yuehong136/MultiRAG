//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package models

import (
	"context"
	"fmt"
	"multirag/internal/common"
	"strings"
)

type ZhipuAIModel struct{ *openAIChatDriver }

func NewZhipuAIModel(baseURL map[string]string, suffix URLSuffix) *ZhipuAIModel {
	d := newOpenAIChatDriver(baseURL, suffix, "zhipu", thinkingChatBody)
	d.parser = OpenAIParserConfig
	d.fragmentedToolIDs = true
	d.trimReasoning = true
	d.strictStream = true
	d.sseEvents = true
	d.terminalWithoutDelta = true
	return &ZhipuAIModel{d}
}

func (z *ZhipuAIModel) resolveBaseURL(region *string) (string, error) {
	regionName := "default"
	if region != nil && *region != "" {
		regionName = *region
	}

	baseURL := z.BaseURL[regionName]
	if baseURL == "" {
		return "", fmt.Errorf("no base URL configured for region %q", regionName)
	}
	return strings.TrimRight(baseURL, "/"), nil
}

func joinModelURL(baseURL, suffix string) string {
	return baseURL + "/" + strings.TrimLeft(suffix, "/")
}

// Zhipu returns reasoning even when its caller has disabled thinking.
func (z *ZhipuAIModel) ChatWithMessages(ctx context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, usage *common.ModelUsage) (*ChatResponse, error) {
	reply, err := z.openAIChatDriver.ChatWithMessages(ctx, name, messages, api, config, usage)
	if reply != nil && (config == nil || config.Thinking == nil || !*config.Thinking) {
		reply.ReasoningContent = nil
	}
	return reply, err
}

// Embed uses indexed batches and the shared strict decoder.
func (z *ZhipuAIModel) Embed(ctx context.Context, modelName *string, texts []string, apiConfig *APIConfig, embeddingConfig *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	apiConfig = apiConfig.withContext(ctx)

	return embedHTTPWithConfig(z.httpClient, z.BaseURL, z.URLSuffix.Embedding, modelName, texts, apiConfig, embeddingConfig)
}

func (z *ZhipuAIModel) ListModels(ctx context.Context, apiConfig *APIConfig) ([]ListModelResponse, error) {
	apiConfig = apiConfig.withContext(ctx)

	names, err := listProviderModels(z.httpClient, z.BaseURL, z.URLSuffix.Models, apiConfig)
	return ParseListModel(apiConfig, z.Name(), names, err)
}

func (z *ZhipuAIModel) Balance(ctx context.Context, apiConfig *APIConfig) (map[string]interface{}, error) {
	return nil, fmt.Errorf("balance query is not available for Zhipu AI")
}

func (z *ZhipuAIModel) CheckConnection(ctx context.Context, apiConfig *APIConfig) error {
	apiConfig = apiConfig.withContext(ctx)

	return checkBearerEndpointConnection(z.httpClient, z.BaseURL, z.URLSuffix.Files, apiConfig, z.Name())
}

// Rerank returns validated indexed results, ordered by relevance.
func (z *ZhipuAIModel) Rerank(ctx context.Context, modelName *string, query string, texts []string, apiConfig *APIConfig, rerankConfig *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	apiConfig = apiConfig.withContext(ctx)

	return rerankHTTP(z.httpClient, z.BaseURL, z.URLSuffix.Rerank, modelName, query, texts, apiConfig, rerankConfig, nil)
}
