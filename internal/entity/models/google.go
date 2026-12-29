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
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"math"
	"net/http"
	"net/url"
	"regexp"
	"strings"
	"time"

	"google.golang.org/genai"

	"multirag/internal/common"
)

// GoogleModel implements Gemini text chat, embeddings and model discovery.
type GoogleModel struct {
	BaseURL   map[string]string
	URLSuffix URLSuffix
}

func NewGoogleModel(baseURL map[string]string, urlSuffix URLSuffix) *GoogleModel {
	return &GoogleModel{BaseURL: maps.Clone(baseURL), URLSuffix: urlSuffix}
}

func (g *GoogleModel) Name() string { return "Gemini" }

func googleContext(config *APIConfig) (context.Context, context.CancelFunc) {
	ctx := context.Background()
	if config != nil && config.Context != nil {
		ctx = config.Context
	}
	return context.WithTimeout(ctx, 2*time.Minute)
}

func (g *GoogleModel) client(ctx context.Context, config *APIConfig) (*genai.Client, error) {
	if config == nil || config.APIKey == nil || strings.TrimSpace(*config.APIKey) == "" {
		return nil, errors.New("Google API key is required")
	}
	baseURL := ""
	if config.Region != nil {
		baseURL = strings.TrimSpace(g.BaseURL[*config.Region])
	}
	if baseURL == "" {
		baseURL = strings.TrimSpace(g.BaseURL["default"])
	}
	if baseURL == "" {
		return nil, errors.New("Google base URL is not configured")
	}
	// A selected custom endpoint must fail closed rather than let the SDK
	// reinterpret malformed URLs or attach credentials to an unintended target.
	endpoint, err := url.Parse(baseURL)
	if err != nil || (endpoint.Scheme != "http" && endpoint.Scheme != "https") || endpoint.Hostname() == "" || endpoint.User != nil || endpoint.RawQuery != "" || endpoint.ForceQuery || endpoint.Fragment != "" {
		return nil, errors.New("Google base URL must be an HTTP(S) endpoint without credentials, query or fragment")
	}
	version := "v1beta"
	baseURL = strings.TrimRight(baseURL, "/")
	if strings.HasSuffix(baseURL, "/v1") {
		version = "v1"
	}
	baseURL = strings.TrimSuffix(baseURL, "/"+version)
	client, err := genai.NewClient(ctx, &genai.ClientConfig{
		APIKey: strings.TrimSpace(*config.APIKey), Backend: genai.BackendGeminiAPI,
		HTTPClient:  &http.Client{Timeout: 2 * time.Minute, Transport: hostedModelTransport(), CheckRedirect: rejectModelRedirect},
		HTTPOptions: genai.HTTPOptions{BaseURL: baseURL, APIVersion: version},
	})
	if err != nil {
		return nil, errors.New("Google client configuration is invalid")
	}
	return client, nil
}

// Provider bodies and transport URLs may contain credentials. Preserve useful status
// and cancellation without exposing either in returned errors.
func googleRequestError(ctx context.Context, err error) error {
	if ctx.Err() != nil {
		return ctx.Err()
	}
	var apiError genai.APIError
	if errors.As(err, &apiError) {
		return fmt.Errorf("Google request failed (HTTP %d)", apiError.Code)
	}
	return errors.New("Google request failed")
}

func googleGenerationConfig(config *ChatConfig) (*genai.GenerateContentConfig, error) {
	result := &genai.GenerateContentConfig{}
	if config == nil {
		return result, nil
	}
	if config.Thinking != nil {
		result.ThinkingConfig = &genai.ThinkingConfig{IncludeThoughts: *config.Thinking}
		if !*config.Thinking {
			budget := int32(0)
			result.ThinkingConfig.ThinkingBudget = &budget
		}
	}
	if config.MaxTokens != nil {
		if *config.MaxTokens < 0 || *config.MaxTokens > math.MaxInt32 {
			return nil, errors.New("Google max_tokens is out of int32 range")
		}
		result.MaxOutputTokens = int32(*config.MaxTokens)
	}
	if config.Temperature != nil {
		v := float32(*config.Temperature)
		result.Temperature = &v
	}
	if config.TopP != nil {
		v := float32(*config.TopP)
		result.TopP = &v
	}
	if config.Stop != nil {
		result.StopSequences = append([]string(nil), (*config.Stop)...)
	}
	return result, nil
}

