// Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
// Licensed under the Apache License, Version 2.0.
package models

import (
	"context"
	"fmt"
	"maps"
	"net/http"

	"multirag/internal/common"
)

// VoyageModel supports embeddings and reranking. Discovery, connection probes,
// chat and media stay unavailable; no implicit request consumes tenant quota.
type VoyageModel struct {
	*DummyModel
	httpClient *http.Client
}

func NewVoyageModel(urls map[string]string, suffix URLSuffix) *VoyageModel {
	return &VoyageModel{DummyModel: NewDummyModel(maps.Clone(urls), suffix), httpClient: &http.Client{Transport: hostedModelTransport(), CheckRedirect: rejectModelRedirect}}
}
func (v *VoyageModel) Name() string { return "Voyage AI" }
func (v *VoyageModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	api = api.withContext(ctx)

	return embedHTTPWithConfig(v.httpClient, v.BaseURL, v.URLSuffix.Embedding, name, texts, api, config, embeddingHTTPOptions{dimensionField: "output_dimension"})
}
func (v *VoyageModel) Rerank(ctx context.Context, name *string, query string, texts []string, api *APIConfig, config *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	api = api.withContext(ctx)

	return rerankHTTP(v.httpClient, v.BaseURL, v.URLSuffix.Rerank, name, query, texts, api, config, map[string]any{"return_documents": nil}, rerankHTTPOptions{topField: "top_k", resultField: "data"})
}
func (v *VoyageModel) ListModels(ctx context.Context, api *APIConfig) ([]ListModelResponse, error) {
	return nil, fmt.Errorf("%w: Voyage AI discovery", ErrUnsupportedCapability)
}
func (v *VoyageModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	return fmt.Errorf("%w: Voyage AI connection probe", ErrUnsupportedCapability)
}
func (v *VoyageModel) Balance(ctx context.Context, api *APIConfig) (map[string]interface{}, error) {
	return nil, fmt.Errorf("%w: Voyage AI balance", ErrUnsupportedCapability)
}

var _ ModelDriver = (*VoyageModel)(nil)
