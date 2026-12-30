// Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
// Licensed under the Apache License, Version 2.0.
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

const anthropicVersion = "2023-06-01"

// AnthropicModel uses the native Messages API. Both modes share input validation.
type AnthropicModel struct {
	*DummyModel
	httpClient *http.Client
}

func NewAnthropicModel(urls map[string]string, suffix URLSuffix) *AnthropicModel {
	return &AnthropicModel{NewDummyModel(maps.Clone(urls), suffix), &http.Client{Transport: hostedModelTransport(), CheckRedirect: rejectModelRedirect}}
}

func (a *AnthropicModel) Name() string { return "anthropic" }

func (a *AnthropicModel) request(method, suffix string, api *APIConfig, body map[string]any) (*http.Response, error) {
	if api == nil || api.APIKey == nil || strings.TrimSpace(*api.APIKey) == "" {
		return nil, fmt.Errorf("anthropic: API key is required")
	}
	if suffix == "" {
		return nil, fmt.Errorf("anthropic: endpoint suffix is missing")
	}
	base, err := resolveModelBaseURL(a.BaseURL, api.Region)
	if err != nil {
		return nil, err
	}
	var reader io.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			return nil, fmt.Errorf("anthropic: invalid request JSON")
		}
		reader = bytes.NewReader(raw)
	}
	if strings.HasSuffix(base, "/v1") {
		suffix = strings.TrimPrefix(strings.TrimLeft(suffix, "/"), "v1/")
	}
	req, err := http.NewRequestWithContext(requestContext(api), method, joinModelURL(base, suffix), reader)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	if body["stream"] == true {
		req.Header.Set("Accept", "text/event-stream")
	} else {
		req.Header.Set("Accept", "application/json")
	}
	req.Header.Set("x-api-key", strings.TrimSpace(*api.APIKey))
	req.Header.Set("anthropic-version", anthropicVersion)
	resp, err := a.httpClient.Do(req)
	if err != nil {
		return nil, fmt.Errorf("anthropic request: %w", err)
	}
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		return nil, fmt.Errorf("anthropic request failed (HTTP %d)", resp.StatusCode)
	}
	return resp, nil
}

func anthropicChatBody(name string, messages []Message, config *ChatConfig) (map[string]any, error) {
	if strings.TrimSpace(name) == "" {
		return nil, fmt.Errorf("anthropic: model name is required")
	}
	converted, system, err := anthropicMessages(messages)
	if err != nil {
		return nil, err
	}
	body := map[string]any{"model": name, "messages": converted, "max_tokens": 1024}
	if system != "" {
		body["system"] = system
	}
	if config != nil {
		if config.Thinking != nil && *config.Thinking {
			body["max_tokens"] = 2048
			body["thinking"] = map[string]any{"type": "enabled", "budget_tokens": 1024}
		} else if config.Thinking != nil {
			body["thinking"] = map[string]any{"type": "disabled"}
		}
		if config.MaxTokens != nil {
			if *config.MaxTokens <= 0 || config.Thinking != nil && *config.Thinking && *config.MaxTokens <= 1024 {
				return nil, fmt.Errorf("anthropic: invalid max_tokens for thinking budget")
			}
			body["max_tokens"] = *config.MaxTokens
		}
		if config.Temperature != nil {
			body["temperature"] = *config.Temperature
		}
		if config.TopP != nil {
			body["top_p"] = *config.TopP
		}
		if config.Stop != nil {
			body["stop_sequences"] = *config.Stop
		}
	}
	applyClaudeSamplingPolicy(name, body)
	return body, nil
}

