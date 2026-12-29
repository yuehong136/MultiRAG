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
	"slices"
	"strconv"
	"strings"
	"unicode"

	"multirag/internal/common"
)

// VolcEngine implements Ark chat, discovery and text input to multimodal embedding.
type VolcEngine struct {
	*DummyModel
	httpClient *http.Client
}

func NewVolcEngine(baseURL map[string]string, suffix URLSuffix) *VolcEngine {
	return &VolcEngine{DummyModel: NewDummyModel(maps.Clone(baseURL), suffix), httpClient: &http.Client{Transport: hostedModelTransport(), CheckRedirect: rejectModelRedirect}}
}
func (v *VolcEngine) Name() string { return "volcengine" }

func volcEngineBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]interface{}, error) {
	body, err := boundChatBody(name, messages, config, stream)
	if err != nil {
		return nil, err
	}
	if stream {
		body["stream_options"] = map[string]bool{"include_usage": true}
	}
	if config == nil || config.Thinking == nil {
		return body, nil
	}
	mode := "disabled"
	if *config.Thinking {
		effort := "medium"
		if config.Effort != nil {
			effort = *config.Effort
		}
		switch effort {
		case "none", "minimal":
			effort = "minimal"
		case "auto", "default", "":
			effort, mode = "medium", "enabled"
		case "low", "medium", "high", "xhigh", "max":
			mode = "enabled"
		default:
			return nil, fmt.Errorf("volcengine: invalid effort level")
		}
		body["reasoning_effort"] = effort
	}
	body["thinking"] = map[string]string{"type": mode}
	return body, nil
}

// The provider form stores api_key and endpoint_id. Older instances use
// ark_api_key and ep_id. Never forward an invalid JSON envelope as a token.
func volcEngineCredentials(stored string) (key, endpoint string, err error) {
	invalid := fmt.Errorf("volcengine: invalid stored credentials")
	if stored == "" || strings.TrimSpace(stored) != stored {
		return "", "", invalid
	}
	if strings.HasPrefix(stored, "{") {
		var fields map[string]any
		if decodeStrictModelJSON(strings.NewReader(stored), &fields) != nil {
			return "", "", invalid
		}
		for name, value := range fields {
			var dest *string
			switch name {
			case "api_key", "ark_api_key":
				dest = &key
			case "endpoint_id", "ep_id":
				dest = &endpoint
			case "is_tools", "dimensions", "encoding_format":
				continue
			default:
				return "", "", invalid
			}
			text, ok := value.(string)
			if !ok || text == "" || strings.TrimSpace(text) != text || strings.IndexFunc(text, unicode.IsControl) >= 0 || *dest != "" && *dest != text {
				return "", "", invalid
			}
			*dest = text
		}
	} else {
		if stored[0] == '[' || stored[0] == '"' || json.Valid([]byte(stored)) {
			return "", "", invalid
		}
		key = stored
	}
	if key == "" || strings.IndexFunc(key, func(r rune) bool { return r < 33 || r > 126 }) >= 0 {
		return "", "", invalid
	}
	return key, endpoint, nil
}

func (v *VolcEngine) request(method, suffix string, config *APIConfig, body map[string]any) (*http.Response, error) {
	if config == nil || config.APIKey == nil || strings.TrimSpace(*config.APIKey) == "" {
		return nil, fmt.Errorf("volcengine: API key is required")
	}
	if suffix == "" {
		return nil, fmt.Errorf("volcengine: endpoint suffix is missing")
	}
	baseURL, err := resolveModelBaseURL(v.BaseURL, config.Region)
	if err != nil {
		return nil, err
	}
	key, endpoint, err := volcEngineCredentials(*config.APIKey)
	if err != nil {
		return nil, err
	}
	// A deployment is a chat alias only. Embedding and discovery use the
	// catalog ID even when this instance also serves chat.
	if endpoint != "" && body["messages"] != nil {
		body["model"] = endpoint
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
	req.Header.Set("Authorization", "Bearer "+key)
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := v.httpClient.Do(req)
	if err != nil {
		return nil, fmt.Errorf("volcengine request: %w", err)
	}
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		return nil, fmt.Errorf("volcengine request failed (HTTP %d)", resp.StatusCode)
	}
	return resp, nil
}

func (v *VolcEngine) ChatWithMessages(ctx context.Context, name string, messages []Message, apiConfig *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage) (reply *ChatResponse, callErr error) {
	apiConfig = apiConfig.withContext(ctx)

	defer func() { reportChatUsage(modelUsage, apiConfig, reply, callErr) }()
	apiConfig, cancelCall := modelCallConfig(ctx, apiConfig)
	defer cancelCall()
	body, err := volcEngineBody(name, messages, config, false)
	if err != nil {
		return nil, err
	}
	resp, err := v.request(http.MethodPost, v.URLSuffix.Chat, apiConfig, body)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if config != nil && config.Tools != nil {
		return decodeBoundToolResponse(resp.Body, apiConfig)
	}
	reply, err = decodeLegacyChatResponse(resp.Body)
	if ctxErr := requestContext(apiConfig).Err(); ctxErr != nil {
		return nil, ctxErr
	}
	return reply, err
}

