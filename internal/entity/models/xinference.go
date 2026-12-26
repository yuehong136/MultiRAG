package models

import (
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

func (x *XinferenceModel) ChatWithMessages(name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage) (*ChatResponse, error) {
	return x.LocalAIModel.ChatWithMessages(name, messages, api, xinferenceChatConfig(config), modelUsage)
}

func (x *XinferenceModel) ChatStreamlyWithSender(name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage, sender func(*string, *string) error) error {
	return x.LocalAIModel.ChatStreamlyWithSender(name, messages, api, xinferenceChatConfig(config), modelUsage, sender)
}

func (x *XinferenceModel) Embed(name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	return x.LocalAIModel.Embed(name, texts, api, config, modelUsage)
}

func (x *XinferenceModel) Rerank(name *string, query string, texts []string, api *APIConfig, config *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	return x.LocalAIModel.Rerank(name, query, texts, api, config, modelUsage)
}

var _ ModelDriver = (*XinferenceModel)(nil)
