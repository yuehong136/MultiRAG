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
	"multirag/internal/tokenizer"
	"net/http"
	"strings"
	"time"
)

// openAIChatDriver shares the HTTP and response contract of the hosted chat providers.
type openAIChatDriver struct {
	*DummyModel
	httpClient           *http.Client
	provider             string
	buildBody            func(string, []Message, *ChatConfig, bool) (map[string]interface{}, error)
	splitReasoning       bool
	openRouterReasoning  bool
	reasoningAlias       bool
	reasoningFallback    bool
	rootFinishReason     bool
	optionalDiscoveryKey bool
	optionalAPIKey       bool
	thinkingAlias        bool
	parseContent         func(json.RawMessage) (string, string, error)
	waitForStreamEOF     bool
	inlineThink          bool
	rejectNonzeroCode    bool
	authHeader           string
	accept               string
	strictDiscovery      bool
	strictStream         bool
	sseEvents            bool
	terminalWithoutDelta bool
	azureContentFilter   bool
	streamIdleTimeout    time.Duration
}

// One pool is shared across request-scoped drivers; credentials stay on requests.
var openAIChatTransport = newOpenAIChatTransport()

func newOpenAIChatTransport() http.RoundTripper {
	if _, ok := http.DefaultTransport.(*http.Transport); !ok && http.DefaultTransport != nil {
		// Keep caller wrappers for routing, tracing and policy.
		return http.DefaultTransport
	}
	return providerHTTPTransport()
}

func newOpenAIChatDriver(baseURL map[string]string, suffix URLSuffix, provider string, buildBody func(string, []Message, *ChatConfig, bool) (map[string]interface{}, error)) *openAIChatDriver {
	return &openAIChatDriver{DummyModel: NewDummyModel(maps.Clone(baseURL), suffix), httpClient: &http.Client{Transport: openAIChatTransport}, provider: provider, buildBody: buildBody}
}
func (d *openAIChatDriver) Name() string { return d.provider }

func openAIChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]interface{}, error) {
	if strings.TrimSpace(name) == "" {
		return nil, fmt.Errorf("model name is required")
	}
	body, err := aliyunChatBody(name, messages, config, stream)
	if err != nil {
		return nil, err
	}
	delete(body, "enable_thinking")
	delete(body, "do_sample")
	if strings.HasPrefix(name, "gpt-5") || strings.HasPrefix(name, "gpt-6") {
		delete(body, "temperature")
		delete(body, "top_p")
		if config != nil && config.MaxTokens != nil {
			delete(body, "max_tokens")
			body["max_completion_tokens"] = *config.MaxTokens
		}
		if config != nil && config.Effort != nil {
			body["reasoning_effort"] = *config.Effort
		}
	}
	return body, nil
}

func (d *openAIChatDriver) request(method, suffix string, config *APIConfig, body interface{}) (*http.Response, error) {
	if config == nil {
		config = &APIConfig{}
	}
	if (config.APIKey == nil || strings.TrimSpace(*config.APIKey) == "") && !d.optionalAPIKey && !(d.optionalDiscoveryKey && method == http.MethodGet && suffix == d.URLSuffix.Models) {
		return nil, fmt.Errorf("%s: API key is required", d.Name())
	}
	if suffix == "" {
		return nil, fmt.Errorf("openai-compatible: endpoint suffix is missing")
	}
	baseURL, err := resolveModelBaseURL(d.BaseURL, config.Region)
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
		if d.authHeader != "" {
			req.Header.Set(d.authHeader, key)
		} else {
			req.Header.Set("Authorization", "Bearer "+key)
		}
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if d.accept != "" {
		req.Header.Set("Accept", d.accept)
	}
	if fields, ok := body.(map[string]interface{}); ok && fields["stream"] == true {
		req.Header.Set("Accept", "text/event-stream")
	}
	resp, err := d.httpClient.Do(req)
	if err != nil {
		return nil, fmt.Errorf("openai-compatible request: %w", err)
	}
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		return nil, fmt.Errorf("openai-compatible request failed (HTTP %d)", resp.StatusCode)
	}
	return resp, nil
}

// A missing usage object means the provider did not report counts.
// Preserve an explicit zero instead of substituting a local estimate.
type chatReplyWithUsage struct {
	aliyunChatResponse
	Usage *ChatUsage `json:"usage"`
}

