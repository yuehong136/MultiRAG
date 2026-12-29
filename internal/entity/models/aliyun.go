//
// Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.
//

package models

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"net/http"
	"strings"

	"multirag/internal/common"
)

// AliyunModel implements the DashScope OpenAI-compatible chat API.
type AliyunModel struct {
	BaseURL    map[string]string
	URLSuffix  URLSuffix
	httpClient *http.Client
}

// NewAliyunModel creates a DashScope driver for the configured regions.
func NewAliyunModel(baseURL map[string]string, urlSuffix URLSuffix) *AliyunModel {
	return &AliyunModel{
		BaseURL:    maps.Clone(baseURL),
		URLSuffix:  urlSuffix,
		httpClient: &http.Client{Transport: hostedModelTransport(), CheckRedirect: rejectModelRedirect},
	}
}

func (m *AliyunModel) Name() string { return "Tongyi-Qianwen" }

func (m *AliyunModel) endpoint(config *APIConfig, suffix string) (string, string, error) {
	if config == nil || config.APIKey == nil || strings.TrimSpace(*config.APIKey) == "" {
		return "", "", errors.New("aliyun: API key is required")
	}
	region := "default"
	if config.Region != nil && *config.Region != "" {
		region = *config.Region
	}
	baseURL := m.BaseURL[region]
	if baseURL == "" {
		return "", "", fmt.Errorf("aliyun: no base URL configured for region %q", region)
	}
	if suffix == "" {
		return "", "", errors.New("aliyun: endpoint suffix is missing")
	}
	return strings.TrimRight(baseURL, "/") + "/" + strings.TrimLeft(suffix, "/"), strings.TrimSpace(*config.APIKey), nil
}

func aliyunChatBody(modelName string, messages []Message, config *ChatConfig, stream bool) (map[string]interface{}, error) {
	if modelName == "" {
		return nil, errors.New("aliyun: model name is required")
	}
	body, err := boundChatBody(modelName, messages, config, stream)
	if err != nil {
		return nil, err
	}
	if config != nil {
		if config.Thinking != nil {
			body["enable_thinking"] = *config.Thinking
		}
		if config.Tools != nil {
			body["tool_choice"] = aliyunToolChoice(modelName, messages, config.ToolChoice)
		}
	}
	return body, nil
}

// DashScope enables Qwen3 reasoning by default. Apply our default only at
// the DashScope endpoint, since other drivers also build on aliyunChatBody.
func applyQwen3ThinkingDefault(modelName string, body map[string]any) {
	if RequiresQwen3Thinking(modelName) {
		body["enable_thinking"] = true
	} else if _, set := body["enable_thinking"]; !set && strings.Contains(strings.ToLower(modelName), "qwen3") {
		body["enable_thinking"] = false
	}
}

// A Flash model can otherwise repeat the same tool call until the step limit.
// Stop at the current turn so that earlier tool use cannot disable a new ask.
func aliyunToolChoice(modelName string, messages []Message, configured *string) string {
	if configured != nil && strings.TrimSpace(*configured) != "" && !strings.EqualFold(strings.TrimSpace(*configured), "auto") {
		return *configured
	}
	if strings.HasPrefix(strings.ToLower(strings.TrimSpace(modelName)), "qwen-flash") {
		for i := len(messages) - 1; i >= 0; i-- {
			switch messages[i].Role {
			case "user":
				return "auto"
			case "tool":
				if messages[i].ToolCallID != "" {
					return "none"
				}
			}
		}
	}
	return "auto"
}

func (m *AliyunModel) request(method, suffix string, config *APIConfig, body interface{}) (*http.Response, error) {
	endpoint, apiKey, err := m.endpoint(config, suffix)
	if err != nil {
		return nil, err
	}
	var requestBody io.Reader
	if body != nil {
		data, marshalErr := json.Marshal(body)
		if marshalErr != nil {
			return nil, fmt.Errorf("aliyun: encode request: %w", marshalErr)
		}
		requestBody = bytes.NewReader(data)
	}
	req, err := http.NewRequestWithContext(requestContext(config), method, endpoint, requestBody)
	if err != nil {
		return nil, fmt.Errorf("aliyun: create request: %w", err)
	}
	req.Header.Set("Authorization", "Bearer "+apiKey)
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := m.httpClient.Do(req)
	if err != nil {
		return nil, fmt.Errorf("aliyun: send request: %w", err)
	}
	if resp.StatusCode != http.StatusOK {
		defer resp.Body.Close()
		return nil, fmt.Errorf("aliyun: API request failed with status %d", resp.StatusCode)
	}
	return resp, nil
}

type aliyunChatResponse struct {
	Choices []struct {
		Message struct {
			Content          *string `json:"content"`
			ReasoningContent *string `json:"reasoning_content"`
		} `json:"message"`
	} `json:"choices"`
	Error json.RawMessage `json:"error"`
}

