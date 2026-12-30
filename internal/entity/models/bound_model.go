package models

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strings"

	"multirag/internal/common"
	"multirag/internal/tokenizer"
)

// Bound models hold a request-scoped driver, resolved name and credentials.
// Retrieval and ChatSession use the same provider implementation as the API.
type EmbeddingModel struct {
	MaxTokens       int
	ModelDriver     ModelDriver
	ModelName       *string
	APIConfig       *APIConfig
	EmbeddingConfig *EmbeddingConfig
	MaxDimension    *int
	Dimensions      []int
}

func NewEmbeddingModel(driver ModelDriver, name *string, config *APIConfig) *EmbeddingModel {
	m := &EmbeddingModel{ModelDriver: driver, ModelName: name, APIConfig: config}
	if config != nil && config.ModelInfo != nil {
		m.MaxTokens = config.ModelInfo.MaxTokens
	}
	return m
}

// ValidateDimension checks catalog constraints before any provider request. Zero
// keeps the provider default; an unknown catalog declaration adds no restriction.
func (m *EmbeddingModel) ValidateDimension(config *EmbeddingConfig) error {
	if config == nil || config.Dimension == 0 {
		return nil
	}
	requested := config.Dimension
	if requested < 0 {
		return fmt.Errorf("embedding dimension must be non-negative")
	}
	if len(m.Dimensions) > 0 {
		for _, dimension := range m.Dimensions {
			if requested == dimension {
				return nil
			}
		}
		return fmt.Errorf("embedding dimension %d is not supported; supported dimensions: %v", requested, m.Dimensions)
	}
	if m.MaxDimension != nil && requested > *m.MaxDimension {
		return fmt.Errorf("embedding dimension %d exceeds max dimension %d", requested, *m.MaxDimension)
	}
	return nil
}

// embeddingInputs uses a token budget rather than bytes or runes. Inputs
// may be shared by several embedders, so only write to a private slice.
func embeddingInputs(ctx context.Context, texts []string, budget int, fillBlank bool) ([]string, error) {
	result := texts
	copied := false
	for i, text := range texts {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		value := text
		if fillBlank && strings.TrimSpace(text) == "" {
			value = " "
		} else if budget > 0 && len(text) > budget {
			value = tokenizer.TrimContentToTokenLimit(text, budget)
			if value == "" {
				return nil, fmt.Errorf("embedding input %d: token limit cannot fit the first character", i)
			}
		}
		if value != text {
			if !copied {
				result = slices.Clone(texts)
				copied = true
			}
			result[i] = value
		}
	}
	return result, nil
}

