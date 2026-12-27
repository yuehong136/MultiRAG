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
	"maps"
	"net/http"
	"strings"

	"multirag/internal/common"
)

// XAIModel implements standard OpenAI-compatible xAI chat and discovery.
type XAIModel struct {
	*DummyModel
	httpClient *http.Client
}

func NewXAIModel(baseURL map[string]string, suffix URLSuffix) *XAIModel {
	return &XAIModel{DummyModel: NewDummyModel(maps.Clone(baseURL), suffix), httpClient: &http.Client{Transport: providerModelTransport, CheckRedirect: rejectModelRedirect}}
}
func (x *XAIModel) Name() string { return "xai" }

func xaiBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]interface{}, error) {
	body, err := aliyunChatBody(name, messages, config, stream)
	if err != nil {
		return nil, err
	}
	delete(body, "enable_thinking")

	return body, nil
}

func (x *XAIModel) request(method, suffix string, config *APIConfig, body interface{}) (*http.Response, error) {
	if config == nil || config.APIKey == nil || strings.TrimSpace(*config.APIKey) == "" {
		return nil, fmt.Errorf("xai: API key is required")
	}
	suffix = strings.Trim(strings.TrimSpace(suffix), "/")
	if suffix == "" {
		return nil, fmt.Errorf("xai: endpoint suffix is missing")
	}
	baseURL, err := resolveModelBaseURL(x.BaseURL, config.Region)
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
	resp, err := x.httpClient.Do(req)
	if err != nil {
		return nil, fmt.Errorf("xai request: %w", err)
	}
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		return nil, fmt.Errorf("xai request failed (HTTP %d)", resp.StatusCode)
	}
	return resp, nil
}

func (x *XAIModel) chat(name string, messages []Message, apiConfig *APIConfig, config *ChatConfig) (*ChatResponse, error) {
	body, err := xaiBody(name, messages, config, false)
	if err != nil {
		return nil, err
	}
	local, cancel := modelCallConfig(requestContext(apiConfig), apiConfig)
	defer cancel()
	resp, err := x.request(http.MethodPost, x.URLSuffix.Chat, local, body)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if body["tools"] != nil {
		return decodeIndexedToolResponse(resp.Body, local, body["tools"])
	}
	var result aliyunChatResponse
	if err := json.NewDecoder(resp.Body).Decode(&result); err != nil {
		return nil, fmt.Errorf("xai: decode response: %w", err)
	}
	if len(result.Error) != 0 && string(result.Error) != "null" {
		return nil, fmt.Errorf("xai: provider returned an error")
	}
	if len(result.Choices) == 0 || result.Choices[0].Message.Content == nil || *result.Choices[0].Message.Content == "" {
		return nil, fmt.Errorf("xai: no text answer")
	}
	message := result.Choices[0].Message
	return &ChatResponse{Answer: message.Content, ReasoningContent: message.ReasoningContent}, nil
}
func (x *XAIModel) ChatWithMessages(ctx context.Context, name string, messages []Message, apiConfig *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage) (*ChatResponse, error) {
	apiConfig = apiConfig.withContext(ctx)

	return x.chat(name, messages, apiConfig, config)
}

func (x *XAIModel) ChatStreamlyWithSender(ctx context.Context, name string, messages []Message, apiConfig *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage, sender func(*string, *string) error) error {
	apiConfig, cancelCall := modelStreamConfig(ctx, apiConfig)
	defer cancelCall()
	if sender == nil {
		return fmt.Errorf("stream sender is required")
	}
	body, err := xaiBody(name, messages, config, true)
	if err != nil {
		return err
	}
	resp, err := x.request(http.MethodPost, x.URLSuffix.Chat, apiConfig, body)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if body["tools"] != nil {
		return readIndexedToolStream(resp.Body, apiConfig, false, sender, config, modelUsage)
	}
	scanner := bufio.NewScanner(resp.Body)
	scanner.Buffer(make([]byte, 64*1024), 4*1024*1024)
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
				return fmt.Errorf("xai: stream returned no text answer")
			}
			if err := requestContext(apiConfig).Err(); err != nil {
				return err
			}
			return sender(&data, nil)
		}
		var event struct {
			Choices []struct {
				FinishReason *string `json:"finish_reason"`
				Delta        struct {
					Content   *string `json:"content"`
					Reasoning *string `json:"reasoning_content"`
				} `json:"delta"`
			} `json:"choices"`
			Error json.RawMessage `json:"error"`
			Usage json.RawMessage `json:"usage"`
		}
		if err := json.Unmarshal([]byte(data), &event); err != nil {
			return fmt.Errorf("xai: decode stream: %w", err)
		}
		if len(event.Error) != 0 && string(event.Error) != "null" {
			return fmt.Errorf("xai: provider stream error")
		}
		if len(event.Choices) == 0 {
			if len(event.Usage) > 0 && string(event.Usage) != "null" {
				continue
			}
			return fmt.Errorf("xai: stream event has no choices")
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
		if finish := event.Choices[0].FinishReason; finish != nil && *finish != "" {
			if !receivedAnswer {
				return fmt.Errorf("xai: stream returned no text answer")
			}
			if err := requestContext(apiConfig).Err(); err != nil {
				return err
			}
			done := "[DONE]"
			return sender(&done, nil)
		}
	}
	if err := scanner.Err(); err != nil {
		return err
	}
	return io.ErrUnexpectedEOF
}
func (x *XAIModel) ListModels(ctx context.Context, config *APIConfig) ([]ListModelResponse, error) {
	local, cancel := modelCallConfig(ctx, config)
	defer cancel()
	resp, err := x.request(http.MethodGet, x.URLSuffix.Models, local, nil)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	names, err := strictProviderModelNames(resp.Body)
	if err == nil {
		err = requestContext(local).Err()
	}
	return ParseListModel(config, x.Name(), names, err)
}

func (x *XAIModel) CheckConnection(ctx context.Context, config *APIConfig) error {
	config = config.withContext(ctx)

	names, err := x.ListModels(ctx, config)
	if err != nil {
		return err
	}
	if len(names) == 0 {
		return fmt.Errorf("xai: model list is empty")
	}
	return nil
}
