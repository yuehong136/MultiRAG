//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package service

import (
	"encoding/json"
	"errors"
)

var ErrDatasetAccessDenied = errors.New("dataset is not accessible")

// AutoMetadataField mirrors the REST dataset auto metadata field schema.
type AutoMetadataField struct {
	Name           string      `json:"name"`
	Type           string      `json:"type"`
	Description    *string     `json:"description,omitempty"`
	Examples       interface{} `json:"examples,omitempty"`
	RestrictValues bool        `json:"restrict_values,omitempty"`
}

// AutoMetadataConfig mirrors the REST dataset auto metadata schema.
type AutoMetadataConfig struct {
	Enabled *bool               `json:"enabled,omitempty"`
	Fields  []AutoMetadataField `json:"fields,omitempty"`
}

// CreateDatasetRequest represents the request for creating a dataset.
type CreateDatasetRequest struct {
	Name               string                 `json:"name" binding:"required"`
	Avatar             *string                `json:"avatar,omitempty"`
	Description        *string                `json:"description,omitempty"`
	EmbeddingModel     *string                `json:"embedding_model,omitempty"`
	Permission         *string                `json:"permission,omitempty"`
	ParserID           *string                `json:"parser_id,omitempty"`
	ParseType          *int                   `json:"parse_type,omitempty"`
	PipelineID         *string                `json:"pipeline_id,omitempty"`
	ParserConfig       map[string]interface{} `json:"parser_config,omitempty"`
	AutoMetadataConfig *AutoMetadataConfig    `json:"auto_metadata_config,omitempty"`
	Ext                map[string]interface{} `json:"ext,omitempty"`
}

type DatasetConnectorRequest struct {
	ID        string `json:"id"`
	AutoParse string `json:"auto_parse,omitempty"`
}

type UpdateDatasetRequest struct {
	SimilarityThreshold    *float64                   `json:"similarity_threshold,omitempty"`
	VectorSimilarityWeight *float64                   `json:"vector_similarity_weight,omitempty"`
	Name                   *string                    `json:"name,omitempty"`
	Avatar                 *string                    `json:"avatar,omitempty"`
	Description            *string                    `json:"description,omitempty"`
	Language               *string                    `json:"language,omitempty"`
	Connectors             *[]DatasetConnectorRequest `json:"connectors,omitempty"`
	EmbdID                 *string                    `json:"embd_id,omitempty"`
	EmbeddingModel         *string                    `json:"embedding_model,omitempty"`
	Permission             *string                    `json:"permission,omitempty"`
	ParserID               *string                    `json:"parser_id,omitempty"`
	ParseType              *int                       `json:"parse_type,omitempty"`
	Pagerank               *int64                     `json:"pagerank,omitempty"`
	ParserConfig           map[string]interface{}     `json:"parser_config,omitempty"`
	// Both null and an empty object are intentional no-ops on a partial update.
	ParserConfigProvided bool                   `json:"-"`
	PipelineID           *string                `json:"pipeline_id,omitempty"`
	AutoMetadataConfig   *AutoMetadataConfig    `json:"auto_metadata_config,omitempty"`
	Ext                  map[string]interface{} `json:"ext,omitempty"`
}

type CheckEmbeddingRequest struct {
	EmbeddingID string `json:"embd_id" binding:"required"`
	CheckNum    *int   `json:"check_num,omitempty"`
}

type EmbeddingCheckSummary struct {
	KBID      string  `json:"kb_id"`
	Model     string  `json:"model"`
	Sampled   int     `json:"sampled"`
	Valid     int     `json:"valid"`
	AvgCosSim float64 `json:"avg_cos_sim"`
	MinCosSim float64 `json:"min_cos_sim"`
	MaxCosSim float64 `json:"max_cos_sim"`
	MatchMode string  `json:"match_mode"`
}

type EmbeddingCheckResult struct {
	ChunkID     string  `json:"chunk_id"`
	DocID       string  `json:"doc_id,omitempty"`
	DocName     string  `json:"doc_name,omitempty"`
	VectorField string  `json:"vector_field,omitempty"`
	VectorDim   int     `json:"vector_dim,omitempty"`
	CosSim      float64 `json:"cos_sim"`
	Reason      string  `json:"reason,omitempty"`
}

type EmbeddingCheckResponse struct {
	Summary EmbeddingCheckSummary  `json:"summary"`
	Results []EmbeddingCheckResult `json:"results"`
}

// SearchDatasetsRequest is the request structure for searching chunks across datasets.
type SearchDatasetsRequest struct {
	DatasetIDs             []string               `json:"dataset_ids" binding:"required"`
	TenantRerankID         *ModelReference        `json:"tenant_rerank_id,omitempty"`
	Highlight              *bool                  `json:"highlight,omitempty"`
	SearchMode             json.RawMessage        `json:"search_mode,omitempty"`
	ReferenceMetadata      json.RawMessage        `json:"reference_metadata,omitempty"`
	MetadataCondition      json.RawMessage        `json:"metadata_condition,omitempty"`
	Question               string                 `json:"question" binding:"required"`
	Page                   *int                   `json:"page,omitempty"`
	Size                   *int                   `json:"size,omitempty"`
	DocIDs                 []string               `json:"doc_ids,omitempty"`
	UseKG                  *bool                  `json:"use_kg,omitempty"`
	TopK                   *int                   `json:"top_k,omitempty"`
	CrossLanguages         []string               `json:"cross_languages,omitempty"`
	SearchID               *string                `json:"search_id,omitempty"`
	MetadataFilter         map[string]interface{} `json:"meta_data_filter,omitempty"`
	RerankID               *string                `json:"rerank_id,omitempty"`
	Keyword                *bool                  `json:"keyword,omitempty"`
	SimilarityThreshold    *float64               `json:"similarity_threshold,omitempty"`
	VectorSimilarityWeight *float64               `json:"vector_similarity_weight,omitempty"`
	ForceRefresh           bool                   `json:"force_refresh"`
}