func normalizeReplyUsage(usage *ChatUsage) error {
	if usage != nil {
		if usage.TotalTokens == 0 {
			usage.TotalTokens = usage.PromptTokens + usage.CompletionTokens
		}
		if usage.PromptTokens < 0 || usage.CompletionTokens < 0 || usage.TotalTokens < 0 {
			return fmt.Errorf("invalid token usage")
		}
	}
	return nil
}

// Streaming counts are cumulative. Publish only the final snapshot after a
// complete response, so failed or interrupted streams cannot leak stale usage.
func finishUsageStream(config *ChatConfig, usage *ChatUsage, sender func(*string, *string) error) error {
	done := "[DONE]"
	if err := sender(&done, nil); err != nil {
		return err
	}
	if config != nil {
		config.UsageResult = usage
	}
	return nil
}

func extractUsageFromMap(raw json.RawMessage) *ChatUsage {
	if len(raw) == 0 {
		return nil
	}
	var usage map[string]any
	if json.Unmarshal(raw, &usage) != nil {
		return nil
	}
	p, c, n := tokenizer.UsageFromMap(map[string]any{"usage": usage})
	if n <= 0 {
		return nil
	}
	return &ChatUsage{PromptTokens: p, CompletionTokens: c, TotalTokens: n}
}

func (d *openAIChatDriver) chat(name string, messages []Message, apiConfig *APIConfig, config *ChatConfig) (*ChatResponse, error) {
	body, err := d.buildBody(name, messages, config, false)
	if err != nil {
		return nil, err
	}
	local, cancel := modelCallConfig(apiConfig)
	defer cancel()
	resp, err := d.request(http.MethodPost, d.URLSuffix.Chat, local, body)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if d.provider == "xiaomi" && body["tools"] != nil {
		return decodeBoundToolResponse(resp.Body, local)
	}
	var result struct {
		Usage   json.RawMessage `json:"usage"`
		Choices []struct {
			FinishReason         *string         `json:"finish_reason"`
			ContentFilterResults json.RawMessage `json:"content_filter_results"`
			Message              struct {
				ToolCalls        []map[string]interface{} `json:"tool_calls"`
				Content          json.RawMessage          `json:"content"`
				ReasoningContent *string                  `json:"reasoning_content"`
				Reasoning        *string                  `json:"reasoning"`
				Thinking         json.RawMessage          `json:"thinking"`
			} `json:"message"`
		} `json:"choices"`
		Error json.RawMessage `json:"error"`
		Code  json.RawMessage `json:"code"`
	}
	if err := decodeBoundedModelJSON(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("openai-compatible: decode response: %w", err)
	}
	if len(result.Error) != 0 && string(result.Error) != "null" {
		return nil, fmt.Errorf("openai-compatible: provider returned an error")
	}
	if d.rejectNonzeroCode {
		if err := validateModelResponseCode(result.Code); err != nil {
			return nil, err
		}
	}
	if len(result.Choices) == 0 {
		return nil, fmt.Errorf("openai-compatible: no text answer")
	}
	if d.strictStream {
		if err := validateStrictChatFinish(result.Choices[0].FinishReason); err != nil {
			return nil, err
		}
	}
	if d.azureContentFilter {
		choice := result.Choices[0]
		if err := azureOpenAIFilterResult(choice.FinishReason, choice.ContentFilterResults, false); err != nil {
			return nil, err
		}
	}
	message := result.Choices[0].Message
	if config != nil && config.Tools != nil && len(message.ToolCalls) > 0 {
		return &ChatResponse{ToolCalls: message.ToolCalls, Usage: extractUsageFromMap(result.Usage)}, nil
	}
	content, extraReasoning, err := d.decodeContent(message.Content)
	if err != nil {
		return nil, err
	}
	if d.inlineThink {
		var inline string
		content, inline = splitNovitaThink(content)
		if inline != "" {
			extraReasoning += inline
		}
	}
	answer, reasoning := &content, message.ReasoningContent
	if extraReasoning != "" {
		if reasoning != nil && *reasoning != "" {
			extraReasoning += "\n" + *reasoning
		}
		reasoning = &extraReasoning
	}
	if d.openRouterReasoning && message.Reasoning != nil {
		reasoning = message.Reasoning
	}
	if d.reasoningAlias && (reasoning == nil || *reasoning == "") {
		reasoning = message.Reasoning
	}
	if d.thinkingAlias && (reasoning == nil || *reasoning == "") && len(message.Thinking) > 0 && string(message.Thinking) != "null" {
		var thinking string
		if err := json.Unmarshal(message.Thinking, &thinking); err != nil {
			return nil, fmt.Errorf("invalid thinking content")
		}
		reasoning = &thinking
	}
	if reasoning == nil && d.splitReasoning {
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
		return nil, fmt.Errorf("openai-compatible: no text answer")
	}
	return &ChatResponse{Answer: answer, ReasoningContent: reasoning, Usage: extractUsageFromMap(result.Usage)}, nil
}
func (d *openAIChatDriver) ChatWithMessages(name string, messages []Message, apiConfig *APIConfig, config *ChatConfig) (*ChatResponse, error) {
	return d.chat(name, messages, apiConfig, config)
}

