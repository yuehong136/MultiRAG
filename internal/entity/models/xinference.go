package models

import (
	"context"
	"maps"
	"strings"

	"multirag/internal/common"
)

// XinferenceModel reuses the local OpenAI transport, optional authentication,
// reasoning fields, idle-bounded streams, embeddings and reranking.
type XinferenceModel struct{ *LocalAIModel }

func NewXinferenceModel(urls map[string]string, suffix URLSuffix) *XinferenceModel {
	base := maps.Clone(urls)
	for region, endpoint := range base {
		base[region] = strings.TrimSuffix(strings.TrimRight(strings.TrimSpace(endpoint), "/"), "/v1")
	}
	return &XinferenceModel{NewLocalAIModel(base, suffix)}
}

func (x *XinferenceModel) Name() string { return "Xinference" }

func xinferenceChatConfig(config *ChatConfig) *ChatConfig {
	if config == nil {
		return nil
	}
	local := *config
	local.Thinking, local.Effort = nil, nil
	return &local
}

func (x *XinferenceModel) ChatWithMessages(ctx context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage) (*ChatResponse, error) {
	return x.LocalAIModel.ChatWithMessages(ctx, name, messages, api, xinferenceChatConfig(config), modelUsage)
}

func (x *XinferenceModel) ChatStreamlyWithSender(ctx context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage, sender func(*string, *string) error) error {
	local := xinferenceChatConfig(config)
	result := resetToolStream(config, modelUsage)
	if err := x.LocalAIModel.ChatStreamlyWithSender(ctx, name, messages, api, local, modelUsage, sender); err != nil {
		return err
	}
	if result != nil {
		result.UsageResult, result.ToolCallsResult = local.UsageResult, local.ToolCallsResult
	}
	return nil
}

func (x *XinferenceModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	return x.LocalAIModel.Embed(ctx, name, texts, api, config, modelUsage)
}

func (x *XinferenceModel) Rerank(ctx context.Context, name *string, query string, texts []string, api *APIConfig, config *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	return x.LocalAIModel.Rerank(ctx, name, query, texts, api, config, modelUsage)
}

var _ ModelDriver = (*XinferenceModel)(nil)
