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

// LMStudioModel implements standard OpenAI-compatible LM Studio chat and discovery.
type LMStudioModel struct {
	*DummyModel
	httpClient *http.Client
}

func NewLMStudioModel(baseURL map[string]string, suffix URLSuffix) *LMStudioModel {
	return &LMStudioModel{DummyModel: NewDummyModel(maps.Clone(baseURL), suffix), httpClient: &http.Client{Transport: localModelTransport(), CheckRedirect: rejectModelRedirect}}
}
func (l *LMStudioModel) Name() string { return "LM-Studio" }

func lmStudioBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]interface{}, error) {
	if strings.TrimSpace(name) == "" {
		return nil, fmt.Errorf("lmstudio: model name is required")
	}
	body, err := aliyunChatBody(name, messages, config, stream)
	if err != nil {
		return nil, err
	}
	delete(body, "enable_thinking")
	if config != nil && config.Thinking != nil {
		mode := "disabled"
		if *config.Thinking {
			mode = "enabled"
		}
		body["thinking"] = map[string]string{"type": mode}
	}

	return body, nil
}

func (l *LMStudioModel) request(method, suffix string, config *APIConfig, body interface{}) (*http.Response, error) {
	if config == nil {
		config = &APIConfig{}
	}
	if suffix == "" {
		return nil, fmt.Errorf("lmstudio: endpoint suffix is missing")
	}
	baseURL, err := resolveModelBaseURL(l.BaseURL, config.Region)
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
	resp, err := l.httpClient.Do(req)
	if err != nil {
		return nil, fmt.Errorf("lmstudio request: %w", err)
	}
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		return nil, fmt.Errorf("lmstudio request failed (HTTP %d)", resp.StatusCode)
	}
	return resp, nil
}

