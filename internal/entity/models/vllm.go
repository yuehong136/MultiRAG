// Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at http://www.apache.org/licenses/LICENSE-2.0
package models

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"

	"multirag/internal/common"
)

// VLLMModel implements standard OpenAI-compatible vLLM chat and discovery.
type VLLMModel struct {
	*DummyModel
	httpClient *http.Client
}

func NewVLLMModel(baseURL map[string]string, suffix URLSuffix) *VLLMModel {
	return &VLLMModel{DummyModel: NewDummyModel(baseURL, suffix), httpClient: &http.Client{Transport: localModelTransport(), CheckRedirect: rejectModelRedirect}}
}
func (v *VLLMModel) Name() string { return "VLLM" }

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

func (v *VLLMModel) request(method, suffix string, config *APIConfig, body interface{}) (*http.Response, error) {
	if config == nil {
		config = &APIConfig{}
	}
	if suffix == "" {
		return nil, fmt.Errorf("vllm: endpoint suffix is missing")
	}
	baseURL, err := resolveModelBaseURL(v.BaseURL, config.Region)
	if err != nil {
		return nil, err
	}
	key := ""
	if config.APIKey != nil {
		key = strings.TrimSpace(*config.APIKey)
	}
	var reader io.Reader
	if body != nil {
		data, err := json.Marshal(body)
		if err != nil {
			return nil, err
		}
		reader = bytes.NewReader(data)
	}
	req, err := http.NewRequestWithContext(requestContext(config), method, joinModelURL(baseURL, suffix), reader)
	if err != nil {
		return nil, err
	}
	if key != "" {
		req.Header.Set("Authorization", "Bearer "+key)
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := v.httpClient.Do(req)
	if err != nil {
		return nil, fmt.Errorf("vllm request: %w", err)
	}
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		return nil, fmt.Errorf("vllm request failed (HTTP %d)", resp.StatusCode)
	}
	return resp, nil
}

func (v *VLLMModel) chat(name string, messages []Message, apiConfig *APIConfig, config *ChatConfig) (*ChatResponse, error) {
	apiConfig, cancelCall := modelCallConfig(requestContext(apiConfig), apiConfig)
	defer cancelCall()
	body, err := vllmBody(name, messages, config, false)
	if err != nil {
		return nil, err
	}
	resp, err := v.request(http.MethodPost, v.URLSuffix.Chat, apiConfig, body)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if body["tools"] != nil {
		return decodeIndexedToolResponse(resp.Body, apiConfig, body["tools"])
	}
	var result chatReplyWithUsage
	if err := json.NewDecoder(resp.Body).Decode(&result); err != nil {
		return nil, fmt.Errorf("vllm: decode response: %w", err)
	}
	if len(result.Error) != 0 && string(result.Error) != "null" {
		return nil, fmt.Errorf("vllm: provider returned an error")
	}
	if len(result.Choices) == 0 || result.Choices[0].Message.Content == nil || *result.Choices[0].Message.Content == "" {
		return nil, fmt.Errorf("vllm: no text answer")
	}
	message := result.Choices[0].Message
	usage, err := result.Usage.counts()
	if err != nil {
		return nil, fmt.Errorf("vllm: %w", err)
	}
	return &ChatResponse{Answer: message.Content, ReasoningContent: message.ReasoningContent, Usage: usage}, nil
}
func (v *VLLMModel) ChatWithMessages(ctx context.Context, name string, messages []Message, apiConfig *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage) (reply *ChatResponse, callErr error) {
	apiConfig = apiConfig.withContext(ctx)

	defer func() { reportReply(modelUsage, reply, callErr) }()
	return v.chat(name, messages, apiConfig, config)
}

func (v *VLLMModel) ChatStreamlyWithSender(ctx context.Context, name string, messages []Message, apiConfig *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage, sender func(*string, *string) error) error {
	apiConfig = apiConfig.withContext(ctx)

	(*TokenUsage)(nil).report(modelUsage)
	if config != nil {
		config.UsageResult = nil
	}
	apiConfig, cancelCall := modelStreamConfig(ctx, apiConfig)
	defer cancelCall()
	if sender == nil {
		return fmt.Errorf("stream sender is required")
	}
	body, err := vllmBody(name, messages, config, true)
	if err != nil {
		return err
	}
	resp, err := v.request(http.MethodPost, v.URLSuffix.Chat, apiConfig, body)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if body["tools"] != nil {
		return readIndexedToolStream(resp.Body, apiConfig, true, sender, config, modelUsage)
	}
	scanner := bufio.NewScanner(resp.Body)
	scanner.Buffer(make([]byte, 64*1024), 4*1024*1024)
	var usage *TokenUsage
	receivedAnswer := false
	for scanner.Scan() {
		line := scanner.Text()
		if !strings.HasPrefix(line, "data:") {
			continue
		}
		data := strings.TrimSpace(strings.TrimPrefix(line, "data:"))
		if data == "" {
			continue
		}
		if data == "[DONE]" {
			if err := requestContext(apiConfig).Err(); err != nil {
				return err
			}
			if !receivedAnswer {
				return fmt.Errorf("vllm: stream returned no text answer")
			}
			return finishUsageStream(config, usage, modelUsage, sender)
		}
		var event struct {
			Choices []struct {
				Delta struct {
					Content   *string `json:"content"`
					Reasoning *string `json:"reasoning_content"`
				} `json:"delta"`
			} `json:"choices"`
			Usage *replyUsage     `json:"usage"`
			Error json.RawMessage `json:"error"`
		}
		if err := json.Unmarshal([]byte(data), &event); err != nil {
			return fmt.Errorf("vllm: decode stream: %w", err)
		}
		if len(event.Error) != 0 && string(event.Error) != "null" {
			return fmt.Errorf("vllm: provider stream error")
		}
		if event.Usage != nil {
			snapshot, err := event.Usage.counts()
			if err != nil {
				return fmt.Errorf("vllm: %w", err)
			}
			if snapshot != nil {
				usage = snapshot
			}
		}
		if len(event.Choices) == 0 {
			continue
		}
		delta := event.Choices[0].Delta
		if delta.Reasoning != nil && *delta.Reasoning != "" {
			if err := sender(nil, delta.Reasoning); err != nil {
				return err
			}
		}
		if delta.Content != nil && *delta.Content != "" {
			if err := sender(delta.Content, nil); err != nil {
				return err
			}
			receivedAnswer = true
		}
	}
	if err := scanner.Err(); err != nil {
		return err
	}
	return io.ErrUnexpectedEOF
}
func (v *VLLMModel) ListModels(ctx context.Context, config *APIConfig) ([]ListModelResponse, error) {
	config, cancel := modelCallConfig(ctx, config)
	defer cancel()
	resp, err := v.request(http.MethodGet, v.URLSuffix.Models, config, nil)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var result ModelList
	if err := decodeBoundedModelJSON(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("invalid model list")
	}
	if modelResponseHasError(result.Error) {
		return nil, fmt.Errorf("vllm: model list error")
	}
	if result.Models == nil {
		return nil, fmt.Errorf("vllm: missing model list")
	}
	names := make([]string, 0, len(result.Models))
	for _, item := range result.Models {
		if strings.TrimSpace(item.ID) == "" {
			return nil, fmt.Errorf("vllm: invalid model ID")
		}
		names = append(names, item.ID)
	}
	return ParseListModel(config, v.Name(), names, nil)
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
