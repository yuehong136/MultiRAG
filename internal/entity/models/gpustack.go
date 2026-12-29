package models

import (
	"context"
	"fmt"
	"maps"
	"strings"
	"time"

	"multirag/internal/common"
)

// GPUStackModel supports tenant-hosted chat, embeddings and discovery with an optional key.
type GPUStackModel struct{ *openAIChatDriver }

func NewGPUStackModel(urls map[string]string, suffix URLSuffix) *GPUStackModel {
	base := maps.Clone(urls)
	for region, endpoint := range base {
		base[region] = strings.TrimSuffix(strings.TrimRight(strings.TrimSpace(endpoint), "/"), "/v1")
	}
	d := newOpenAIChatDriver(base, suffix, "gpustack", gpuStackChatBody)
	d.parser = OpenAIParserConfig
	d.optionalAPIKey = true
	d.strictDiscovery, d.streamIdleTimeout = true, 60*time.Second
	d.strictStream = true
	d.httpClient.Transport = localModelTransport()
	return &GPUStackModel{d}
}

func gpuStackChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]any, error) {
	if err := validateStreamConfig(config, stream); err != nil {
		return nil, fmt.Errorf("gpustack: %w", err)
	}
	return openAIChatBody(name, messages, config, stream)
}

// Embed uses the catalog's v1-openai endpoint and preserves strict indexed batches.
func (g *GPUStackModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	api = api.withContext(ctx)

	return embedHTTPWithConfig(g.httpClient, g.BaseURL, g.URLSuffix.Embedding, name, texts, api, config, embeddingHTTPOptions{optionalAPIKey: true})
}

var _ ModelDriver = (*GPUStackModel)(nil)
