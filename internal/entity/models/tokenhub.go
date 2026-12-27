package models

import (
	"context"
	"strings"
	"time"

	"multirag/internal/common"
)

// TokenHubModel shares strict chat/discovery and indexed embedding validation.
type TokenHubModel struct{ *openAIChatDriver }

func NewTokenHubModel(urls map[string]string, suffix URLSuffix) *TokenHubModel {
	suffix.Models = strings.Trim(strings.TrimSpace(suffix.Models), "/")
	d := newGatewayChatDriver(urls, suffix, "tokenhub")
	d.buildBody = validatedHostedChatBody
	d.streamIdleTimeout = 60 * time.Second
	d.httpClient.CheckRedirect = rejectModelRedirect
	return &TokenHubModel{d}
}
func (t *TokenHubModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	api = api.withContext(ctx)

	return embedHTTPWithConfig(t.httpClient, t.BaseURL, t.URLSuffix.Embedding, name, texts, api, config, embeddingHTTPOptions{rejectNonzeroCode: true})
}

var _ ModelDriver = (*TokenHubModel)(nil)