func (v *VolcEngine) ChatStreamlyWithSender(ctx context.Context, name string, messages []Message, apiConfig *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage, sender func(*string, *string) error) error {
	apiConfig = apiConfig.withContext(ctx)

	results := resetToolStream(config, modelUsage)
	apiConfig, cancelCall := modelStreamConfig(ctx, apiConfig)
	defer cancelCall()
	if sender == nil {
		return fmt.Errorf("stream sender is required")
	}
	body, err := volcEngineBody(name, messages, config, true)
	if err != nil {
		return err
	}
	resp, err := v.request(http.MethodPost, v.URLSuffix.Chat, apiConfig, body)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	decoder := legacyChatDecoder{fragmentedIDs: true}
	return decoder.stream(resp.Body, apiConfig, config == nil || config.Tools == nil, sender, results, modelUsage)
}

// Missing modalities are allowed on legacy ID-only inventories. Explicit nulls
// and non-string members must not silently become a chat capability.
type volcEngineStrings []string

func (values *volcEngineStrings) UnmarshalJSON(data []byte) error {
	var items []*string
	if err := json.Unmarshal(data, &items); err != nil || items == nil {
		return fmt.Errorf("invalid model attributes")
	}
	*values = make([]string, len(items))
	for i, item := range items {
		if item == nil {
			return fmt.Errorf("invalid model attribute")
		}
		(*values)[i] = *item
	}
	return nil
}

type volcEngineModel struct {
	ModelListItem
	Domain     string            `json:"domain"`
	Status     string            `json:"status"`
	Tasks      volcEngineStrings `json:"task_type"`
	Modalities struct {
		Input  volcEngineStrings `json:"input_modalities"`
		Output volcEngineStrings `json:"output_modalities"`
	} `json:"modalities"`
	Features struct {
		Tools struct {
			FunctionCalling *bool `json:"function_calling"`
		} `json:"tools"`
	} `json:"features"`
}

func (m volcEngineModel) modelTypes(fallback []string) []string {
	if m.Domain == "Embedding" || slices.Contains(m.Tasks, "TextEmbedding") || slices.Contains(m.Tasks, "ImageEmbedding") {
		return []string{"embedding"}
	}
	var types []string
	add := func(kind string) {
		if !slices.Contains(types, kind) {
			types = append(types, kind)
		}
	}
	for _, out := range m.Modalities.Output {
		switch out {
		case "text":
			add("chat")
		case "embedding", "embeddings":
			add("embedding")
		case "audio":
			add("tts")
		}
	}
	if slices.Contains(types, "chat") {
		for _, in := range m.Modalities.Input {
			switch in {
			case "image":
				add("image2text")
			case "audio":
				add("speech2text")
			}
		}
	}
	if len(types) > 0 {
		return types
	}
	if len(fallback) > 0 {
		return fallback
	}
	if len(m.Modalities.Output) > 0 {
		return nil
	}
	return []string{"chat"}
}

