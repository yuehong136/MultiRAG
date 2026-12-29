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
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"

	"multirag/internal/common"
)

// GiteeModel implements ModelDriver for Gitee
type GiteeModel struct{ *openAIChatDriver }

func NewGiteeModel(urls map[string]string, suffix URLSuffix) *GiteeModel {
	d := newOpenAIChatDriver(urls, suffix, "GiteeAI", giteeChatBody)
	d.parser = OpenAIParserConfig
	d.sseEvents = true
	d.inlineThink, d.trimReasoning, d.fragmentedToolIDs = true, true, true
	d.strictStream, d.terminalWithoutDelta, d.rejectNonzeroCode = true, true, true
	return &GiteeModel{d}
}

func giteeChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]any, error) {
	if strings.TrimSpace(name) == "" {
		return nil, fmt.Errorf("model is required")
	}
	body, err := thinkingChatBody(name, messages, config, stream)
	if !stream {
		delete(body, "do_sample")
	}
	return body, err
}

// Only the synchronous Qwen and GLM requests use the separate endpoint.
// Select it on a request-local copy so parallel streams keep their URL.
func (m *GiteeModel) ChatWithMessages(ctx context.Context, name string, messages []Message, api *APIConfig, cfg *ChatConfig, usage *common.ModelUsage) (*ChatResponse, error) {
	d := *m.openAIChatDriver
	d.inlineThink, d.splitReasoning = false, true
	class := chatModelClass(name, cfg)
	if (class == "qwen" || class == "glm") && d.URLSuffix.Chat != "" && d.URLSuffix.AsyncChat != "" {
		instance := *d.DummyModel
		instance.URLSuffix.Chat = d.URLSuffix.AsyncChat
		d.DummyModel = &instance
	}
	return d.ChatWithMessages(ctx, name, messages, api, cfg, usage)
}

// Embed returns indexed embeddings for a list of texts
func (m *GiteeModel) Embed(ctx context.Context, modelName *string, texts []string, apiConfig *APIConfig, embeddingConfig *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	apiConfig = apiConfig.withContext(ctx)

	return embedHTTPWithConfig(m.httpClient, m.BaseURL, m.URLSuffix.Embedding, modelName, texts, apiConfig, embeddingConfig, embeddingHTTPOptions{fallbackRegion: true, usage: modelUsage})
}

// getMetadata keeps public discovery separate from authenticated account queries.
// Instance endpoint maps are already isolated by the service boundary.
func (m *GiteeModel) getMetadata(suffix, action string, api *APIConfig, authenticated bool) (*http.Response, error) {
	if authenticated && (api.APIKey == nil || strings.TrimSpace(*api.APIKey) == "") {
		return nil, fmt.Errorf("gitee: %s API key is required", action)
	}
	if strings.Trim(suffix, "/ ") == "" {
		return nil, fmt.Errorf("gitee: %s endpoint is missing", action)
	}
	base, err := resolveModelBaseURL(m.BaseURL, api.Region)
	if err != nil {
		return nil, fmt.Errorf("gitee: %s region endpoint is missing", action)
	}
	req, err := http.NewRequestWithContext(requestContext(api), http.MethodGet, joinModelURL(base, suffix), nil)
	if err != nil {
		return nil, fmt.Errorf("gitee: invalid %s endpoint", action)
	}
	req.Header.Set("Accept", "application/json")
	if authenticated {
		req.Header.Set("Authorization", "Bearer "+strings.TrimSpace(*api.APIKey))
	}
	client := *m.httpClient
	client.CheckRedirect = rejectModelRedirect
	resp, err := client.Do(req)
	if err != nil {
		if err := requestContext(api).Err(); err != nil {
			return nil, err
		}
		return nil, fmt.Errorf("gitee: %s request failed", action)
	}
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		return nil, fmt.Errorf("gitee: %s request failed (HTTP %d)", action, resp.StatusCode)
	}
	return resp, nil
}

func (m *GiteeModel) ListModels(ctx context.Context, api *APIConfig) ([]ListModelResponse, error) {
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	resp, err := m.getMetadata(m.URLSuffix.Models, "discovery", local, false)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	names, err := strictProviderModelNames(resp.Body)
	if ctxErr := requestContext(local).Err(); ctxErr != nil {
		return nil, ctxErr
	}
	if err != nil {
		return nil, fmt.Errorf("gitee: invalid discovery response")
	}
	return ParseListModel(api, m.Name(), names, nil)
}

func (m *GiteeModel) Balance(ctx context.Context, api *APIConfig) (map[string]interface{}, error) {
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	resp, err := m.getMetadata(m.URLSuffix.Balance, "balance", local, true)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var payload struct {
		Balance *float64        `json:"balance"`
		Error   json.RawMessage `json:"error"`
		Code    json.RawMessage `json:"code"`
	}
	err = decodeBoundedModelJSON(resp.Body, &payload)
	if ctxErr := requestContext(local).Err(); ctxErr != nil {
		return nil, ctxErr
	}
	if err != nil || payload.Balance == nil || len(payload.Error) > 0 && string(payload.Error) != "null" {
		return nil, fmt.Errorf("gitee: invalid balance response")
	}
	if err := validateModelResponseCode(payload.Code); err != nil {
		return nil, fmt.Errorf("gitee: balance provider error")
	}
	return map[string]interface{}{"balance": *payload.Balance, "currency": "CNY"}, nil
}

func (m *GiteeModel) CheckConnection(ctx context.Context, apiConfig *APIConfig) error {
	apiConfig, cancelCall := modelCallConfig(ctx, apiConfig)
	defer cancelCall()
	resp, err := m.getMetadata(m.URLSuffix.Status, "connection", apiConfig, true)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	_, err = io.Copy(io.Discard, io.LimitReader(resp.Body, 64*1024))
	return err
}

// Rerank returns validated indexed results, ordered by relevance.
func (m *GiteeModel) Rerank(ctx context.Context, modelName *string, query string, texts []string, apiConfig *APIConfig, rerankConfig *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	apiConfig = apiConfig.withContext(ctx)

	return rerankHTTP(m.httpClient, m.BaseURL, m.URLSuffix.Rerank, modelName, query, texts, apiConfig, rerankConfig, nil, rerankHTTPOptions{usage: modelUsage})
}