func (a *AnthropicModel) ChatWithMessages(ctx context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage) (reply *ChatResponse, callErr error) {
	api = api.withContext(ctx)
	defer func() { reportChatUsage(modelUsage, api, reply, callErr) }()

	body, err := anthropicChatBody(name, messages, config)
	if err != nil {
		return nil, err
	}
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	resp, err := a.request(http.MethodPost, a.URLSuffix.Chat, local, body)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var result struct {
		ID      string      `json:"id"`
		Usage   *replyUsage `json:"usage"`
		Content []struct {
			Type     string  `json:"type"`
			Text     *string `json:"text"`
			Thinking *string `json:"thinking"`
		} `json:"content"`
		Error json.RawMessage `json:"error"`
	}
	if err := decodeCoHereJSON(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("anthropic: invalid chat response: %w", err)
	}
	if len(result.Error) > 0 && string(result.Error) != "null" {
		return nil, fmt.Errorf("anthropic: provider returned an error")
	}
	var answer, reasoning strings.Builder
	for _, block := range result.Content {
		switch block.Type {
		case "text":
			if block.Text == nil {
				return nil, fmt.Errorf("anthropic: missing text")
			}
			answer.WriteString(*block.Text)
		case "thinking":
			if block.Thinking == nil {
				return nil, fmt.Errorf("anthropic: missing thinking text")
			}
			reasoning.WriteString(*block.Thinking)
		case "redacted_thinking":
			// Redacted provider thinking is not user-visible text.
		default:
			return nil, fmt.Errorf("anthropic: unsupported response content block")
		}
	}
	if strings.TrimSpace(answer.String()) == "" {
		return nil, fmt.Errorf("anthropic: no text answer")
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	text, thought := answer.String(), reasoning.String()
	usage, err := result.Usage.counts()
	if err != nil {
		return nil, err
	}
	return &ChatResponse{Answer: &text, ReasoningContent: &thought, Usage: usage, requestID: safeRequestID(result.ID, local)}, nil
}

type anthropicStreamEvent struct {
	Type    string `json:"type"`
	Message struct {
		ID    string      `json:"id"`
		Usage *replyUsage `json:"usage"`
	} `json:"message"`
	Usage *replyUsage `json:"usage"`
	Delta struct {
		Type     string  `json:"type"`
		Text     *string `json:"text"`
		Thinking *string `json:"thinking"`
	} `json:"delta"`
	Error json.RawMessage `json:"error"`
}

func (a *AnthropicModel) ChatStreamlyWithSender(ctx context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage, sender func(*string, *string) error) error {
	result := resetToolStream(config, modelUsage)
	if sender == nil {
		return fmt.Errorf("anthropic: stream sender is required")
	}
	body, err := anthropicChatBody(name, messages, config)
	if err != nil {
		return err
	}
	body["stream"] = true
	local, cancel := modelStreamConfig(ctx, api)
	defer cancel()
	resp, err := a.request(http.MethodPost, a.URLSuffix.Chat, local, body)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	// Complete on the provider's terminal event, even on a persistent connection.
	stop := errors.New("anthropic: message stopped")
	var counts replyUsage
	var usage chatStreamUsage
	var started, hasText bool
	err = scanMediaSSE(resp, func(kind string, raw []byte) error {
		if err := requestContext(local).Err(); err != nil {
			return err
		}
		var event anthropicStreamEvent
		if json.Unmarshal(raw, &event) != nil || event.Type == "" || kind != "" && kind != event.Type {
			return fmt.Errorf("anthropic: invalid stream event")
		}
		if event.Type == "error" || len(event.Error) > 0 && string(event.Error) != "null" {
			return fmt.Errorf("anthropic: provider stream error")
		}
		switch event.Type {
		case "message_start":
			if started {
				return fmt.Errorf("anthropic: duplicate message start")
			}
			started = true
			usage.id = event.Message.ID
			if u := event.Message.Usage; u != nil {
				counts.Input = u.Input
			}
		case "message_delta":
			// Counts on message_delta are snapshots, not increments.
			if event.Usage != nil && event.Usage.Output != nil {
				if *event.Usage.Output < 0 {
					return fmt.Errorf("anthropic: invalid token usage")
				}
				counts.Output = event.Usage.Output
			}
		case "content_block_delta":
			switch event.Delta.Type {
			case "text_delta":
				if event.Delta.Text == nil {
					return fmt.Errorf("anthropic: missing stream text")
				}
				if *event.Delta.Text != "" {
					hasText = hasText || strings.TrimSpace(*event.Delta.Text) != ""
					return sender(event.Delta.Text, nil)
				}
			case "thinking_delta":
				if event.Delta.Thinking == nil {
					return fmt.Errorf("anthropic: missing stream thinking")
				}
				if *event.Delta.Thinking != "" {
					return sender(nil, event.Delta.Thinking)
				}
			case "signature_delta", "citations_delta":
				// Opaque signatures and citation metadata are not answer text.
			default:
				return fmt.Errorf("anthropic: unsupported stream delta")
			}
		case "message_stop":
			if !hasText {
				return fmt.Errorf("anthropic: stream returned no text answer")
			}
			return stop
		case "ping", "content_block_start", "content_block_stop":
		default:
			return fmt.Errorf("anthropic: unsupported stream event")
		}
		return nil
	})
	if err == nil {
		return fmt.Errorf("anthropic: missing message_stop: %w", io.ErrUnexpectedEOF)
	}
	if err != stop {
		return err
	}
	usage.counts, err = counts.counts()
	if err != nil {
		return err
	}
	return usage.finish(local, result, modelUsage, sender)
}

func anthropicMessages(messages []Message) ([]map[string]any, string, error) {
	converted := make([]map[string]any, 0, len(messages))
	var systems []string
	for _, message := range messages {
		role := strings.ToLower(strings.TrimSpace(message.Role))
		content, err := anthropicContent(message.Content)
		if err != nil {
			return nil, "", err
		}
		switch role {
		case "system":
			switch value := content.(type) {
			case string:
				systems = append(systems, value)
			case []map[string]any:
				var parts []string
				for _, block := range value {
					if block["type"] != "text" {
						return nil, "", fmt.Errorf("anthropic: system content must be text")
					}
					parts = append(parts, block["text"].(string))
				}
				systems = append(systems, strings.Join(parts, "\n"))
			}
		case "user", "assistant":
			converted = append(converted, map[string]any{"role": role, "content": content})
		default:
			return nil, "", fmt.Errorf("anthropic: unsupported message role")
		}
	}
	if len(converted) == 0 {
		return nil, "", fmt.Errorf("anthropic: messages are empty")
	}
	return converted, strings.Join(systems, "\n\n"), nil
}

func anthropicContent(content any) (any, error) {
	var blocks []any
	switch value := content.(type) {
	case string:
		if strings.TrimSpace(value) == "" {
			return nil, fmt.Errorf("anthropic: empty message content")
		}
		return value, nil
	case []any:
		blocks = value
	case []map[string]any:
		for _, block := range value {
			blocks = append(blocks, block)
		}
	default:
		return nil, fmt.Errorf("anthropic: unsupported message content")
	}
	if len(blocks) == 0 {
		return nil, fmt.Errorf("anthropic: empty message content")
	}
	converted := make([]map[string]any, 0, len(blocks))
	for _, item := range blocks {
		block, ok := item.(map[string]any)
		if !ok {
			return nil, fmt.Errorf("anthropic: invalid content block")
		}
		switch block["type"] {
		case "text":
			text, ok := block["text"].(string)
			if !ok || strings.TrimSpace(text) == "" {
				return nil, fmt.Errorf("anthropic: invalid text block")
			}
			converted = append(converted, map[string]any{"type": "text", "text": text})
		case "image", "image_url":
			source, ok := block["source"].(map[string]any)
			if block["type"] == "image_url" {
				image, valid := block["image_url"].(map[string]any)
				if !valid {
					return nil, fmt.Errorf("anthropic: invalid image_url")
				}
				value, valid := image["url"].(string)
				if !valid {
					return nil, fmt.Errorf("anthropic: invalid image URL")
				}
				source = map[string]any{"type": "url", "url": value}
				if strings.HasPrefix(value, "data:") {
					parts := strings.SplitN(strings.TrimPrefix(value, "data:"), ";base64,", 2)
					if len(parts) != 2 {
						return nil, fmt.Errorf("anthropic: invalid data image URL")
					}
					source = map[string]any{"type": "base64", "media_type": parts[0], "data": parts[1]}
				}
				ok = true
			}
			if !ok {
				return nil, fmt.Errorf("anthropic: image source is required")
			}
			clean, err := anthropicImageSource(source)
			if err != nil {
				return nil, err
			}
			converted = append(converted, map[string]any{"type": "image", "source": clean})
		default:
			return nil, fmt.Errorf("anthropic: unsupported content block")
		}
	}
	return converted, nil
}

func anthropicImageSource(source map[string]any) (map[string]any, error) {
	switch source["type"] {
	case "url":
		value, ok := source["url"].(string)
		if !ok {
			return nil, fmt.Errorf("anthropic: invalid image URL")
		}
		if err := ValidateOCRURL(value); err != nil {
			return nil, err
		}
		return map[string]any{"type": "url", "url": value}, nil
	case "base64":
		mime, ok := source["media_type"].(string)
		if !ok || mime != "image/jpeg" && mime != "image/png" && mime != "image/gif" && mime != "image/webp" {
			return nil, fmt.Errorf("anthropic: unsupported image MIME")
		}
		data, ok := source["data"].(string)
		if !ok {
			return nil, fmt.Errorf("anthropic: missing image data")
		}
		if _, err := DecodeMediaData(data); err != nil {
			return nil, err
		}
		return map[string]any{"type": "base64", "media_type": mime, "data": data}, nil
	default:
		return nil, fmt.Errorf("anthropic: unsupported image source")
	}
}

func (a *AnthropicModel) ListModels(ctx context.Context, api *APIConfig) ([]ListModelResponse, error) {
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	resp, err := a.request(http.MethodGet, a.URLSuffix.Models, local, nil)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var result ModelList
	if err := decodeCoHereJSON(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("anthropic: invalid model list: %w", err)
	}
	if modelResponseHasError(result.Error) {
		return nil, fmt.Errorf("anthropic: model list error")
	}
	if result.Models == nil {
		return nil, fmt.Errorf("anthropic: missing model list")
	}
	names := make([]string, 0, len(result.Models))
	seen := map[string]bool{}
	for _, item := range result.Models {
		if strings.TrimSpace(item.ID) == "" || seen[item.ID] {
			return nil, fmt.Errorf("anthropic: invalid or duplicate model ID")
		}
		seen[item.ID] = true
		names = append(names, item.ID)
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	return ParseListModel(api, a.Name(), names, nil)
}

func (a *AnthropicModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	api = api.withContext(ctx)

	_, err := a.ListModels(ctx, api)
	return err
}

var _ ModelDriver = (*AnthropicModel)(nil)
