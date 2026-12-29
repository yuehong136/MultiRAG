// Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at http://www.apache.org/licenses/LICENSE-2.0
package models

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"maps"
	"net/http"
	"strings"
	"time"

	"multirag/internal/common"
	"multirag/internal/utility"
)

// openAIChatDriver shares the HTTP and response contract of the hosted chat providers.
type openAIChatDriver struct {
	*DummyModel
	BaseModel
	parser                  ParserConfig
	requireToolDone         bool
	requireStreamDone       bool
	fragmentedToolIDs       bool
	trimReasoning           bool
	provider                string
	buildBody               func(string, []Message, *ChatConfig, bool) (map[string]interface{}, error)
	splitReasoning          bool
	reasoningAlias          bool
	reasoningFallback       bool
	rootFinishReason        bool
	optionalDiscoveryKey    bool
	optionalAPIKey          bool
	thinkingAlias           bool
	parseContent            func(json.RawMessage) (string, string, error)
	waitForStreamEOF        bool
	allowReasoningOnlyReply bool
	inlineThink             bool
	rejectNonzeroCode       bool
	authHeader              string
	accept                  string
	strictDiscovery         bool
	strictStream            bool
	sseEvents               bool
	terminalWithoutDelta    bool
	azureContentFilter      bool
	streamIdleTimeout       time.Duration
}

// The pool belongs to the endpoint policy, not a tenant or credential.
func hostedModelTransport() http.RoundTripper { return utility.GetSSRFHTTPClient().Transport }
func localModelTransport() http.RoundTripper  { return utility.GetSchemeSafeHTTPClient().Transport }

func newOpenAIChatDriver(baseURL map[string]string, suffix URLSuffix, provider string, buildBody func(string, []Message, *ChatConfig, bool) (map[string]interface{}, error)) *openAIChatDriver {
	return &openAIChatDriver{DummyModel: NewDummyModel(maps.Clone(baseURL), suffix), BaseModel: BaseModel{httpClient: &http.Client{Transport: hostedModelTransport(), CheckRedirect: rejectModelRedirect}}, provider: provider, buildBody: buildBody}
}
func (d *openAIChatDriver) Name() string { return d.provider }

// Only providers that reject an explicit false on a streaming call opt in.
// The entry point still determines the wire protocol.
func validateStreamConfig(config *ChatConfig, stream bool) error {
	if stream && config != nil && config.Stream != nil && !*config.Stream {
		return fmt.Errorf("stream must be true")
	}
	return nil
}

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
		if d.provider == "OpenAI-API-Compatible" {
			key, err = CompatibleAccessToken(key)
			if err != nil {
				return nil, err
			}
		}
		if d.provider == "mistral" {
			key, _, err = MistralCredentials(key)
			if err != nil {
				return nil, err
			}
		}
	}
	if d.provider == "jina" {
		if payload, ok := body.(map[string]any); ok {
			if history, ok := payload["messages"].([]Message); ok {
				payload["messages"] = prepareJinaMessages(baseURL, history)
			}
		}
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
		return nil, fmt.Errorf("invalid model endpoint")
	}
	if d.provider == "minimax" {
		key, err = minimaxAuth(req, key)
		if err != nil {
			return nil, err
		}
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
	return d.send(req)
}

// A missing usage object means the provider did not report counts.
// Preserve an explicit zero instead of substituting a local estimate.
type chatReplyWithUsage struct {
	aliyunChatResponse
	Usage     *replyUsage `json:"usage"`
	RequestID string      `json:"request_id"`
}

// Streaming counts are cumulative. Publish only the final snapshot after a
// complete response, so failed or interrupted streams cannot leak stale usage.
func finishUsageStream(config *ChatConfig, usage *TokenUsage, modelUsage *common.ModelUsage, sender func(*string, *string) error) error {
	done := "[DONE]"
	if err := sender(&done, nil); err != nil {
		return err
	}
	if config != nil {
		config.UsageResult = usage
	}
	usage.report(modelUsage)
	return nil
}