func (l *LMStudioModel) chat(name string, messages []Message, apiConfig *APIConfig, config *ChatConfig) (*ChatResponse, error) {
	body, err := lmStudioBody(name, messages, config, false)
	if err != nil {
		return nil, err
	}
	local, cancel := modelCallConfig(requestContext(apiConfig), apiConfig)
	defer cancel()
	resp, err := l.request(http.MethodPost, l.URLSuffix.Chat, local, body)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if body["tools"] != nil {
		return decodeIndexedToolResponse(resp.Body, local, body["tools"])
	}
	var result aliyunChatResponse
	if err := decodeBoundedModelJSON(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("lmstudio: decode response: %w", err)
	}
	if len(result.Error) != 0 && string(result.Error) != "null" {
		return nil, fmt.Errorf("lmstudio: provider returned an error")
	}
	if len(result.Choices) == 0 || result.Choices[0].Message.Content == nil || *result.Choices[0].Message.Content == "" {
		return nil, fmt.Errorf("lmstudio: no text answer")
	}
	message := result.Choices[0].Message
	answer, reasoning := message.Content, message.ReasoningContent
	if reasoning == nil {
		class := ModelClassFromName(name)
		if config != nil && config.ModelClass != nil {
			class = strings.ToLower(*config.ModelClass)
		}
		reasoning, answer = GetThinkingAndAnswer(&class, answer)
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	if answer == nil || strings.TrimSpace(*answer) == "" {
		return nil, fmt.Errorf("lmstudio: no text answer")
	}
	return &ChatResponse{Answer: answer, ReasoningContent: reasoning}, nil
}
func (l *LMStudioModel) ChatWithMessages(ctx context.Context, name string, messages []Message, apiConfig *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage) (*ChatResponse, error) {
	apiConfig = apiConfig.withContext(ctx)

	return l.chat(name, messages, apiConfig, config)
}

func (l *LMStudioModel) ChatStreamlyWithSender(ctx context.Context, name string, messages []Message, apiConfig *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage, sender func(*string, *string) error) error {
	apiConfig, cancelCall := modelStreamConfig(ctx, apiConfig)
	defer cancelCall()
	if sender == nil {
		return fmt.Errorf("stream sender is required")
	}
	body, err := lmStudioBody(name, messages, config, true)
	if err != nil {
		return err
	}
	resp, err := l.request(http.MethodPost, l.URLSuffix.Chat, apiConfig, body)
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
	for {
		if err := requestContext(apiConfig).Err(); err != nil {
			return err
		}
		data, ok, err := nextOpenAIStreamData(scanner, true)
		if err != nil {
			return err
		}
		if !ok {
			break
		}
		if data == "[DONE]" {
			if err := requestContext(apiConfig).Err(); err != nil {
				return err
			}
			if !receivedAnswer {
				return fmt.Errorf("lmstudio: stream returned no text answer")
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
			return fmt.Errorf("lmstudio: decode stream: %w", err)
		}
		if len(event.Error) != 0 && string(event.Error) != "null" {
			return fmt.Errorf("lmstudio: provider stream error")
		}
		if len(event.Choices) == 0 {
			if len(event.Usage) > 0 && string(event.Usage) != "null" {
				continue
			}
			return fmt.Errorf("lmstudio: stream event has no choices")
		}
		delta := event.Choices[0].Delta
		if delta.Reasoning != nil && *delta.Reasoning != "" {
			if err := sender(nil, delta.Reasoning); err != nil {
				return err
			}
		}
		if err := requestContext(apiConfig).Err(); err != nil {
			return err
		}
		if delta.Content != nil && *delta.Content != "" {
			if err := sender(delta.Content, nil); err != nil {
				return err
			}
			receivedAnswer = receivedAnswer || strings.TrimSpace(*delta.Content) != ""
		}
		if finish := event.Choices[0].FinishReason; finish != nil && *finish != "" {
			if !receivedAnswer {
				return fmt.Errorf("lmstudio: stream returned no text answer")
			}
			if err := requestContext(apiConfig).Err(); err != nil {
				return err
			}
			done := "[DONE]"
			return sender(&done, nil)
		}
	}
	if err := requestContext(apiConfig).Err(); err != nil {
		return err
	}
	if err := scanner.Err(); err != nil {
		return err
	}
	return io.ErrUnexpectedEOF
}
func (l *LMStudioModel) ListModels(ctx context.Context, config *APIConfig) ([]ListModelResponse, error) {
	local, cancel := modelCallConfig(ctx, config)
	defer cancel()
	resp, err := l.request(http.MethodGet, l.URLSuffix.Models, local, nil)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var result ModelList
	if err := decodeBoundedModelJSON(resp.Body, &result); err != nil {
		return nil, err
	}
	if modelResponseHasError(result.Error) {
		return nil, fmt.Errorf("lmstudio: model list error")
	}
	if result.Models == nil {
		return nil, fmt.Errorf("lmstudio: missing model list")
	}
	names := make([]string, 0, len(result.Models))
	for _, item := range result.Models {
		if strings.TrimSpace(item.ID) == "" {
			return nil, fmt.Errorf("lmstudio: invalid model ID")
		}
		names = append(names, item.ID)
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	return ParseListModel(config, l.Name(), names, nil)
}

func (l *LMStudioModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	api = api.withContext(ctx)

	return embedHTTPWithConfig(l.httpClient, l.BaseURL, l.URLSuffix.Embedding, name, texts, api, config, embeddingHTTPOptions{optionalAPIKey: true, fallbackRegion: true})
}
func (l *LMStudioModel) Rerank(ctx context.Context, name *string, query string, texts []string, api *APIConfig, rerankConfig *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	return nil, fmt.Errorf("lmstudio: rerank is not implemented")
}
func (l *LMStudioModel) Balance(ctx context.Context, api *APIConfig) (map[string]interface{}, error) {
	return nil, fmt.Errorf("lmstudio: balance is not implemented")
}
func (l *LMStudioModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	api = api.withContext(ctx)

	_, err := l.ListModels(ctx, api)
	return err
}

var _ ModelDriver = (*LMStudioModel)(nil)
