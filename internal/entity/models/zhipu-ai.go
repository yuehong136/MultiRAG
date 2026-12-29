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
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"net/http"
	"strings"

	"multirag/internal/common"
)

// ZhipuAIModel implements ModelDriver for Zhipu AI
type ZhipuAIModel struct {
	BaseURL    map[string]string
	URLSuffix  URLSuffix
	httpClient *http.Client // Reusable HTTP client with connection pool
}

// NewZhipuAIModel creates a new Zhipu AI model instance
func NewZhipuAIModel(baseURL map[string]string, urlSuffix URLSuffix) *ZhipuAIModel {
	return &ZhipuAIModel{
		BaseURL:    maps.Clone(baseURL),
		URLSuffix:  urlSuffix,
		httpClient: &http.Client{Transport: hostedModelTransport(), CheckRedirect: rejectModelRedirect},
	}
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

func (z *ZhipuAIModel) Name() string {
	return "zhipu"
}

// ChatWithMessages sends multiple messages with roles and returns response
func (z *ZhipuAIModel) ChatWithMessages(ctx context.Context, modelName string, messages []Message, apiConfig *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage) (reply *ChatResponse, callErr error) {
	apiConfig = apiConfig.withContext(ctx)

	defer func() { reportReply(modelUsage, reply, callErr) }()
	if modelUsage != nil {
		modelUsage.RequestID = ""
	}
	apiConfig, cancelCall := modelCallConfig(ctx, apiConfig)
	defer cancelCall()
	body, err := thinkingChatBody(modelName, messages, config, false)
	if err != nil {
		return nil, err
	}
	resp, err := z.historyRequest(apiConfig, body)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	decoder := legacyChatDecoder{strictUsage: true}
	reply, err = decoder.decode(resp.Body, config != nil && config.Tools != nil)
	if ctxErr := requestContext(apiConfig).Err(); ctxErr != nil {
		return nil, ctxErr
	}
	if err != nil {
		return nil, err
	}
	if config == nil || config.Thinking == nil || !*config.Thinking {
		reply.ReasoningContent = nil
	} else if reply.ReasoningContent != nil {
		reason := strings.TrimPrefix(*reply.ReasoningContent, "\n")
		reply.ReasoningContent = &reason
	}
	if modelUsage != nil {
		modelUsage.RequestID = safeRequestID(decoder.requestID, apiConfig)
	}
	return reply, nil
}

func (z *ZhipuAIModel) historyRequest(apiConfig *APIConfig, body map[string]interface{}) (*http.Response, error) {
	if apiConfig == nil || apiConfig.APIKey == nil || strings.TrimSpace(*apiConfig.APIKey) == "" {
		return nil, fmt.Errorf("zhipu-ai: API key is required")
	}
	baseURL, err := z.resolveBaseURL(apiConfig.Region)
	if err != nil {
		return nil, err
	}
	data, err := json.Marshal(body)
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(requestContext(apiConfig), http.MethodPost, joinModelURL(baseURL, z.URLSuffix.Chat), bytes.NewReader(data))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+strings.TrimSpace(*apiConfig.APIKey))
	resp, err := z.httpClient.Do(req)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		return nil, fmt.Errorf("zhipu-ai: request failed (HTTP %d)", resp.StatusCode)
	}
	return resp, nil
}

func (z *ZhipuAIModel) ChatStreamlyWithSender(ctx context.Context, name string, messages []Message, apiConfig *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage, sender func(*string, *string) error) error {
	apiConfig = apiConfig.withContext(ctx)

	results := resetToolStream(config, modelUsage)
	if modelUsage != nil {
		modelUsage.RequestID = ""
	}
	apiConfig, cancelCall := modelStreamConfig(ctx, apiConfig)
	defer cancelCall()
	if sender == nil {
		return fmt.Errorf("zhipu-ai: sender is required")
	}
	body, err := thinkingChatBody(name, messages, config, true)
	if err != nil {
		return err
	}
	resp, err := z.historyRequest(apiConfig, body)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	decoder := legacyChatDecoder{fragmentedIDs: true, strictUsage: true}
	if err := decoder.stream(resp.Body, apiConfig, false, sender, results, modelUsage); err != nil {
		return err
	}
	if modelUsage != nil {
		modelUsage.RequestID = safeRequestID(decoder.requestID, apiConfig)
	}
	return nil
}

// Embed uses indexed batches and the shared strict decoder.
func (z *ZhipuAIModel) Embed(ctx context.Context, modelName *string, texts []string, apiConfig *APIConfig, embeddingConfig *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	apiConfig = apiConfig.withContext(ctx)

	return embedHTTPWithConfig(z.httpClient, z.BaseURL, z.URLSuffix.Embedding, modelName, texts, apiConfig, embeddingConfig)
}

func (z *ZhipuAIModel) ListModels(ctx context.Context, apiConfig *APIConfig) ([]ListModelResponse, error) {
	apiConfig = apiConfig.withContext(ctx)

	names, err := listProviderModels(z.httpClient, z.BaseURL, z.URLSuffix.Models, apiConfig, false)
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