func (d *openAIChatDriver) chat(name string, messages []Message, apiConfig *APIConfig, config *ChatConfig) (*ChatResponse, error) {
	body, err := d.buildBody(name, messages, config, false)
	if err != nil {
		return nil, err
	}
	local, cancel := modelCallConfig(requestContext(apiConfig), apiConfig)
	defer cancel()
	resp, err := d.request(http.MethodPost, d.URLSuffix.Chat, local, body)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	toolMode := body["tools"] != nil
	if toolMode {
		switch d.provider {
		case "RAGcon", "xiaomi":
			return decodeBoundToolResponse(resp.Body, local)
		}
	}
	var result struct {
		wireUsage
		minimaxStatus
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
	if d.provider == "minimax" {
		if err := result.minimaxStatus.err(result.Error); err != nil {
			return nil, err
		}
	}
	if len(result.Error) != 0 && string(result.Error) != "null" {
		return nil, fmt.Errorf("openai-compatible: provider returned an error")
	}
	if d.rejectNonzeroCode || toolMode {
		if err := validateModelResponseCode(result.Code); err != nil {
			return nil, err
		}
	}
	if len(result.Choices) == 0 {
		return nil, fmt.Errorf("openai-compatible: no text answer")
	}
	choice := result.Choices[0]
	message := choice.Message
	if len(message.ToolCalls) > 0 {
		if !toolMode || (choice.FinishReason != nil && *choice.FinishReason != "tool_calls" && *choice.FinishReason != "stop") {
			return nil, fmt.Errorf("unexpected tool call response")
		}
		if _, err := validateBoundToolCalls(message.ToolCalls, config.Tools); err != nil {
			return nil, err
		}
	} else if d.strictStream || toolMode {
		if err := validateStrictChatFinish(choice.FinishReason); err != nil {
			return nil, err
		}
	}
	if d.azureContentFilter {
		choice := result.Choices[0]
		if err := azureOpenAIFilterResult(choice.FinishReason, choice.ContentFilterResults, false); err != nil {
			return nil, err
		}
	}
	content, extraReasoning, err := d.decodeContent(message.Content)
	if err != nil {
		return nil, err
	}
	if d.inlineThink && d.provider != "jina" {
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
	reasoning = d.reasoning(reasoning, message.Reasoning)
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
	if (reasoning == nil || *reasoning == "") && d.splitReasoning {
		class := chatModelClass(name, config)
		reasoning, answer = GetThinkingAndAnswer(&class, answer)
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	if (toolMode || d.trimReasoning || d.allowReasoningOnlyReply) && reasoning != nil {
		trimmed := strings.TrimPrefix(*reasoning, "\n")
		reasoning = &trimmed
	}
	reasoningOnly := d.allowReasoningOnlyReply && reasoning != nil && strings.TrimSpace(*reasoning) != ""
	if len(message.ToolCalls) == 0 && (answer == nil || strings.TrimSpace(*answer) == "") && !reasoningOnly {
		return nil, fmt.Errorf("openai-compatible: no text answer")
	}
	usage, err := parseChatUsage(result.Usage, d.parser.ResponseParser)
	if err != nil {
		return nil, err
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	if d.provider == "stepfun" && usage != nil && usage.TotalTokens == 0 {
		usage = nil
	}
	return &ChatResponse{requestID: result.id(), Answer: answer, ReasoningContent: reasoning, ToolCalls: message.ToolCalls, Usage: usage}, nil
}
func (d *openAIChatDriver) ChatWithMessages(ctx context.Context, name string, messages []Message, apiConfig *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage) (reply *ChatResponse, callErr error) {
	apiConfig = apiConfig.withContext(ctx)

	defer func() { reportChatUsage(modelUsage, apiConfig, reply, callErr) }()
	return d.chat(name, messages, apiConfig, config)
}

func (d *openAIChatDriver) ChatStreamlyWithSender(parent context.Context, name string, messages []Message, apiConfig *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage, sender func(*string, *string) error) (streamErr error) {
	apiConfig = apiConfig.withContext(parent)

	results := resetToolStream(config, modelUsage)
	defer func() {
		if streamErr != nil {
			resetToolStream(results, modelUsage)
		}
	}()
	apiConfig, cancelCall := modelStreamConfig(parent, apiConfig)
	defer cancelCall()
	if sender == nil {
		return fmt.Errorf("stream sender is required")
	}
	body, err := d.buildBody(name, messages, config, true)
	if err != nil {
		return err
	}
	if d.parser.RequestStreamUsage {
		body["stream_options"] = map[string]bool{"include_usage": true}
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
	if body["tools"] != nil {
		switch d.provider {
		case "RAGcon", "xiaomi":
			return readIndexedToolStream(resp.Body, apiConfig, false, sender, results, modelUsage)
		}
		decoder := d.parser.streamDecoder(config)
		decoder.compatible = d
		decoder.fragmentedIDs = d.fragmentedToolIDs
		return decoder.stream(resp.Body, apiConfig, d.requireToolDone, sender, results, modelUsage)
	}
	scanner := newChatEventReader(resp.Body, d, d.sseEvents)
	receivedAnswer, finished := false, false
	var usage chatStreamUsage
	waitForUsage := body["stream_options"] != nil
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
		if !receivedAnswer {
			return fmt.Errorf("openai-compatible: stream returned no text answer")
		}
		return usage.finish(apiConfig, results, modelUsage, sender)
	}
	for {
		data, ok, err := scanner.next()
		if err != nil {
			return err
		}
		if !ok {
			break
		}
		if err := requestContext(apiConfig).Err(); err != nil {
			return err
		}

		if strings.TrimSpace(data) == "" {
			continue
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
			Choices []*openAIStreamChoice `json:"choices"`
			Error   json.RawMessage       `json:"error"`
			wireUsage
			minimaxStatus
			Code         json.RawMessage `json:"code"`
			FinishReason *string         `json:"finish_reason"`
		}
		if err := json.Unmarshal([]byte(data), &event); err != nil {
			return fmt.Errorf("openai-compatible: decode stream: %w", err)
		}
		if d.provider == "minimax" {
			if err := event.minimaxStatus.err(event.Error); err != nil {
				return err
			}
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
		counts, err := parseChatUsage(event.Usage, d.parser.StreamParser)
		if err != nil {
			return err
		}
		usage.record(event.id(), counts)
		if len(event.Choices) == 0 {
			if d.rootFinishReason && event.FinishReason != nil && *event.FinishReason != "" {
				if waitForUsage {
					finished = true
					continue
				}
				return complete()
			}
			if len(event.Usage) > 0 && string(event.Usage) != "null" && (d.provider != "GiteeAI" || event.Choices != nil) {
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
		if len(delta.ToolCalls) > 0 {
			return fmt.Errorf("unrequested tool call fragment")
		}
		if err := d.normalizeReasoning(delta); err != nil {
			return err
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
			for _, segment := range extractor.feedDelta(content, delta, d) {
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
			if d.waitForStreamEOF || waitForUsage {
				finished = true
				continue
			}
			return complete()
		}
	}
	if err := requestContext(apiConfig).Err(); err != nil {
		return err
	}
	if err := scanner.Err(); err != nil {
		return err
	}
	if finished && !d.requireStreamDone {
		return complete()
	}
	return io.ErrUnexpectedEOF
}

type openAIToolDelta struct {
	Type     string `json:"type"`
	Index    *int   `json:"index"`
	ID       string `json:"id"`
	Function struct {
		Name      string `json:"name"`
		Arguments string `json:"arguments"`
	} `json:"function"`
}
type openAIStreamDelta struct {
	Type            json.RawMessage   `json:"type"`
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
	Index        int                `json:"index"`
	FinishReason *string            `json:"finish_reason"`
	Delta        *openAIStreamDelta `json:"delta"`
}

func (d *openAIChatDriver) ListModels(ctx context.Context, config *APIConfig) ([]ListModelResponse, error) {
	local, cancel := modelCallConfig(ctx, config)
	defer cancel()
	resp, err := d.request(http.MethodGet, d.URLSuffix.Models, local, nil)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if d.strictDiscovery {
		names, err := strictProviderModelNames(resp.Body)
		if ctxErr := requestContext(local).Err(); ctxErr != nil {
			return nil, ctxErr
		}
		return ParseListModel(config, d.Name(), names, err)
	}
	var result ModelList
	// Cancellation may interrupt the body after a successful response header.
	err = decodeBoundedModelJSON(resp.Body, &result)
	if ctxErr := requestContext(local).Err(); ctxErr != nil {
		return nil, ctxErr
	}
	if err != nil {
		return nil, fmt.Errorf("invalid model list")
	}
	if modelResponseHasError(result.Error) {
		return nil, fmt.Errorf("openai-compatible: model list error")
	}
	if result.Models == nil {
		return nil, fmt.Errorf("openai-compatible: missing model list")
	}
	names := make([]string, 0, len(result.Models))
	for _, item := range result.Models {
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
func (d *openAIChatDriver) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	return nil, fmt.Errorf("%w: %s embedding", ErrUnsupportedCapability, d.provider)
}
func (d *openAIChatDriver) Rerank(ctx context.Context, name *string, query string, texts []string, api *APIConfig, rerankConfig *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	return nil, fmt.Errorf("%w: %s rerank", ErrUnsupportedCapability, d.provider)
}
func (d *openAIChatDriver) Balance(ctx context.Context, api *APIConfig) (map[string]interface{}, error) {
	return nil, fmt.Errorf("%w: %s balance", ErrUnsupportedCapability, d.provider)
}
func (d *openAIChatDriver) CheckConnection(ctx context.Context, api *APIConfig) error {
	api = api.withContext(ctx)

	_, err := d.ListModels(ctx, api)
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

func (d *openAIChatDriver) reasoning(content, reasoning *string) *string {
	if extract := d.parser.ExtractStreamReasoning; extract != nil {
		return extract(content, reasoning)
	}
	if d.provider == "stepfun" && reasoning != nil && *reasoning != "" {
		return reasoning
	}
	return content
}

func (d *openAIChatDriver) normalizeReasoning(delta *openAIStreamDelta) error {
	if d.thinkingAlias && (delta.Reasoning == nil || *delta.Reasoning == "") && (delta.RouterReasoning == nil || *delta.RouterReasoning == "") && len(delta.Thinking) > 0 && string(delta.Thinking) != "null" {
		var thinking string
		if err := json.Unmarshal(delta.Thinking, &thinking); err != nil {
			return fmt.Errorf("invalid thinking content")
		}
		delta.Reasoning = &thinking
	}
	delta.Reasoning = d.reasoning(delta.Reasoning, delta.RouterReasoning)
	if d.parser.ExtractStreamReasoning != nil {
		delta.RouterReasoning = nil
	}
	return nil
}
