package models

import (
	"context"
	"fmt"

	"multirag/internal/common"
)

// BaichuanModel provides chat and strictly validated batched embeddings.
type BaichuanModel struct{ *openAIChatDriver }

func NewBaichuanModel(baseURL map[string]string, suffix URLSuffix) *BaichuanModel {
	d := newOpenAIChatDriver(baseURL, suffix, "BaiChuan", openAIChatBody)
	d.parser = OpenAIParserConfig
	d.waitForStreamEOF = true
	return &BaichuanModel{d}
}

func (b *BaichuanModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	api = api.withContext(ctx)

	return embedHTTPWithConfig(b.httpClient, b.BaseURL, b.URLSuffix.Embedding, name, texts, api, config, embeddingHTTPOptions{usage: modelUsage})
}

func (b *BaichuanModel) ListModels(ctx context.Context, api *APIConfig) ([]ListModelResponse, error) {
	return nil, fmt.Errorf("baichuan: model discovery is unsupported")
}

func (b *BaichuanModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	return fmt.Errorf("baichuan: connection checking is unsupported")
}

var _ ModelDriver = (*BaichuanModel)(nil)