func validateGoogleChat(modelName, message *string) error {
	if modelName == nil || strings.TrimSpace(*modelName) == "" {
		return errors.New("Google model name is required")
	}
	if message == nil {
		return errors.New("Google message is required")
	}
	return nil
}

// googleText separates thought parts from answer parts, guarding usage-only chunks.
// Gemini accepts one native declaration bundle and a single calling mode.
func googleTools(config *ChatConfig, generation *genai.GenerateContentConfig) error {
	if config == nil || config.Tools == nil {
		return nil
	}
	type declaration struct {
		Name        string `json:"name"`
		Description string `json:"description"`
		Parameters  any    `json:"parameters"`
	}
	var raw []struct {
		declaration
		Function *declaration `json:"function"`
		Type     string       `json:"type"`
	}
	data, err := json.Marshal(config.Tools)
	if err != nil || json.Unmarshal(data, &raw) != nil {
		return errors.New("invalid Gemini tool declarations")
	}
	if len(raw) == 0 {
		return nil
	}
	tools := &genai.Tool{}
	seen := make(map[string]bool)
	for _, entry := range raw {
		fn := entry.Function
		if fn == nil {
			fn = &entry.declaration
		}
		if entry.Type != "" && entry.Type != "function" || strings.TrimSpace(fn.Name) == "" || seen[fn.Name] {
			return errors.New("invalid Gemini function declaration")
		}
		seen[fn.Name] = true
		tools.FunctionDeclarations = append(tools.FunctionDeclarations, &genai.FunctionDeclaration{Name: fn.Name, Description: fn.Description, ParametersJsonSchema: fn.Parameters})
	}
	mode := genai.FunctionCallingConfigModeAuto
	if config.ToolChoice != nil {
		switch strings.ToLower(strings.TrimSpace(*config.ToolChoice)) {
		case "", "auto":
		case "none":
			mode = genai.FunctionCallingConfigModeNone
		case "required", "any":
			mode = genai.FunctionCallingConfigModeAny
		default:
			return errors.New("invalid Gemini tool choice")
		}
	}
	generation.Tools = []*genai.Tool{tools}
	generation.ToolConfig = &genai.ToolConfig{FunctionCallingConfig: &genai.FunctionCallingConfig{Mode: mode}}
	return nil
}

// Google omits IDs on some models. Number the calls over the whole turn,
// including earlier frames, so parallel function responses remain distinct.
func googleCalls(response *genai.GenerateContentResponse, generation *genai.GenerateContentConfig, calls []map[string]any) ([]map[string]any, error) {
	if response == nil || len(response.Candidates) == 0 || response.Candidates[0] == nil {
		return calls, nil
	}
	candidate := response.Candidates[0]
	if len(generation.Tools) > 0 && candidate.FinishReason != "" && candidate.FinishReason != genai.FinishReasonStop {
		return nil, errors.New("Gemini did not complete the tool turn")
	}
	if candidate.Content == nil {
		return calls, nil
	}
	for _, part := range candidate.Content.Parts {
		if part == nil || part.FunctionCall == nil {
			continue
		}
		fn := part.FunctionCall
		if len(generation.Tools) == 0 || generation.ToolConfig.FunctionCallingConfig.Mode == genai.FunctionCallingConfigModeNone || len(fn.PartialArgs) > 0 || fn.WillContinue != nil && *fn.WillContinue {
			return nil, errors.New("unexpected or partial Gemini function call")
		}
		allowed := false
		for _, decl := range generation.Tools[0].FunctionDeclarations {
			if decl.Name == fn.Name {
				allowed = true
				break
			}
		}
		if !allowed {
			return nil, errors.New("Gemini requested an unbound function")
		}
		id := fn.ID
		if id == "" {
			id = fmt.Sprintf("gemini-call-%d", len(calls))
		}
		args := "{}"
		if fn.Args != nil {
			raw, err := json.Marshal(fn.Args)
			if err != nil {
				return nil, errors.New("invalid Gemini arguments")
			}
			args = string(raw)
		}
		call := map[string]any{"id": id, "type": "function", "function": map[string]any{"name": fn.Name, "arguments": args}}
		if len(part.ThoughtSignature) > 0 {
			call["thought_signature"] = base64.StdEncoding.EncodeToString(part.ThoughtSignature)
		}
		calls = append(calls, call)
	}
	return calls, nil
}

