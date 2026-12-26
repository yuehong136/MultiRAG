package models

import "multirag/internal/common"

// Rerank uses vLLM's flat-document Jina/Cohere contract, including keyless local instances.
func (v *VLLMModel) Rerank(name *string, query string, documents []string, api *APIConfig, config *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	return rerankHTTP(v.httpClient, v.BaseURL, v.URLSuffix.Rerank, name, query, documents, api, config, nil, rerankHTTPOptions{optionalAPIKey: true})
}