func (v *VolcEngine) ListModels(ctx context.Context, config *APIConfig) ([]ListModelResponse, error) {
	local, cancel := modelCallConfig(ctx, config)
	defer cancel()
	suffix := strings.Trim(strings.TrimSpace(v.URLSuffix.Models), "/")
	resp, err := v.request(http.MethodGet, suffix, local, nil)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var inventory struct {
		Models   []volcEngineModel `json:"data"`
		Error    json.RawMessage   `json:"error"`
		Code     json.RawMessage   `json:"code"`
		HasMore  json.RawMessage   `json:"has_more"`
		Next     json.RawMessage   `json:"next"`
		NextPage json.RawMessage   `json:"next_page"`
		Total    json.RawMessage   `json:"total"`
	}
	err = decodeStrictModelJSON(resp.Body, &inventory)
	if ctxErr := requestContext(local).Err(); ctxErr != nil {
		return nil, ctxErr
	}
	if err != nil || inventory.Models == nil || len(inventory.Models) > 2000 || modelResponseHasError(inventory.Error) || validateModelResponseCode(inventory.Code) != nil {
		return nil, fmt.Errorf("volcengine: invalid model inventory")
	}
	// Ark returns a complete account inventory. Do not publish a partial page.
	if len(inventory.HasMore) > 0 && string(inventory.HasMore) != "false" || len(inventory.Total) > 0 && string(inventory.Total) != strconv.Itoa(len(inventory.Models)) {
		return nil, fmt.Errorf("volcengine: incomplete model inventory")
	}
	for _, next := range []json.RawMessage{inventory.Next, inventory.NextPage} {
		switch string(next) {
		case "", "null", `""`, "false", "0":
		default:
			return nil, fmt.Errorf("volcengine: incomplete model inventory")
		}
	}
	names := make([]string, 0, len(inventory.Models))
	byID := make(map[string]*volcEngineModel, len(inventory.Models))
	for i := range inventory.Models {
		model := &inventory.Models[i]
		id := model.ID
		if id == "" || strings.TrimSpace(id) != id || strings.IndexFunc(id, unicode.IsControl) >= 0 || byID[id] != nil {
			return nil, fmt.Errorf("volcengine: invalid or duplicate model ID")
		}
		byID[id] = model
		// Media generators are not callable through this Go chat driver.
		if model.Status == "Shutdown" || model.Domain == "ImageGeneration" || model.Domain == "VideoGeneration" || model.Domain == "3DGeneration" {
			continue
		}
		names = append(names, id)
	}
	// Keep Ark's exact callable ID, never a display label or an owner suffix.
	rows, err := ParseListModel(config, v.Name(), names, nil)
	if err != nil {
		return nil, err
	}
	result := rows[:0]
	for _, row := range rows {
		model := byID[row.Name]
		row.ModelTypes = model.modelTypes(row.ModelTypes)
		if len(row.ModelTypes) == 0 {
			continue
		}
		if support := model.Features.Tools.FunctionCalling; support != nil && row.Tools == nil {
			row.Tools = &ModelTools{Support: *support}
		}
		result = append(result, row)
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	return result, nil
}

func (v *VolcEngine) CheckConnection(ctx context.Context, config *APIConfig) error {
	local, cancel := modelCallConfig(ctx, config)
	defer cancel()
	resp, err := v.request(http.MethodGet, v.URLSuffix.Files, local, nil)
	if err != nil {
		return err
	}
	return resp.Body.Close()
}

func (v *VolcEngine) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	api = api.withContext(ctx)

	startUsage(modelUsage, "embedding")
	if len(texts) == 0 {
		return []EmbeddingData{}, nil
	}
	if name == nil || strings.TrimSpace(*name) == "" {
		return nil, fmt.Errorf("volcengine: embedding model name is required")
	}
	if config != nil && config.Dimension < 0 {
		return nil, fmt.Errorf("embedding dimension must be non-negative")
	}
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	var total common.ModelUsage
	completeUsage := modelUsage != nil
	vectors := make([][]float64, 0, len(texts))
	for _, text := range texts {
		body := map[string]any{
			"model":           *name,
			"encoding_format": "float",
			"input":           []map[string]string{{"type": "text", "text": text}},
		}
		if config != nil && config.Dimension > 0 {
			body["dimensions"] = config.Dimension
		}
		response, err := v.request(http.MethodPost, v.URLSuffix.Embedding, local, body)
		if err != nil {
			return nil, err
		}
		var result struct {
			wireUsage
			Data *struct {
				Embedding []*float64 `json:"embedding"`
			} `json:"data"`
			Error json.RawMessage `json:"error"`
		}
		decoder := json.NewDecoder(response.Body)
		err = decoder.Decode(&result)
		if err == nil {
			var trailing any
			if decoder.Decode(&trailing) != io.EOF {
				err = fmt.Errorf("trailing embedding response")
			}
		}
		response.Body.Close()
		if err != nil {
			return nil, fmt.Errorf("volcengine: decode embedding: %w", err)
		}
		if len(result.Error) > 0 && string(result.Error) != "null" {
			return nil, fmt.Errorf("volcengine: embedding provider error")
		}
		if result.Data == nil {
			return nil, fmt.Errorf("volcengine: missing embedding data")
		}
		vector := make([]float64, len(result.Data.Embedding))
		for i, value := range result.Data.Embedding {
			if value == nil {
				return nil, fmt.Errorf("volcengine: null embedding value")
			}
			vector[i] = *value
		}
		if config != nil && config.Dimension > 0 && len(vector) != config.Dimension {
			return nil, fmt.Errorf("embedding dimension does not match request")
		}
		if err := ValidateEmbeddings([][]float64{vector}, 1); err != nil {
			return nil, fmt.Errorf("volcengine: %w", err)
		}
		if len(vectors) > 0 && len(vector) != len(vectors[0]) {
			return nil, fmt.Errorf("volcengine: inconsistent embedding dimensions")
		}
		vectors = append(vectors, vector)
		if completeUsage {
			counts := extractUsageFromMap(result.Usage)
			completeUsage = counts != nil
			counts.addRound(&total)
			total.RequestID = safeRequestID(result.id(), api)
		}
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	if completeUsage {
		modelUsage.RequestID = total.RequestID
		(&TokenUsage{PromptTokens: total.InputTokens, CompletionTokens: total.OutputTokens, TotalTokens: total.TotalTokens}).report(modelUsage)
	}
	return embeddingData(vectors), nil
}