func googleChatUsage(metadata *genai.GenerateContentResponseUsageMetadata) (*TokenUsage, error) {
	if metadata == nil {
		return nil, nil
	}
	if metadata.PromptTokenCount < 0 || metadata.ToolUsePromptTokenCount < 0 || metadata.CandidatesTokenCount < 0 || metadata.ThoughtsTokenCount < 0 {
		return nil, errors.New("Google returned invalid token usage")
	}
	in := int(metadata.PromptTokenCount) + int(metadata.ToolUsePromptTokenCount)
	out := int(metadata.CandidatesTokenCount) + int(metadata.ThoughtsTokenCount)
	total := int(metadata.TotalTokenCount)
	// GenAI's scalar metadata fields cannot distinguish empty from all-zero.
	// A metrics-only tail must not erase a previous nonempty snapshot.
	if in == 0 && out == 0 && total == 0 {
		return nil, nil
	}
	return (&replyUsage{Input: &in, Output: &out, Total: &total}).counts()
}

func googleText(response *genai.GenerateContentResponse, thinking bool) (string, string) {
	var answer, reasoning strings.Builder
	if response == nil || len(response.Candidates) == 0 || response.Candidates[0] == nil || response.Candidates[0].Content == nil {
		return "", ""
	}
	for _, part := range response.Candidates[0].Content.Parts {
		if part == nil {
			continue
		}
		if part.Thought {
			if thinking {
				reasoning.WriteString(part.Text)
			}
		} else {
			answer.WriteString(part.Text)
		}
	}
	return answer.String(), reasoning.String()
}

