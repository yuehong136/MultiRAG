package models

import (
	"time"

	"multirag/internal/common"
)

// RAGconModel uses the OpenAI wire formats for chat, embeddings, transcription
// and speech. Its rerank endpoint accepts a flat list of strings.
type RAGconModel struct{ *OpenAIModel }

func NewRAGconModel(urls map[string]string, suffix URLSuffix) *RAGconModel {
	driver := NewOpenAIModel(urls, suffix)
	driver.provider = "RAGcon"
	driver.strictDiscovery = true
	driver.strictStream = true
	driver.streamIdleTimeout = time.Minute
	return &RAGconModel{driver}
}

func (r *RAGconModel) Rerank(name *string, query string, documents []string, api *APIConfig, config *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	return rerankHTTP(r.httpClient, r.BaseURL, r.URLSuffix.Rerank, name, query, documents, api, config, nil)
}
