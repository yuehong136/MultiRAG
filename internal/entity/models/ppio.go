package models

import (
	"context"
	"multirag/internal/common"
)

// PPIOModel serves chat, vectors, reranking and discovery on the same instance.
type PPIOModel struct{ *openAIChatDriver }

func NewPPIOModel(urls map[string]string, suffix URLSuffix) *PPIOModel {
	d := newGatewayChatDriver(urls, suffix, "ppio")
	d.buildBody = ppioChatBody
	return &PPIOModel{d}
}

func ppioChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]any, error) {
	body, err := gatewayChatBody(name, messages, config, stream)
	if err != nil {
		return nil, err
	}
	if stream {
		body["stream_options"] = map[string]bool{"include_usage": true}
	}
	return body, nil
}

func (p *PPIOModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, usage *common.ModelUsage) ([]EmbeddingData, error) {
	format := "float"
	if config != nil && config.EncodingFormat != "" {
		format = config.EncodingFormat
	}
	return embedHTTPWithConfig(p.httpClient, p.BaseURL, p.URLSuffix.Embedding, name, texts, api.withContext(ctx), config, embeddingHTTPOptions{
		usage: usage, parameters: map[string]any{"encoding_format": format},
	})
}

func (p *PPIOModel) Rerank(ctx context.Context, name *string, query string, texts []string, api *APIConfig, config *RerankConfig, usage *common.ModelUsage) (*RerankResponse, error) {
	return rerankHTTP(p.httpClient, p.BaseURL, p.URLSuffix.Rerank, name, query, texts, api.withContext(ctx), config, map[string]any{"return_documents": nil}, rerankHTTPOptions{usage: usage})
}

var _ ModelDriver = (*PPIOModel)(nil)