func (g *GoogleModel) generate(modelName string, contents []*genai.Content, apiConfig *APIConfig, config *ChatConfig, generation *genai.GenerateContentConfig) (*ChatResponse, error) {
	ctx, cancel := googleContext(apiConfig)
	defer cancel()
	client, err := g.client(ctx, apiConfig)
	if err != nil {
		return nil, err
	}
	response, err := client.Models.GenerateContent(ctx, modelName, contents, generation)
	if err != nil {
		return nil, googleRequestError(ctx, err)
	}
	answer, reasoning := googleText(response, config != nil && config.Thinking != nil && *config.Thinking)
	calls, err := googleCalls(response, generation, nil)
	if err != nil {
		return nil, err
	}
	if len(calls) == 0 && answer == "" {
		return nil, errors.New("Google returned no text answer")
	}
	if _, err := toolCallsFromInternal(calls); err != nil {
		return nil, err
	}
	usage, err := googleChatUsage(response.UsageMetadata)
	if err != nil {
		return nil, err
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	return &ChatResponse{Answer: &answer, ReasoningContent: &reasoning, ToolCalls: calls, Usage: usage, requestID: safeRequestID(response.ResponseID, apiConfig)}, nil
}

// ChatWithMessages preserves roles, system instructions and text/image content.
func (g *GoogleModel) ChatWithMessages(ctx context.Context, modelName string, messages []Message, apiConfig *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage) (reply *ChatResponse, callErr error) {
	defer func() { reportChatUsage(modelUsage, apiConfig, reply, callErr) }()
	apiConfig = apiConfig.withContext(ctx)

	if strings.TrimSpace(modelName) == "" {
		return nil, errors.New("Google model name is required")
	}
	contents, generation, err := googleHistory(messages, config)
	if err != nil {
		return nil, err
	}
	return g.generate(modelName, contents, apiConfig, config, generation)
}

func (g *GoogleModel) ChatStreamlyWithSender(parent context.Context, modelName string, messages []Message, apiConfig *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage, sender func(*string, *string) error) error {
	apiConfig = apiConfig.withContext(parent)
	results := resetToolStream(config, modelUsage)
	if strings.TrimSpace(modelName) == "" || len(messages) == 0 {
		return errors.New("Google model and messages are required")
	}
	contents, generation, err := googleHistory(messages, config)
	if err != nil {
		return err
	}
	if sender == nil {
		return errors.New("Google stream sender is required")
	}
	ctx, cancel := googleContext(apiConfig)
	defer cancel()
	client, err := g.client(ctx, apiConfig)
	if err != nil {
		return err
	}
	receivedAnswer, finished := false, false
	var calls []map[string]any
	var usage chatStreamUsage
	for response, err := range client.Models.GenerateContentStream(ctx, modelName, contents, generation) {
		if err != nil {
			return googleRequestError(ctx, err)
		}
		if response != nil {
			counts, countErr := googleChatUsage(response.UsageMetadata)
			if countErr != nil {
				return countErr
			}
			usage.record(response.ResponseID, counts)
			if len(response.Candidates) > 0 && response.Candidates[0] != nil && response.Candidates[0].FinishReason != "" {
				finished = true
			}
			calls, err = googleCalls(response, generation, calls)
			if err != nil {
				return err
			}
		}
		answer, reasoning := googleText(response, config != nil && config.Thinking != nil && *config.Thinking)
		if reasoning != "" {
			if err := sender(nil, &reasoning); err != nil {
				return err
			}
		}
		if answer != "" {
			receivedAnswer = true
			if err := sender(&answer, nil); err != nil {
				return err
			}
		}
	}
	if ctx.Err() != nil {
		return ctx.Err()
	}
	if len(calls) == 0 && !receivedAnswer {
		return errors.New("Google returned no text answer")
	}
	if !finished {
		return io.ErrUnexpectedEOF
	}
	if _, err := toolCallsFromInternal(calls); err != nil {
		return err
	}
	if err := finishToolStream(results, calls, usage.counts, modelUsage, sender); err != nil {
		return err
	}
	if modelUsage != nil {
		modelUsage.RequestID = safeRequestID(usage.id, apiConfig)
	}
	return nil
}

// googleResponseTransport rejects null objects before SDK conversion can panic,
// and null embedding values before the SDK's []float32 decoding turns them into zero.
type googleResponseTransport struct {
	base       http.RoundTripper
	embeddings bool
}

func (t googleResponseTransport) RoundTrip(request *http.Request) (*http.Response, error) {
	response, err := t.base.RoundTrip(request)
	if err != nil || response.StatusCode < 200 || response.StatusCode >= 300 {
		return response, err
	}
	var reader io.Reader = response.Body
	if !t.embeddings {
		reader = io.LimitReader(reader, (1<<20)+1)
	}
	body, err := io.ReadAll(reader)
	response.Body.Close()
	if !t.embeddings && len(body) > 1<<20 {
		return nil, errors.New("Google model inventory exceeds page limit")
	}
	if err != nil {
		return nil, errors.New("could not read Google response")
	}
	var payload struct {
		Embeddings []*struct {
			Values []*float32 `json:"values"`
		} `json:"embeddings"`
		Models *[]map[string]json.RawMessage `json:"models"`
		Error  json.RawMessage               `json:"error"`
	}
	if err := json.Unmarshal(body, &payload); err != nil || bytes.Equal(bytes.TrimSpace(body), []byte("null")) || len(payload.Error) != 0 && string(payload.Error) != "null" {
		return nil, errors.New("invalid Google response")
	}
	if t.embeddings && len(payload.Embeddings) == 0 {
		return nil, errors.New("invalid Google embedding response")
	}
	if !t.embeddings {
		if payload.Models == nil {
			return nil, errors.New("missing Google model inventory")
		}
		for _, model := range *payload.Models {
			if raw, ok := model["supportedGenerationMethods"]; ok {
				var actions []*string
				if json.Unmarshal(raw, &actions) != nil || actions == nil {
					return nil, errors.New("invalid Google model actions")
				}
				for _, action := range actions {
					if action == nil {
						return nil, errors.New("invalid Google model action")
					}
				}
			}
			var name string
			if err := json.Unmarshal(model["name"], &name); err != nil || strings.TrimSpace(name) == "" {
				return nil, errors.New("invalid Google model response")
			}
		}
	}
	for _, embedding := range payload.Embeddings {
		if embedding == nil {
			return nil, errors.New("invalid Google embedding")
		}
		for _, value := range embedding.Values {
			if value == nil {
				return nil, errors.New("invalid Google embedding value")
			}
		}
	}
	response.Body = io.NopCloser(bytes.NewReader(body))
	return response, nil
}

// Embed uses the SDK's batchEmbedContents endpoint and retains provider order.
func (g *GoogleModel) Embed(parent context.Context, modelName *string, texts []string, apiConfig *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	apiConfig = apiConfig.withContext(parent)

	if len(texts) == 0 {
		return []EmbeddingData{}, nil
	}
	if modelName == nil || strings.TrimSpace(*modelName) == "" {
		return nil, errors.New("Google model name is required")
	}
	for _, text := range texts {
		if strings.TrimSpace(text) == "" {
			return nil, errors.New("Google embedding text must not be blank")
		}
	}
	embeddingConfig := &genai.EmbedContentConfig{TaskType: "RETRIEVAL_DOCUMENT"}
	if config != nil {
		if config.Dimension < 0 || config.Dimension > math.MaxInt32 {
			return nil, errors.New("Google embedding dimension must be a non-negative int32")
		}
		if config.Dimension > 0 {
			dimension := int32(config.Dimension)
			embeddingConfig.OutputDimensionality = &dimension
		}
		if config.Query {
			embeddingConfig.TaskType = "RETRIEVAL_QUERY"
		}
	}
	ctx, cancel := googleContext(apiConfig)
	defer cancel()
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	client, err := g.client(ctx, apiConfig)
	if err != nil {
		return nil, err
	}
	// Each SDK client is request-scoped; other Google calls retain their transport.
	client.ClientConfig().HTTPClient.Transport = googleResponseTransport{base: hostedModelTransport(), embeddings: true}
	contents := make([]*genai.Content, len(texts))
	for i, text := range texts {
		contents[i] = genai.NewContentFromText(text, genai.RoleUser)
	}
	response, err := client.Models.EmbedContent(ctx, *modelName, contents, embeddingConfig)
	if err != nil {
		return nil, googleRequestError(ctx, err)
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if response == nil || len(response.Embeddings) != len(texts) {
		return nil, errors.New("Google embedding count does not match input")
	}
	vectors := make([][]float64, len(response.Embeddings))
	for i, embedding := range response.Embeddings {
		if embedding == nil {
			return nil, errors.New("Google returned an invalid embedding")
		}
		if config != nil && config.Dimension > 0 && len(embedding.Values) != config.Dimension {
			return nil, errors.New("Google embedding dimension does not match request")
		}
		vectors[i] = make([]float64, len(embedding.Values))
		nonzero := false
		for j, value := range embedding.Values {
			vectors[i][j] = float64(value)
			nonzero = nonzero || value != 0
		}
		if !nonzero {
			return nil, errors.New("Google returned an empty or zero embedding")
		}
	}
	if err := ValidateEmbeddings(vectors, len(texts)); err != nil {
		return nil, err
	}
	return embeddingData(vectors), nil
}
func (g *GoogleModel) Balance(ctx context.Context, apiConfig *APIConfig) (map[string]interface{}, error) {
	return nil, errors.New("Google balance lookup is unsupported")
}

var googleDiscoveryID = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$`)

type googleDiscoveryCapabilities struct {
	declared, generate, embed bool
	limit                     int
}

// A remote action is a capability declaration. A display name is never an ID.
// Without an action only existing catalog metadata can make a model selectable.
func (c googleDiscoveryCapabilities) types(catalog []string) []string {
	var types []string
	if catalog == nil {
		if c.generate {
			types = append(types, "chat")
		}
		if c.embed {
			types = append(types, "embedding")
		}
		return types
	}
	for _, kind := range catalog {
		switch kind {
		case "chat", "vision", "image2text":
			if !c.declared || c.generate {
				types = append(types, kind)
			}
		case "embedding":
			if !c.declared || c.embed {
				types = append(types, kind)
			}
		}
	}
	return types
}

func (g *GoogleModel) ListModels(parent context.Context, apiConfig *APIConfig) ([]ListModelResponse, error) {
	apiConfig = apiConfig.withContext(parent)

	ctx, cancel := googleContext(apiConfig)
	defer cancel()
	client, err := g.client(ctx, apiConfig)
	if err != nil {
		return nil, err
	}
	client.ClientConfig().HTTPClient.Transport = googleResponseTransport{base: hostedModelTransport()}
	names := []string{}
	models := map[string]googleDiscoveryCapabilities{}
	seen := map[string]bool{}
	total := 0
	token := ""
	for {
		page, err := client.Models.List(ctx, &genai.ListModelsConfig{PageToken: token})
		if err != nil {
			return nil, googleRequestError(ctx, err)
		}
		total += len(page.Items)
		if total > 2000 {
			return nil, errors.New("Google model inventory exceeds limit")
		}
		for _, model := range page.Items {
			if model == nil || model.InputTokenLimit < 0 {
				return nil, errors.New("invalid Google model")
			}
			name := strings.TrimPrefix(model.Name, "models/")
			key := strings.TrimSpace(*apiConfig.APIKey)
			if !googleDiscoveryID.MatchString(name) || name == key || len(key) >= 8 && strings.Contains(name, key) {
				return nil, errors.New("invalid Google model ID")
			}
			caps := googleDiscoveryCapabilities{declared: len(model.SupportedActions) > 0, limit: int(model.InputTokenLimit)}
			for _, action := range model.SupportedActions {
				switch action {
				case "generateContent":
					caps.generate = true
				case "embedContent", "batchEmbedContents":
					caps.embed = true
				}
			}
			if previous, ok := models[name]; ok {
				if previous != caps {
					return nil, errors.New("inconsistent Google model declaration")
				}
				continue
			}
			models[name] = caps
			if !caps.declared || caps.generate || caps.embed {
				names = append(names, name)
			}
		}
		if page.NextPageToken == "" {
			break
		}
		token = page.NextPageToken
		if seen[token] || len(seen) >= 127 || len(token) > 4096 || strings.TrimSpace(token) != token || token == *apiConfig.APIKey || len(*apiConfig.APIKey) >= 8 && strings.Contains(token, *apiConfig.APIKey) {
			return nil, errors.New("invalid or repeated Google model page token")
		}
		seen[token] = true
	}
	rows, err := ParseListModel(apiConfig, g.Name(), names, nil)
	if err != nil {
		return nil, err
	}
	result := rows[:0]
	for _, row := range rows {
		caps := models[row.Name]
		row.ModelTypes = caps.types(row.ModelTypes)
		if len(row.ModelTypes) == 0 {
			continue
		}
		if row.MaxTokens == nil && caps.limit > 0 {
			row.MaxTokens = &caps.limit
		}
		result = append(result, row)
	}
	return result, nil
}

func (g *GoogleModel) CheckConnection(ctx context.Context, apiConfig *APIConfig) error {
	apiConfig = apiConfig.withContext(ctx)

	_, err := g.ListModels(ctx, apiConfig)
	return err
}

func (m *GoogleModel) Rerank(ctx context.Context, modelName *string, query string, texts []string, apiConfig *APIConfig, rerankConfig *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	return nil, fmt.Errorf("%s: rerank is not supported", m.Name())
}

func googleHistory(messages []Message, config *ChatConfig) ([]*genai.Content, *genai.GenerateContentConfig, error) {
	if err := ValidateMessages(messages); err != nil {
		return nil, nil, err
	}
	generation, err := googleGenerationConfig(config)
	if err != nil {
		return nil, nil, err
	}
	if err := googleTools(config, generation); err != nil {
		return nil, nil, err
	}
	pending := map[string]string{}
	var contents []*genai.Content
	var system []*genai.Part
	for _, message := range messages {
		if message.Role == "tool" {
			name := pending[message.ToolCallID]
			if name == "" {
				return nil, nil, errors.New("unmatched Gemini function result")
			}
			delete(pending, message.ToolCallID)
			var output map[string]any
			text, ok := message.Content.(string)
			if !ok || json.Unmarshal([]byte(text), &output) != nil || output == nil {
				output = map[string]any{"output": message.Content}
			}
			part := &genai.Part{FunctionResponse: &genai.FunctionResponse{ID: message.ToolCallID, Name: name, Response: output}}
			last := contents[len(contents)-1]
			if last.Role == genai.RoleUser {
				last.Parts = append(last.Parts, part)
			} else {
				contents = append(contents, genai.NewContentFromParts([]*genai.Part{part}, genai.RoleUser))
			}
			continue
		}
		if len(pending) > 0 {
			return nil, nil, errors.New("missing Gemini function result")
		}
		var parts []*genai.Part
		if message.ReasoningContent != nil && *message.ReasoningContent != "" {
			parts = append(parts, &genai.Part{Text: *message.ReasoningContent, Thought: true})
		}
		if text, ok := message.Content.(string); ok {
			parts = append(parts, genai.NewPartFromText(text))
		} else if message.Content != nil {
			items, err := ContentParts(message.Content)
			if err != nil {
				return nil, nil, err
			}
			for _, part := range items {
				if part["type"] == "text" {
					parts = append(parts, genai.NewPartFromText(part["text"].(string)))
					continue
				}
				if message.Role == "system" {
					return nil, nil, errors.New("Google system instructions only support text")
				}
				if part["type"] != "image_url" {
					return nil, nil, fmt.Errorf("Google does not support %s content in this adapter", part["type"])
				}
				img := part["image_url"].(map[string]any)
				raw := img["url"].(string)
				if strings.HasPrefix(raw, "data:") {
					mime, data, err := imageData(raw)
					if err != nil {
						return nil, nil, err
					}
					parts = append(parts, genai.NewPartFromBytes(data, mime))
				} else {
					parts = append(parts, &genai.Part{FileData: &genai.FileData{FileURI: raw}})
				}
			}
		}
		switch message.Role {
		case "system":
			system = append(system, parts...)
		case "user":
			contents = append(contents, genai.NewContentFromParts(parts, genai.RoleUser))
		case "assistant", "model":
			calls, err := toolCallsFromInternal(message.ToolCalls)
			if err != nil {
				return nil, nil, err
			}
			for _, call := range calls {
				var args map[string]any
				if err := json.Unmarshal([]byte(call.Function.Arguments), &args); err != nil {
					return nil, nil, errors.New("invalid Gemini function history")
				}
				fn := &genai.FunctionCall{ID: call.ID, Name: call.Function.Name, Args: args}
				part := &genai.Part{FunctionCall: fn}
				if sig, ok := call.Extra["thought_signature"].(string); ok {
					part.ThoughtSignature, err = base64.StdEncoding.DecodeString(sig)
					if err != nil {
						return nil, nil, errors.New("invalid Gemini thought signature")
					}
				}
				parts = append(parts, part)
				pending[call.ID] = call.Function.Name
			}
			contents = append(contents, genai.NewContentFromParts(parts, genai.RoleModel))
		}
	}
	if len(pending) > 0 {
		return nil, nil, errors.New("incomplete Gemini function history")
	}
	if len(contents) == 0 {
		return nil, nil, errors.New("Google conversation requires a user or model message")
	}
	if len(system) != 0 {
		generation.SystemInstruction = genai.NewContentFromParts(system, genai.RoleUser)
	}
	return contents, generation, nil
}