func (m *AliyunModel) chat(modelName string, messages []Message, apiConfig *APIConfig, chatConfig *ChatConfig) (*ChatResponse, error) {
	apiConfig, cancelCall := modelCallConfig(requestContext(apiConfig), apiConfig)
	defer cancelCall()
	body, err := aliyunChatBody(modelName, messages, chatConfig, false)
	if err != nil {
		return nil, err
	}
	applyQwen3ThinkingDefault(modelName, body)
	resp, err := m.request(http.MethodPost, m.URLSuffix.Chat, apiConfig, body)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	response, err := decodeLegacyChatWithTools(resp.Body, chatConfig != nil && chatConfig.Tools != nil)
	if ctxErr := requestContext(apiConfig).Err(); ctxErr != nil {
		return nil, ctxErr
	}
	if err != nil {
		return nil, err
	}
	if response.ReasoningContent != nil {
		trimmed := strings.TrimLeft(*response.ReasoningContent, "\n")
		response.ReasoningContent = &trimmed
	}
	return response, nil
}

// ChatWithMessages sends role-tagged messages through the same chat endpoint.
func (m *AliyunModel) ChatWithMessages(ctx context.Context, modelName string, messages []Message, apiConfig *APIConfig, chatConfig *ChatConfig, modelUsage *common.ModelUsage) (reply *ChatResponse, callErr error) {
	apiConfig = apiConfig.withContext(ctx)

	defer func() { reportChatUsage(modelUsage, apiConfig, reply, callErr) }()
	return m.chat(modelName, messages, apiConfig, chatConfig)
}

func (m *AliyunModel) ChatStreamlyWithSender(ctx context.Context, modelName string, messages []Message, apiConfig *APIConfig, chatConfig *ChatConfig, modelUsage *common.ModelUsage, sender func(*string, *string) error) error {
	apiConfig, cancelCall := modelStreamConfig(ctx, apiConfig)
	defer cancelCall()
	tools := chatConfig != nil && chatConfig.Tools != nil
	results := resetToolStream(chatConfig, modelUsage)
	if sender == nil {
		return fmt.Errorf("stream sender is required")
	}
	if chatConfig != nil && chatConfig.Stream != nil && !*chatConfig.Stream {
		return errors.New("aliyun: streaming requires stream=true")
	}
	body, err := aliyunChatBody(modelName, messages, chatConfig, true)
	if err != nil {
		return err
	}
	body["stream_options"] = map[string]bool{"include_usage": true}
	applyQwen3ThinkingDefault(modelName, body)
	resp, err := m.request(http.MethodPost, m.URLSuffix.Chat, apiConfig, body)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	// Ordinary text requests keep the existing strict [DONE] requirement.
	// Tool streams can also end with a complete finish_reason event.
	return readLegacyChatWithTools(resp.Body, apiConfig, !tools, sender, results, modelUsage)
}

func (m *AliyunModel) Embed(ctx context.Context, modelName *string, texts []string, apiConfig *APIConfig, embeddingConfig *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	apiConfig = apiConfig.withContext(ctx)

	return embedHTTPWithConfig(m.httpClient, m.BaseURL, m.URLSuffix.Embedding, modelName, texts, apiConfig, embeddingConfig, embeddingHTTPOptions{usage: modelUsage})
}

// ListModels checks the configured endpoint and returns model names.
func (m *AliyunModel) ListModels(ctx context.Context, apiConfig *APIConfig) ([]ListModelResponse, error) {
	apiConfig, cancelCall := modelCallConfig(ctx, apiConfig)
	defer cancelCall()
	resp, err := m.request(http.MethodGet, m.URLSuffix.Models, apiConfig, nil)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var result struct {
		Data   []ModelListItem `json:"data"`
		Output struct {
			Models []struct {
				Name string `json:"model_name"`
			} `json:"models"`
		} `json:"output"`
		Error json.RawMessage `json:"error"`
	}
	if err := decodeBoundedModelJSON(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("aliyun: decode model list: %w", err)
	}
	if len(result.Error) != 0 && string(result.Error) != "null" {
		return nil, errors.New("aliyun: model list error")
	}
	names := make([]string, 0, len(result.Data)+len(result.Output.Models))
	for _, item := range result.Data {
		if item.ID != "" {
			names = append(names, item.ID)
		}
	}
	for _, item := range result.Output.Models {
		if item.Name != "" {
			names = append(names, item.Name)
		}
	}
	return ParseListModel(apiConfig, m.Name(), names, nil)
}

func (m *AliyunModel) Balance(ctx context.Context, apiConfig *APIConfig) (map[string]interface{}, error) {
	return nil, errors.New("aliyun: balance is not supported")
}

func (m *AliyunModel) CheckConnection(ctx context.Context, apiConfig *APIConfig) error {
	apiConfig = apiConfig.withContext(ctx)

	_, err := m.ListModels(ctx, apiConfig)
	return err
}

// Rerank returns validated indexed results, ordered by relevance.
func (m *AliyunModel) Rerank(ctx context.Context, modelName *string, query string, texts []string, apiConfig *APIConfig, rerankConfig *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	apiConfig = apiConfig.withContext(ctx)

	return rerankHTTP(m.httpClient, m.BaseURL, m.URLSuffix.Rerank, modelName, query, texts, apiConfig, rerankConfig, nil, rerankHTTPOptions{usage: modelUsage})
}
