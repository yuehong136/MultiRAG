package models

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"net/http"
	"strings"

	"multirag/internal/common"
	"multirag/internal/tokenizer"
)

// OpenRouterModel uses the shared chat transport and OpenRouter reasoning fields.
type OpenRouterModel struct{ *openAIChatDriver }

func NewOpenRouterModel(baseURL map[string]string, suffix URLSuffix) *OpenRouterModel {
	driver := newOpenAIChatDriver(baseURL, suffix, "openrouter", openRouterChatBody)
	driver.openRouterReasoning = true
	return &OpenRouterModel{driver}
}

func openRouterChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]interface{}, error) {
	body, err := openAIChatBody(name, messages, config, stream)
	if err != nil {
		return nil, err
	}
	if stream {
		body["stream_options"] = map[string]bool{"include_usage": true}
	}
	delete(body, "reasoning_effort")
	history := make([]map[string]any, len(messages))
	for i, message := range messages {
		history[i] = map[string]any{"role": message.Role, "content": message.Content}
		if len(message.ToolCalls) > 0 {
			history[i]["tool_calls"] = message.ToolCalls
		}
		if message.ToolCallID != "" {
			history[i]["tool_call_id"] = message.ToolCallID
		}
		if message.ReasoningContent != nil {
			history[i]["reasoning"] = *message.ReasoningContent
		}
	}
	body["messages"] = history
	if config != nil {
		if config.Thinking != nil {
			body["reasoning"] = map[string]any{"enabled": *config.Thinking}
		}
		if config.Effort != nil && *config.Effort != "" && *config.Effort != "default" {
			body["reasoning"] = map[string]any{"effort": *config.Effort}
		}
	}
	return body, nil
}

// Match the raw token and structured credentials saved by the settings UI.
// A malformed envelope must never become a bearer token.
func openRouterEmbeddingCredentials(raw string) (string, []string, error) {
	invalid := fmt.Errorf("invalid OpenRouter credential")
	key := raw
	var providers []string
	if strings.HasPrefix(raw, "{") {
		var payload map[string]any
		if decodeStrictModelJSON(strings.NewReader(raw), &payload) != nil {
			return "", nil, invalid
		}
		key, _ = payload["api_key"].(string)
		for field, value := range payload {
			switch field {
			case "api_key":
			case "is_tools":
				if _, ok := value.(bool); !ok {
					return "", nil, invalid
				}
			case "provider_order":
				switch order := value.(type) {
				case string:
					providers = strings.Split(order, ",")
				case []any:
					for _, item := range order {
						name, ok := item.(string)
						if !ok {
							return "", nil, invalid
						}
						providers = append(providers, name)
					}
				default:
					return "", nil, invalid
				}
			default:
				return "", nil, invalid
			}
		}
	} else if json.Valid([]byte(raw)) || strings.HasPrefix(raw, "[") || strings.HasPrefix(raw, `"`) || raw == "NaN" || raw == "Infinity" || raw == "-Infinity" {
		return "", nil, invalid
	}
	if key == "" || strings.IndexFunc(key, func(r rune) bool { return r < 33 || r > 126 }) >= 0 {
		return "", nil, invalid
	}
	order := providers[:0]
	for _, name := range providers {
		if name = strings.TrimSpace(name); name != "" {
			order = append(order, name)
		}
	}
	return key, order, nil
}

func (o *OpenRouterModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	api = api.withContext(ctx)

	startUsage(modelUsage, "embedding")
	if len(texts) == 0 {
		return []EmbeddingData{}, nil
	}
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	if err := local.Context.Err(); err != nil {
		return nil, err
	}
	if local.APIKey == nil {
		return nil, fmt.Errorf("embedding API key is required")
	}
	key, order, err := openRouterEmbeddingCredentials(*local.APIKey)
	if err != nil {
		return nil, err
	}
	local.APIKey = &key
	params := map[string]any{"encoding_format": "float", "drop_params": true}
	if len(order) > 0 {
		params["provider"] = map[string]any{"order": order, "allow_fallbacks": false}
	}
	inputs := make([]string, len(texts))
	for i, text := range texts {
		if err := local.Context.Err(); err != nil {
			return nil, err
		}
		if len(text) > 8191 {
			text = tokenizer.TrimContentToTokenLimit(text, 8191)
		}
		inputs[i] = text
	}
	options := embeddingHTTPOptions{parameters: params, batchSize: 16, usage: modelUsage}
	return embedHTTPWithConfig(o.httpClient, o.BaseURL, o.URLSuffix.Embedding, name, inputs, local, config, options)
}

func (o *OpenRouterModel) Rerank(ctx context.Context, name *string, query string, texts []string, api *APIConfig, rerankConfig *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	api = api.withContext(ctx)

	return rerankHTTP(o.httpClient, o.BaseURL, o.URLSuffix.Rerank, name, query, texts, api, rerankConfig, map[string]any{"return_documents": nil}, rerankHTTPOptions{usage: modelUsage})
}

func (o *OpenRouterModel) Balance(ctx context.Context, api *APIConfig) (map[string]interface{}, error) {
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	response, err := o.request(http.MethodGet, o.URLSuffix.Balance, local, nil)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	var result struct {
		Data *struct {
			Credits *float64 `json:"total_credits"`
			Usage   *float64 `json:"total_usage"`
		} `json:"data"`
		Error json.RawMessage `json:"error"`
	}
	if err := json.NewDecoder(response.Body).Decode(&result); err != nil {
		return nil, fmt.Errorf("openrouter: decode credits: %w", err)
	}
	if len(result.Error) > 0 && string(result.Error) != "null" {
		return nil, fmt.Errorf("openrouter: credits provider error")
	}
	if result.Data == nil || result.Data.Credits == nil || result.Data.Usage == nil {
		return nil, fmt.Errorf("openrouter: credits response is missing required values")
	}
	credits, usage := *result.Data.Credits, *result.Data.Usage
	balance := credits - usage
	if math.IsNaN(credits) || math.IsInf(credits, 0) || math.IsNaN(usage) || math.IsInf(usage, 0) || math.IsNaN(balance) || math.IsInf(balance, 0) {
		return nil, fmt.Errorf("openrouter: invalid credits values")
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	return map[string]interface{}{"total_credits": credits, "total_usage": usage, "balance": balance, "currency": "USD"}, nil
}

func (o *OpenRouterModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	api = api.withContext(ctx)

	_, err := o.Balance(ctx, api)
	return err
}

var _ ModelDriver = (*OpenRouterModel)(nil)