func (d *openAIChatDriver) ChatStreamlyWithSender(name string, messages []Message, apiConfig *APIConfig, config *ChatConfig, sender func(*string, *string) error) (streamErr error) {
	if config != nil {
		config.UsageResult = nil
	}
	apiConfig, cancelCall := modelStreamConfig(apiConfig)
	defer cancelCall()
	if sender == nil {
		return fmt.Errorf("stream sender is required")
	}
	body, err := d.buildBody(name, messages, config, true)
	if err != nil {
		return err
	}
	var active func()
	if d.streamIdleTimeout > 0 {
		ctx, cancel := context.WithCancelCause(requestContext(apiConfig))
		local := APIConfig{Context: ctx}
		if apiConfig != nil {
			local = *apiConfig
			local.Context = ctx
		}
		apiConfig = &local
		idleError := fmt.Errorf("%s stream idle timeout: %w", d.Name(), context.DeadlineExceeded)
		timer := time.AfterFunc(d.streamIdleTimeout, func() { cancel(idleError) })
		active = func() { timer.Reset(d.streamIdleTimeout) }
		defer func() {
			timer.Stop()
			if context.Cause(ctx) == idleError {
				streamErr = idleError
			}
			cancel(nil)
		}()
	}
	resp, err := d.request(http.MethodPost, d.URLSuffix.Chat, apiConfig, body)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if active != nil {
		resp.Body = &activeModelStream{ReadCloser: resp.Body, active: active}
	}
	if d.provider == "xiaomi" && body["tools"] != nil {
		return readLegacyChatWithTools(resp.Body, apiConfig, false, sender, config)
	}
	scanner := bufio.NewScanner(resp.Body)
	scanner.Buffer(make([]byte, 64*1024), 4*1024*1024)
	receivedAnswer, finished := false, false
	toolCalls := map[int]*openAIToolDelta{}
	extractor := &novitaThinkExtractor{}
	emit := func(content, reasoning string) error {
		if err := requestContext(apiConfig).Err(); err != nil {
			return err
		}
		if reasoning != "" {
			if err := sender(nil, &reasoning); err != nil {
				return err
			}
		}
		if err := requestContext(apiConfig).Err(); err != nil {
			return err
		}
		if content != "" {
			if err := sender(&content, nil); err != nil {
				return err
			}
			receivedAnswer = receivedAnswer || strings.TrimSpace(content) != ""
		}
		return nil
	}
	complete := func() error {
		if err := requestContext(apiConfig).Err(); err != nil {
			return err
		}
		if d.inlineThink {
			if tail := extractor.Flush(); tail != nil {
				if err := emit(tail.content, tail.reasoning); err != nil {
					return err
				}
			}
		}
		if len(toolCalls) > 0 && config != nil && config.ToolCallsResult != nil {
			calls := make([]map[string]interface{}, 0, len(toolCalls))
			for i := 0; i < len(toolCalls); i++ {
				call := toolCalls[i]
				if call == nil || call.ID == "" || call.Function.Name == "" {
					return fmt.Errorf("incomplete stream tool call")
				}
				calls = append(calls, map[string]interface{}{"id": call.ID, "type": "function", "function": map[string]interface{}{"name": call.Function.Name, "arguments": call.Function.Arguments}})
			}
			*config.ToolCallsResult = calls
			return nil
		}
		if !receivedAnswer {
			return fmt.Errorf("openai-compatible: stream returned no text answer")
		}
		done := "[DONE]"
		return sender(&done, nil)
	}
	for {
		data, ok, err := nextOpenAIStreamData(scanner, d.sseEvents)
		if err != nil {
			return err
		}
		if !ok {
			break
		}
		if err := requestContext(apiConfig).Err(); err != nil {
			return err
		}

		if data == "[DONE]" {
			return complete()
		}
		if d.azureContentFilter {
			metadata, err := azureOpenAIStreamFrame([]byte(data))
			if err != nil {
				return err
			}
			if metadata {
				continue
			}
		}

		var event struct {
			Choices      []*openAIStreamChoice `json:"choices"`
			Error        json.RawMessage       `json:"error"`
			Usage        json.RawMessage       `json:"usage"`
			Code         json.RawMessage       `json:"code"`
			FinishReason *string               `json:"finish_reason"`
		}
		if err := json.Unmarshal([]byte(data), &event); err != nil {
			return fmt.Errorf("openai-compatible: decode stream: %w", err)
		}
		if len(event.Error) != 0 && string(event.Error) != "null" {
			return fmt.Errorf("openai-compatible: provider stream error")
		}
		if d.rejectNonzeroCode {
			if err := validateModelResponseCode(event.Code); err != nil {
				return err
			}
		}
		if d.strictStream && d.rootFinishReason {
			if err := validateStrictChatFinish(event.FinishReason); err != nil {
				return err
			}
		}
		// The usage-only event normally follows the last content delta.
		if u := extractUsageFromMap(event.Usage); u != nil && config != nil {
			config.UsageResult = u
		}
		if len(event.Choices) == 0 {
			if d.rootFinishReason && event.FinishReason != nil && *event.FinishReason != "" {
				return complete()
			}
			if len(event.Usage) > 0 && string(event.Usage) != "null" {
				continue
			}
			return fmt.Errorf("openai-compatible: stream event has no choices")
		}
		choice := event.Choices[0]
		if d.strictStream && choice != nil {
			if err := validateStrictChatFinish(choice.FinishReason); err != nil {
				return err
			}
		}
		if choice == nil || choice.Delta == nil {
			if d.strictStream && !(d.terminalWithoutDelta && choice != nil && choice.FinishReason != nil && *choice.FinishReason != "") {
				return fmt.Errorf("openai-compatible: invalid stream choice or delta")
			}
			if choice == nil {
				continue
			}
			choice.Delta = &openAIStreamDelta{}
		}
		delta := choice.Delta
		if len(delta.ToolCalls) > 0 && config != nil && config.Tools != nil {
			for _, fragment := range delta.ToolCalls {
				if fragment.Index < 0 || fragment.Index >= 128 {
					return fmt.Errorf("invalid tool call index")
				}
				current := toolCalls[fragment.Index]
				if current == nil {
					current = &openAIToolDelta{}
					toolCalls[fragment.Index] = current
				}
				if fragment.ID != "" {
					current.ID = fragment.ID
				}
				current.Function.Name += fragment.Function.Name
				current.Function.Arguments += fragment.Function.Arguments
			}
		}
		if d.thinkingAlias && (delta.Reasoning == nil || *delta.Reasoning == "") && (delta.RouterReasoning == nil || *delta.RouterReasoning == "") && len(delta.Thinking) > 0 && string(delta.Thinking) != "null" {
			var thinking string
			if err := json.Unmarshal(delta.Thinking, &thinking); err != nil {
				return fmt.Errorf("invalid thinking content")
			}
			delta.Reasoning = &thinking
		}
		if d.openRouterReasoning && delta.RouterReasoning != nil {
			delta.Reasoning = delta.RouterReasoning
		}
		if delta.Reasoning != nil && *delta.Reasoning != "" {
			if err := sender(nil, delta.Reasoning); err != nil {
				return err
			}
		}
		if d.reasoningAlias && delta.RouterReasoning != nil && *delta.RouterReasoning != "" && (!d.reasoningFallback || delta.Reasoning == nil || *delta.Reasoning == "") {
			if err := requestContext(apiConfig).Err(); err != nil {
				return err
			}
			if err := sender(nil, delta.RouterReasoning); err != nil {
				return err
			}
		}
		if err := requestContext(apiConfig).Err(); err != nil {
			return err
		}
		content, reasoning, err := d.decodeContent(delta.Content)
		if err != nil {
			return err
		}
		if reasoning != "" {
			if err := sender(nil, &reasoning); err != nil {
				return err
			}
		}
		if d.inlineThink {
			for _, segment := range extractor.Feed(content) {
				if err := emit(segment.content, segment.reasoning); err != nil {
					return err
				}
			}
		} else if err := emit(content, ""); err != nil {
			return err
		}

		finish := choice.FinishReason
		if d.rootFinishReason && (finish == nil || *finish == "") {
			finish = event.FinishReason
		}
		if finish != nil && *finish != "" {
			if len(toolCalls) > 0 {
				return complete()
			}
			if d.waitForStreamEOF {
				finished = true
				continue
			}
			if !receivedAnswer {
				return fmt.Errorf("openai-compatible: stream returned no text answer")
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
	if d.waitForStreamEOF && finished {
		return complete()
	}
	return io.ErrUnexpectedEOF
}

type openAIToolDelta struct {
	Index    int    `json:"index"`
	ID       string `json:"id"`
	Function struct {
		Name      string `json:"name"`
		Arguments string `json:"arguments"`
	} `json:"function"`
}
type openAIStreamDelta struct {
	ToolCalls       []openAIToolDelta `json:"tool_calls"`
	Content         json.RawMessage   `json:"content"`
	Reasoning       *string           `json:"reasoning_content"`
	RouterReasoning *string           `json:"reasoning"`
	Thinking        json.RawMessage   `json:"thinking"`
}

func validateStrictChatFinish(reason *string) error {
	if reason == nil || *reason == "" || *reason == "stop" || *reason == "length" {
		return nil
	}
	return fmt.Errorf("model chat terminated unsuccessfully or with an unsupported reason")
}

type openAIStreamChoice struct {
	FinishReason *string            `json:"finish_reason"`
	Delta        *openAIStreamDelta `json:"delta"`
}

func (d *openAIChatDriver) ListModels(config *APIConfig) ([]ListModelResponse, error) {
	local, cancel := modelCallConfig(config)
	defer cancel()
	resp, err := d.request(http.MethodGet, d.URLSuffix.Models, local, nil)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if d.strictDiscovery {
		names, err := strictProviderModelNames(resp.Body)
		if err == nil {
			err = requestContext(local).Err()
		}
		return ParseListModel(config, d.Name(), names, err)
	}
	var result struct {
		Data *[]struct {
			ID string `json:"id"`
		} `json:"data"`
		Error json.RawMessage `json:"error"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&result); err != nil {
		return nil, err
	}
	if len(result.Error) != 0 && string(result.Error) != "null" {
		return nil, fmt.Errorf("openai-compatible: model list error")
	}
	if result.Data == nil {
		return nil, fmt.Errorf("openai-compatible: missing model list")
	}
	names := make([]string, 0, len(*result.Data))
	for _, item := range *result.Data {
		if strings.TrimSpace(item.ID) == "" {
			return nil, fmt.Errorf("openai-compatible: invalid model ID")
		}
		names = append(names, item.ID)
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	return ParseListModel(config, d.Name(), names, nil)
}

// activeModelStream bounds inactivity even when a provider stalls within an SSE line.
type activeModelStream struct {
	io.ReadCloser
	active func()
}

func (s *activeModelStream) Read(raw []byte) (int, error) {
	n, err := s.ReadCloser.Read(raw)
	if n > 0 {
		s.active()
	}
	return n, err
}

func rejectModelRedirect(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }

// These capabilities are deliberately unavailable in this driver batch.
func (d *openAIChatDriver) Embed(name *string, texts []string, api *APIConfig, config *EmbeddingConfig) ([]EmbeddingData, error) {
	return nil, fmt.Errorf("%w: %s embedding", ErrUnsupportedCapability, d.provider)
}
func (d *openAIChatDriver) Rerank(name *string, query string, texts []string, api *APIConfig, rerankConfig *RerankConfig) (*RerankResponse, error) {
	return nil, fmt.Errorf("%w: %s rerank", ErrUnsupportedCapability, d.provider)
}
func (d *openAIChatDriver) Balance(api *APIConfig) (map[string]interface{}, error) {
	return nil, fmt.Errorf("%w: %s balance", ErrUnsupportedCapability, d.provider)
}
func (d *openAIChatDriver) CheckConnection(api *APIConfig) error {
	_, err := d.ListModels(api)
	return err
}

var _ ModelDriver = (*openAIChatDriver)(nil)

func validateModelResponseCode(raw json.RawMessage) error {
	if len(raw) == 0 {
		return nil
	}
	var code *int
	if err := json.Unmarshal(raw, &code); err != nil || code == nil || *code != 0 {
		return fmt.Errorf("openai-compatible: invalid response code or provider error")
	}
	return nil
}

// decodeContent preserves the string-only contract unless a provider explicitly
// opts into its structured response format.
func (d *openAIChatDriver) decodeContent(raw json.RawMessage) (string, string, error) {
	if d.parseContent != nil {
		return d.parseContent(raw)
	}
	if len(raw) == 0 || string(raw) == "null" {
		return "", "", nil
	}
	var content string
	if err := json.Unmarshal(raw, &content); err != nil {
		return "", "", fmt.Errorf("openai-compatible: invalid content: %w", err)
	}
	return content, "", nil
}