// SearchDatasetsResponse is the response structure for dataset search results.
type SearchDatasetsResponse struct {
	Chunks  []map[string]interface{} `json:"chunks"`
	DocAggs []map[string]interface{} `json:"doc_aggs"`
	Labels  *map[string]float64      `json:"labels"`
	Total   int64                    `json:"total"`
}

// SearchDatasetRequest is the request structure for searching chunks within one dataset.
type SearchDatasetRequest struct {
	TenantRerankID         *ModelReference        `json:"tenant_rerank_id,omitempty"`
	Highlight              *bool                  `json:"highlight,omitempty"`
	SearchMode             json.RawMessage        `json:"search_mode,omitempty"`
	ReferenceMetadata      json.RawMessage        `json:"reference_metadata,omitempty"`
	MetadataCondition      json.RawMessage        `json:"metadata_condition,omitempty"`
	Question               string                 `json:"question"`
	Page                   *int                   `json:"page,omitempty"`
	Size                   *int                   `json:"size,omitempty"`
	DocIDs                 []string               `json:"doc_ids,omitempty"`
	UseKG                  *bool                  `json:"use_kg,omitempty"`
	TopK                   *int                   `json:"top_k,omitempty"`
	CrossLanguages         []string               `json:"cross_languages,omitempty"`
	SearchID               *string                `json:"search_id,omitempty"`
	MetadataFilter         map[string]interface{} `json:"meta_data_filter,omitempty"`
	RerankID               *string                `json:"rerank_id,omitempty"`
	Keyword                *bool                  `json:"keyword,omitempty"`
	SimilarityThreshold    *float64               `json:"similarity_threshold,omitempty"`
	VectorSimilarityWeight *float64               `json:"vector_similarity_weight,omitempty"`
}

// ToSearchDatasetsRequest converts a single-dataset search request into the multi-dataset form.
func (req *SearchDatasetRequest) ToSearchDatasetsRequest(datasetID string) *SearchDatasetsRequest {
	if req == nil {
		return &SearchDatasetsRequest{DatasetIDs: []string{datasetID}}
	}
	return &SearchDatasetsRequest{
		DatasetIDs:             []string{datasetID},
		TenantRerankID:         req.TenantRerankID,
		Highlight:              req.Highlight,
		SearchMode:             req.SearchMode,
		ReferenceMetadata:      req.ReferenceMetadata,
		MetadataCondition:      req.MetadataCondition,
		Question:               req.Question,
		Page:                   req.Page,
		Size:                   req.Size,
		DocIDs:                 req.DocIDs,
		UseKG:                  req.UseKG,
		TopK:                   req.TopK,
		CrossLanguages:         req.CrossLanguages,
		SearchID:               req.SearchID,
		MetadataFilter:         req.MetadataFilter,
		RerankID:               req.RerankID,
		Keyword:                req.Keyword,
		SimilarityThreshold:    req.SimilarityThreshold,
		VectorSimilarityWeight: req.VectorSimilarityWeight,
	}
}

// RetrievalRequest preserves the same model selectors and metadata values used
// by the shared chat, searchbot and dataset retrieval pipeline.
func (req *SearchDatasetsRequest) RetrievalRequest() *RetrievalTestRequest {
	topK := req.TopK
	if topK == nil {
		k := 1024
		topK = &k
	} else if *topK > 2048 {
		k := 2048
		topK = &k
	}
	return &RetrievalTestRequest{
		DatasetIDs: req.DatasetIDs, Question: req.Question, Page: req.Page, Size: req.Size,
		DocIDs: req.DocIDs, UseKG: req.UseKG, TopK: topK, CrossLanguages: req.CrossLanguages,
		SearchID: req.SearchID, Filter: req.MetadataFilter, TenantRerankID: req.TenantRerankID,
		RerankID: req.RerankID, Keyword: req.Keyword, SimilarityThreshold: req.SimilarityThreshold,
		VectorSimilarityWeight: req.VectorSimilarityWeight, Highlight: req.Highlight,
		SearchMode: req.SearchMode, ReferenceMetadata: req.ReferenceMetadata, MetadataCondition: req.MetadataCondition,
	}
}

var ErrMixedEmbeddingModels = errors.New("datasets use different embedding models")

var ErrInvalidSearchID = errors.New("Invalid search_id")

// UpdateMetadataSettingRequest represents the request for updating metadata settings
type UpdateMetadataSettingRequest struct {
	KBID           string                 `json:"kb_id" binding:"required"`
	Metadata       map[string]interface{} `json:"metadata" binding:"required"`
	EnableMetadata *bool                  `json:"enable_metadata,omitempty"`
}
