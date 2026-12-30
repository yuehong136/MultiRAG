package models

import (
	"context"
	"encoding/json"

	"multirag/internal/common"
)

// Message carries text or OpenAI-style text/image_url content parts.
type Message struct {
	ToolCallID       string                   `json:"tool_call_id,omitempty"`
	ToolCalls        []map[string]interface{} `json:"tool_calls,omitempty"`
	Role             string                   `json:"role"`
	Content          any                      `json:"content"`
	ReasoningContent *string                  `json:"reasoning_content,omitempty"`
}

// EmbeddingModel interface for embedding models
type ModelDriver interface {
	Name() string

	// ChatWithMessages sends multiple role-tagged messages and returns a response.
	ChatWithMessages(ctx context.Context, modelName string, messages []Message, apiConfig *APIConfig, modelConfig *ChatConfig, modelUsage *common.ModelUsage) (*ChatResponse, error)
	// ChatStreamlyWithSender preserves roles and request cancellation while streaming.
	ChatStreamlyWithSender(ctx context.Context, modelName string, messages []Message, apiConfig *APIConfig, modelConfig *ChatConfig, modelUsage *common.ModelUsage, sender func(*string, *string) error) error
	// Embed returns indexed embeddings for a list of texts with the selected configuration.
	Embed(ctx context.Context, modelName *string, texts []string, apiConfig *APIConfig, embeddingConfig *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error)
	Rerank(ctx context.Context, modelName *string, query string, texts []string, apiConfig *APIConfig, rerankConfig *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error)
	// ListModels lists models supported by the configured provider instance.
	ListModels(ctx context.Context, apiConfig *APIConfig) ([]ListModelResponse, error)

	Balance(ctx context.Context, apiConfig *APIConfig) (map[string]interface{}, error)

	CheckConnection(ctx context.Context, apiConfig *APIConfig) error
}

// ModelListItem is the common provider wire format. A catalog alias or
// ownership suffix affects lookup only where a driver explicitly supports it.
type ModelListItem struct {
	ID      string `json:"id"`
	Object  string `json:"object"`
	OwnedBy string `json:"owned_by"`
}

type ModelList struct {
	Object string          `json:"object"`
	Models []ModelListItem `json:"data"`
	Error  json.RawMessage `json:"error,omitempty"`
}

type ListModelResponse struct {
	Name         string         `json:"name"`
	MaxTokens    *int           `json:"max_tokens"`
	MaxOutput    *int           `json:"max_output,omitempty"`
	ModelTypes   []string       `json:"model_types"`
	Thinking     *ModelThinking `json:"thinking"`
	Tools        *ModelTools    `json:"tools,omitempty"`
	MaxDimension *int           `json:"max_dimension"`
	Dimensions   []int          `json:"dimensions"`
}

// TokenUsage belongs to one response. Never reuse it between requests.
type TokenUsage struct {
	PromptTokens     int `json:"prompt_tokens" mapstructure:"prompt_tokens"`
	CompletionTokens int `json:"completion_tokens" mapstructure:"completion_tokens"`
	TotalTokens      int `json:"total_tokens" mapstructure:"total_tokens"`
}

type ChatResponse struct {
	requestID        string
	Usage            *TokenUsage              `json:"usage,omitempty"`
	ToolCalls        []map[string]interface{} `json:"tool_calls,omitempty"`
	Answer           *string                  `json:"answer"`
	ReasoningContent *string                  `json:"reasoning_content"`
}

// URLSuffix represents the URL suffixes for different API endpoints
type URLSuffix struct {
	TTS           string `json:"tts"`
	ASR           string `json:"asr"`
	OCR           string `json:"ocr"`
	Chat          string `json:"chat"`
	AsyncChat     string `json:"async_chat"`
	AsyncResult   string `json:"async_result"`
	Embedding     string `json:"embedding"`
	Rerank        string `json:"rerank"`
	Models        string `json:"models"`
	Balance       string `json:"balance"`
	Files         string `json:"files"`
	Status        string `json:"status"`
	DocumentParse string `json:"doc_parse"`
	Tasks         string `json:"tasks"`
	Task          string `json:"task"`
}

type ChatConfig struct {
	UsageResult      *TokenUsage `json:"-"`
	collectUsage     bool
	toolUsage        *common.ModelUsage
	Tools            any
	ToolChoice       *string
	ToolCallsResult  *[]map[string]interface{} `json:"-"`
	FrequencyPenalty *float64
	PresencePenalty  *float64
	Vision           *bool
	Stream           *bool
	Thinking         *bool
	MaxTokens        *int // Requested generation budget, not the model context.
	ContextLength    int  `json:"-"`
	MaxOutput        int  `json:"-"`
	Temperature      *float64
	TopP             *float64
	DoSample         *bool
	Stop             *[]string
	ModelClass       *string // Model family for provider behavior, not a capability such as chat.
	Effort           *string
	Verbosity        *string
}

type APIConfig struct {
	// Context is the bounded operation scope passed to transport helpers.
	// ModelDriver methods always take their parent from the explicit context.
	Context context.Context
	// Catalog supplies request-scoped metadata for model discovery.
	Catalog *ProviderManager `json:"-"`
	// ModelID selects an authorized numeric tenant_llm binding in the service.
	ModelID           *int64 `json:"-"`
	RegisteredModelID string `json:"-"`
	// These identifiers come from the authorized binding, never request fields.
	TenantID     string `json:"-"`
	InstanceID   string `json:"-"`
	ProviderName string `json:"-"`
	ModelInfo    *Model `json:"-"`
	// ModelName is populated by service resolution, never by a provider response.
	ModelName string `json:"-"`
	APIKey    *string
	Region    *string
}

// EmbeddingConfig distinguishes retrieval queries from stored documents.
type EmbeddingConfig struct {
	Query          bool
	Dimension      int
	EncodingFormat string
}
type RerankConfig struct{ TopN int }

// EmbeddingData identifies a vector by its global input index.
type EmbeddingData struct {
	TokenCount int       `json:"token_count,omitempty"`
	Index      int       `json:"index"`
	Embedding  []float64 `json:"embedding"`
}
type RerankResult struct {
	Index          int     `json:"index"`
	RelevanceScore float64 `json:"relevance_score"`
}
type RerankResponse struct {
	Data []RerankResult `json:"data"`
}

// IsRegisteredModelID recognizes the ID format used by tenant model registrations.
func IsRegisteredModelID(id string) bool {
	if len(id) != 32 {
		return false
	}
	for _, char := range id {
		if !(char >= '0' && char <= '9' || char >= 'a' && char <= 'f') {
			return false
		}
	}
	return true
}

type ToolCallSession interface {
	ToolCall(name string, arguments map[string]interface{}) (string, error)
}
type ToolConfig struct {
	Tools           string          // JSON-encoded tools list
	MaxRounds       int             // max tool-calling rounds (default: 5)
	MaxRetries      int             // max retries on failure (default: 3)
	ToolCallSession ToolCallSession // session that executes tool calls
}

// withContext scopes helper calls without mutating credentials shared by concurrent requests.
func (a *APIConfig) withContext(ctx context.Context) *APIConfig {
	if a == nil {
		return nil
	}
	copy := *a
	copy.Context = ctx
	return &copy
}