func (m *EmbeddingModel) Embed(ctx context.Context, texts []string) ([]EmbeddingData, error) {
	if err := m.ValidateDimension(m.EmbeddingConfig); err != nil {
		return nil, err
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	limit := m.MaxTokens
	if limit <= 0 {
		limit = 8192
	}
	// Reserve five percent while leaving at least one token for tiny models.
	budget := max(1, int(float64(limit)*0.95))
	inputs, err := embeddingInputs(ctx, texts, budget, false)
	if err != nil {
		return nil, err
	}
	data, err := m.ModelDriver.Embed(ctx, m.ModelName, inputs, m.APIConfig, m.EmbeddingConfig, nil)
	if err != nil {
		return nil, err
	}
	vectors, err := EmbeddingVectors(data, len(texts))
	if err != nil {
		return nil, err
	}
	if m.EmbeddingConfig != nil {
		for _, vector := range vectors {
			if m.EmbeddingConfig.Dimension > 0 && len(vector) != m.EmbeddingConfig.Dimension {
				return nil, fmt.Errorf("embedding dimension does not match request")
			}
		}
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	ordered := make([]EmbeddingData, len(data))
	for _, item := range data {
		ordered[item.Index] = item
	}
	return ordered, nil
}

type RerankModel struct {
	ModelDriver ModelDriver
	ModelName   *string
	APIConfig   *APIConfig
}

func NewRerankModel(driver ModelDriver, name *string, config *APIConfig) *RerankModel {
	return &RerankModel{driver, name, config}
}
func (m *RerankModel) Rerank(ctx context.Context, query string, texts []string) ([]float64, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	response, err := m.ModelDriver.Rerank(ctx, m.ModelName, query, texts, m.APIConfig, nil, nil)
	if err != nil {
		return nil, err
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if err := ValidateRerankResponse(response, len(texts), nil); err != nil {
		return nil, err
	}
	scores := make([]float64, len(texts))
	for _, result := range response.Data {
		scores[result.Index] = result.RelevanceScore
	}
	return scores, nil
}

type ChatModel struct {
	ToolConfig  *ToolConfig
	ModelDriver ModelDriver
	ModelName   *string
	APIConfig   *APIConfig
	ModelConfig ChatConfig
}

func NewChatModel(driver ModelDriver, name *string, config *APIConfig) *ChatModel {
	return &ChatModel{ModelDriver: driver, ModelName: name, APIConfig: config}
}

// LimitOutput bounds a request-local copy. A context window is never an output default.
func (c *ChatConfig) LimitOutput() {
	if c.MaxOutput > 0 && (c.MaxTokens == nil || *c.MaxTokens > c.MaxOutput) {
		limit := c.MaxOutput
		c.MaxTokens = &limit
	}
}

func chatGenerationConfig(values map[string]interface{}, defaults ChatConfig, driver ModelDriver) (*ChatConfig, error) {
	// Map the established ChatSession keys to the driver's typed configuration.
	data, err := json.Marshal(values)
	if err != nil {
		return nil, err
	}
	var parsed struct {
		FrequencyPenalty *float64  `json:"frequency_penalty"`
		PresencePenalty  *float64  `json:"presence_penalty"`
		Vision           *bool     `json:"vision"`
		Stream           *bool     `json:"stream"`
		Thinking         *bool     `json:"thinking"`
		MaxTokens        *int      `json:"max_tokens"`
		Temperature      *float64  `json:"temperature"`
		TopP             *float64  `json:"top_p"`
		DoSample         *bool     `json:"do_sample"`
		Stop             *[]string `json:"stop"`
		Effort           *string   `json:"reasoning_effort"`
		EffortAlias      *string   `json:"effort"`
		Verbosity        *string   `json:"verbosity"`
	}
	if err := json.Unmarshal(data, &parsed); err != nil {
		return nil, fmt.Errorf("invalid generation config: %w", err)
	}
	result := defaults
	result.UsageResult = nil
	if parsed.FrequencyPenalty != nil {
		result.FrequencyPenalty = parsed.FrequencyPenalty
	}
	if parsed.PresencePenalty != nil {
		result.PresencePenalty = parsed.PresencePenalty
	}
	if parsed.Vision != nil {
		result.Vision = parsed.Vision
	}
	if parsed.Stream != nil {
		result.Stream = parsed.Stream
	}
	if parsed.Thinking != nil {
		result.Thinking = parsed.Thinking
	}
	if parsed.MaxTokens != nil {
		result.MaxTokens = parsed.MaxTokens
	}
	result.LimitOutput()
	if parsed.Temperature != nil {
		result.Temperature = parsed.Temperature
	}
	if parsed.TopP != nil {
		result.TopP = parsed.TopP
	}
	if parsed.DoSample != nil {
		result.DoSample = parsed.DoSample
	}
	if parsed.Stop != nil {
		result.Stop = parsed.Stop
	}
	if parsed.Effort != nil {
		result.Effort = parsed.Effort
	} else if parsed.EffortAlias != nil {
		result.Effort = parsed.EffortAlias
	}
	if parsed.Verbosity != nil {
		result.Verbosity = parsed.Verbosity
	}
	if result.Thinking != nil && !*result.Thinking {
		if _, openRouter := driver.(*OpenRouterModel); !openRouter {
			result.Effort = nil
		}
		result.Verbosity = nil
	}

	return &result, nil
}

func (m *ChatModel) Chat(ctx context.Context, system string, history []map[string]string, values map[string]interface{}) (string, error) {
	response, err := m.ChatWithMessages(ctx, chatHistory(system, history), values, nil)
	if err != nil {
		return "", err
	}
	return *response.Answer, nil
}

func (m *ChatModel) ChatWithMessages(ctx context.Context, messages []Message, values map[string]interface{}, modelUsage *common.ModelUsage) (response *ChatResponse, callErr error) {
	defer func() {
		if callErr != nil {
			modelUsage.Finish(callErr)
		}
	}()
	if err := ValidateMessages(messages); err != nil {
		return nil, err
	}
	config, err := chatGenerationConfig(values, m.ModelConfig, m.ModelDriver)
	if err != nil {
		return nil, err
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if m.ToolConfig != nil {
		config.toolUsage = modelUsage
		answer, _, err := m.ChatWithTools(ctx, "", messages, config)
		if err != nil {
			return nil, err
		}
		return &ChatResponse{Answer: &answer}, nil
	}
	response, err = m.ModelDriver.ChatWithMessages(ctx, *m.ModelName, messages, m.APIConfig, config, modelUsage)
	if err != nil {
		return nil, err
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if err := ValidateChatResponse(response); err != nil {
		return nil, err
	}
	if response.Usage != nil {
		response.Usage.report(modelUsage)
	}
	recordUsageFromResponse(ctx, response.Usage, 0)
	return response, nil
}

func chatHistory(system string, history []map[string]string) []Message {
	messages := make([]Message, 0, len(history)+1)
	if system != "" {
		messages = append(messages, Message{Role: "system", Content: system})
	}
	for _, item := range history {
		if item["role"] != "" && item["content"] != "" {
			messages = append(messages, Message{Role: item["role"], Content: item["content"]})
		}
	}
	return messages
}

func (m *ChatModel) ChatStreamlyWithSender(ctx context.Context, messages []Message, values map[string]interface{}, modelUsage *common.ModelUsage, sender func(*string, *string) error) (callErr error) {
	defer func() {
		if callErr != nil {
			modelUsage.Finish(callErr)
		}
	}()
	if err := ValidateMessages(messages); err != nil {
		return err
	}
	config, err := chatGenerationConfig(values, m.ModelConfig, m.ModelDriver)
	if err != nil {
		return err
	}
	if sender == nil {
		return fmt.Errorf("chat sender is required")
	}
	completed, receivedAnswer := false, false
	guardedSender := func(content, reasoning *string) error {
		if err := ctx.Err(); err != nil {
			return err
		}
		if completed {
			return fmt.Errorf("chat stream continued after completion")
		}
		if content != nil && *content == "[DONE]" {
			if !receivedAnswer {
				return fmt.Errorf("chat stream returned no text answer")
			}
			completed = true
			return nil
		}
		if content != nil && *content != "" {
			receivedAnswer = true
		}
		return sender(content, reasoning)
	}
	if m.ToolConfig != nil {
		config.toolUsage = modelUsage
		_, err = m.ChatStreamlyWithTools(ctx, "", messages, config, guardedSender)
		if err == nil && !completed {
			done := "[DONE]"
			err = guardedSender(&done, nil)
		}
	} else {
		// Opt into usage collection on this request's copy, never on ModelConfig.
		config.collectUsage = true
		err = m.ModelDriver.ChatStreamlyWithSender(ctx, *m.ModelName, messages, m.APIConfig, config, modelUsage, guardedSender)
	}
	if err != nil {
		return err
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	if !completed {
		return fmt.Errorf("chat stream ended before completion")
	}
	done := "[DONE]"
	if err := sender(&done, nil); err != nil {
		return err
	}
	if m.ToolConfig == nil {
		if config.UsageResult != nil {
			config.UsageResult.report(modelUsage)
		}
		recordUsageFromResponse(ctx, config.UsageResult, 0)
	}
	return nil
}

func (cm *ChatModel) BindTools(session ToolCallSession, tools interface{}) {
	// Serialize tools to JSON if it's a list/map.
	toolsJSON := ""
	switch v := tools.(type) {
	case string:
		toolsJSON = v
	case []byte:
		toolsJSON = string(v)
	default:
		if b, err := json.Marshal(tools); err == nil {
			toolsJSON = string(b)
		}
	}
	cm.ToolConfig = &ToolConfig{
		Tools:           toolsJSON,
		MaxRounds:       defaultMaxRounds,
		MaxRetries:      defaultMaxRetries,
		ToolCallSession: session,
	}
}
