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
	"archive/zip"
	"bytes"
	"encoding/csv"
	"encoding/xml"
	"github.com/cespare/xxhash/v2"
	"io"
	redisengine "multirag/internal/engine/redis"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"time"

	"context"
	"encoding/json"
	"errors"
	"fmt"
	"gorm.io/gorm"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/server"
	"strings"

	"go.uber.org/zap"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/engine/types"

	"multirag/internal/service/kg"
	"multirag/internal/service/nlp"
	"multirag/internal/tokenizer"
	"multirag/internal/utility"
)

// ChunkService chunk service
type ChunkService struct {
	models         *ModelProviderService
	docEngine      engine.DocEngine
	engineType     server.EngineType
	embeddingCache *utility.EmbeddingLRU
	kbDAO          *dao.KnowledgebaseDAO
	userTenantDAO  *dao.UserTenantDAO
	searchService  *SearchService
}

// NewChunkService creates chunk service
func NewChunkService(documentEngines ...engine.DocEngine) *ChunkService {
	return NewChunkServiceWithModels(NewModelProviderService(), documentEngines...)
}

// NewChunkServiceWithModels shares the same catalog and request-scoped bindings
// with answer generation; retrieval never constructs a second provider catalog.
func NewChunkServiceWithModels(provider *ModelProviderService, documentEngines ...engine.DocEngine) *ChunkService {
	cfg := server.GetConfig()
	var engineType server.EngineType
	if cfg != nil {
		engineType = cfg.DocEngine.Type
	}
	store := engine.Get()
	if len(documentEngines) > 0 {
		store = documentEngines[0]
	}
	return &ChunkService{
		models:         provider,
		docEngine:      store,
		engineType:     engineType,
		embeddingCache: utility.NewEmbeddingLRU(1000), // default capacity
		kbDAO:          dao.NewKnowledgebaseDAO(),
		userTenantDAO:  dao.NewUserTenantDAO(),
		searchService:  NewSearchService(),
	}
}

// RetrievalTestRequest retrieval test request
type RetrievalTestRequest struct {
	answer                 *answerRetrievalOptions
	DatasetIDs             []string               `json:"dataset_ids" binding:"required"`
	Question               string                 `json:"question" binding:"required"`
	Page                   *int                   `json:"page,omitempty"`
	Size                   *int                   `json:"size,omitempty"`
	DocIDs                 []string               `json:"doc_ids,omitempty"`
	UseKG                  *bool                  `json:"use_kg,omitempty"`
	TopK                   *int                   `json:"top_k,omitempty"`
	CrossLanguages         []string               `json:"cross_languages,omitempty"`
	SearchID               *string                `json:"search_id,omitempty"`
	Filter                 map[string]interface{} `json:"meta_data_filter,omitempty"`
	TenantRerankID         *int64                 `json:"tenant_rerank_id,omitempty"`
	RerankID               *string                `json:"rerank_id,omitempty"`
	Keyword                *bool                  `json:"keyword,omitempty"`
	SimilarityThreshold    *float64               `json:"similarity_threshold,omitempty"`
	VectorSimilarityWeight *float64               `json:"vector_similarity_weight,omitempty"`
	Highlight              *bool                  `json:"highlight,omitempty"`
	// These fields are sent by the shared Web client to the richer Python
	// backend. Keep their established acceptance without claiming Go execution.
	SearchMode        json.RawMessage `json:"search_mode,omitempty"`
	ReferenceMetadata json.RawMessage `json:"reference_metadata,omitempty"`
	MetadataCondition json.RawMessage `json:"metadata_condition,omitempty"`
}

// RetrievalTestResponse retrieval test response
type RetrievalTestResponse struct {
	embedding *models.EmbeddingModel
	Chunks    []map[string]interface{} `json:"chunks"`
	DocAggs   []map[string]interface{} `json:"doc_aggs"`
	Labels    *map[string]float64      `json:"labels"`
	Total     int64                    `json:"total"`
}

// RetrievalTest performs retrieval test for a given question against specified knowledge bases.
// Corresponds to Python's api/apps/chunk_app.py:retrieval_test()
//
// Flow:
//  1. Validate kbs permissions and embedding model
//  2. Apply metadata filter if specified (auto/semi_auto uses LLM, manual uses provided conditions)
//  3. Apply cross_languages transformation if requested (translate question)
//  4. Apply keyword extraction if requested (append keywords to question)
//  5. Get rank features via LabelQuestion() - tag-based weights or pagerank_fld fallback
//  6. Call RetrievalService.Retrieval() which:
//     - Computes query embedding
//     - Performs hybrid search (text + vector) with rank features
//     - Reranks results
//     - Builds doc_aggs by aggregating chunks per document
//  7. scoped knowledge graph retrieval
//  8. Apply retrieval by children to group child chunks under parent chunks
func (s *ChunkService) RetrievalTest(ctx context.Context, req *RetrievalTestRequest, userID string) (*RetrievalTestResponse, error) {
	if ctx == nil || !exactVectorID(userID) {
		return nil, ErrDatasetAccessDenied
	}
	if err := validateRetrievalRequest(req); err != nil {
		return nil, err
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	localRequest := *req
	req = &localRequest
	common.Info("RetrievalTest started", zap.String("userID", userID), zap.Any("kbID", req.DatasetIDs), zap.String("question", req.Question))

	common.Debug(fmt.Sprintf("RetrievalTest request:\n"+
		"    kbID=%v\n"+
		"    question=%s\n"+
		"    page=%v, size=%v\n"+
		"    docIDs=%v\n"+
		"    useKG=%v, topK=%v\n"+
		"    crossLanguages=%v\n"+
		"    searchID=%v\n"+
		"    filter=%v\n"+
		"    tenantRerankID=%v\n"+
		"    rerankID=%v\n"+
		"    keyword=%v\n"+
		"    similarityThreshold=%v, vectorSimilarityWeight=%v",
		req.DatasetIDs, req.Question,
		ptrString(req.Page), ptrString(req.Size), req.DocIDs,
		ptrString(req.UseKG), ptrString(req.TopK), req.CrossLanguages, ptrString(req.SearchID),
		req.Filter,
		ptrString(req.TenantRerankID), ptrString(req.RerankID),
		ptrString(req.Keyword),
		ptrString(req.SimilarityThreshold), ptrString(req.VectorSimilarityWeight)))

	if req.Question == "" {
		return nil, fmt.Errorf("question is required")
	}

	if len(req.DatasetIDs) == 0 {
		return nil, fmt.Errorf("dataset_ids must be a non-empty array")
	}
	kbIDs := make([]string, 0, len(req.DatasetIDs))
	seen := make(map[string]bool, len(req.DatasetIDs))
	for _, id := range req.DatasetIDs {
		if strings.TrimSpace(id) == "" {
			return nil, fmt.Errorf("dataset_ids must contain non-empty strings")
		}
		if !seen[id] {
			kbIDs = append(kbIDs, id)
			seen[id] = true
		}
	}
	var err error
	var tenantIDs []string
	var kbRecords []*entity.Knowledgebase
	for _, id := range kbIDs {
		kb, err := s.kbDAO.GetReadableByID(ctx, id, userID)
		if err != nil {
			if errors.Is(err, gorm.ErrRecordNotFound) {
				return nil, ErrDatasetAccessDenied
			}
			return nil, fmt.Errorf("read dataset failed: %w", err)
		}
		if _, err := searchbotTenant(ctx, kb.TenantID); err != nil {
			return nil, ErrDatasetAccessDenied
		}
		tenantIDs = append(tenantIDs, kb.TenantID)
		kbRecords = append(kbRecords, kb)
	}

	// Determine meta_data_filter
	var chatID interface{}
	chatTenantID := tenantIDs[0]
	var chatModel *models.ChatModel
	filter := req.Filter
	if req.answer != nil {
		chatTenantID, chatID = req.answer.chatTenantID, req.answer.chatID
	}

	if req.SearchID != nil && *req.SearchID != "" {
		var searchDetail *entity.Search
		var searchConfig map[string]interface{}
		if req.answer != nil && req.answer.search != nil && req.answer.search.ID == *req.SearchID {
			searchDetail, searchConfig = req.answer.search, req.answer.config
		} else {
			searchDetail, searchConfig, err = readableRetrievalConfig(ctx, userID, *req.SearchID)
			if err != nil {
				return nil, err
			}
		}
		req, err = savedRetrievalRequest(req, searchConfig)
		if err != nil {
			return nil, err
		}
		filter = req.Filter
		chatTenantID = searchDetail.TenantID
		if selector, exists := searchConfig["chat_id"]; exists && selector == nil {
			return nil, fmt.Errorf("%w: invalid saved search model", ErrRetrievalArgument)
		}
		chatID = searchConfig["chat_id"]
	}
	if req.UseKG != nil && *req.UseKG && (req.DocIDs != nil || len(filter) > 0 || req.SearchID != nil && *req.SearchID != "") {
		return nil, fmt.Errorf("%w: knowledge graph enhancement cannot be combined with document filters, metadata filters, or a saved search", ErrRetrievalArgument)
	}
	var rerankCompositeName string
	var rerankModel *models.RerankModel
	modelProvider := s.models
	if modelProvider == nil {
		modelProvider = NewModelProviderService()
	}
	rerankTenantID := tenantIDs[0]
	if req.answer != nil && req.answer.rerankTenantID != "" {
		rerankTenantID = req.answer.rerankTenantID
	}
	if req.TenantRerankID != nil || req.RerankID != nil && *req.RerankID != "" {
		selector := ""
		if req.RerankID != nil {
			selector = *req.RerankID
		}
		rerankCompositeName, err = retrievalModelSelector(ctx, rerankTenantID, entity.ModelTypeRerank, req.TenantRerankID, selector)
		if err != nil {
			return nil, fmt.Errorf("selected rerank model unavailable: %w", err)
		}
		if req.TenantRerankID != nil {
			rerankModel, err = modelProvider.GetRerankModelByIDWithContext(ctx, rerankTenantID, *req.TenantRerankID)
		} else {
			rerankModel, err = modelProvider.GetRerankModelWithContext(ctx, rerankTenantID, rerankCompositeName)
		}
		if err != nil {
			return nil, fmt.Errorf("selected rerank model unavailable: %w", err)
		}
	}
	if chatID != nil {
		chatModel, err = NewSearchbotService(modelProvider).chatModel(ctx, chatTenantID, chatID)
		if err != nil {
			return nil, fmt.Errorf("selected search model unavailable: %w", err)
		}
	}

	if err := ValidateMetaDataFilter(filter); err != nil {
		return nil, err
	}

	// Resolve every selected embedding binding before using one query vector.
	var embdID string
	var identity EmbeddingModelIdentity
	for i, kb := range kbRecords {
		selector, err := retrievalModelSelector(ctx, kb.TenantID, entity.ModelTypeEmbedding, kb.TenantEmbdID, kb.EmbdID)
		if err != nil {
			return nil, fmt.Errorf("embedding selector unavailable: %w", err)
		}
		var resolved EmbeddingModelIdentity
		if kb.TenantEmbdID != nil {
			resolved, err = modelProvider.ResolvedEmbeddingIdentityByID(ctx, kb.TenantID, *kb.TenantEmbdID)
		} else {
			resolved, err = modelProvider.ResolvedEmbeddingIdentity(ctx, kb.TenantID, selector)
		}
		if err != nil {
			return nil, fmt.Errorf("embedding binding unavailable: %w", err)
		}
		if i == 0 {
			embdID, identity = selector, resolved
		} else if resolved != identity {
			return nil, fmt.Errorf("cannot retrieve across datasets with different embedding models")
		}
	}

	graphChats := make(map[string]*models.ChatModel)
	if req.UseKG != nil && *req.UseKG {
		for _, kb := range kbRecords {
			if _, found := graphChats[kb.TenantID]; found {
				continue
			}
			bound, err := modelProvider.GetChatModelWithContext(ctx, kb.TenantID, "")
			if err != nil {
				return nil, fmt.Errorf("knowledge graph model unavailable: %w", err)
			}
			graphChats[kb.TenantID] = bound
		}
	}

	// Every resource selector has been authorized before honoring empty scope.
	if req.DocIDs != nil && len(req.DocIDs) == 0 {
		return emptyRetrievalTestResponse(), nil
	}
	docIDs := req.DocIDs
	if req.DocIDs != nil {
		docIDs = append([]string{}, req.DocIDs...)
	}
	method, _ := filter["method"].(string)
	manual, _ := filter["manual"].([]interface{})
	activeFilter := method == "auto" || method == "semi_auto" || method == "manual" && len(manual) > 0
	if activeFilter {
		metadataSvc := &MetadataService{kbDAO: s.kbDAO, docEngine: s.docEngine}
		flattedMeta, err := metadataSvc.GetFlattedMetaByKBsContext(ctx, kbIDs)
		if err != nil {
			return nil, fmt.Errorf("metadata filter data unavailable: %w", err)
		}
		// An invalid selected field set must not resolve or call a model.
		if method == "semi_auto" {
			if _, _, valid := semiAutoMetadata(filter["semi_auto"], flattedMeta); !valid {
				return emptyRetrievalTestResponse(), nil
			}
		}
		if method == "auto" || method == "semi_auto" {
			chatModel, err = NewSearchbotService(modelProvider).chatModel(ctx, chatTenantID, chatID)
			if err != nil {
				return nil, fmt.Errorf("metadata filter model unavailable: %w", err)
			}
		}
		filteredDocIDs, empty, err := ApplyMetaDataFilterChecked(ctx, filter, flattedMeta, req.Question, chatModel, req.DocIDs)
		if err != nil {
			return nil, err
		}
		if empty || filteredDocIDs != nil && len(filteredDocIDs) == 0 {
			return emptyRetrievalTestResponse(), nil
		}
		docIDs = filteredDocIDs
	}

	// Apply cross_languages and keyword extraction with tenant default chat model
	modifiedQuestion := req.Question

	// Get chat model for cross_languages and keyword_extraction
	if len(req.CrossLanguages) > 0 || (req.Keyword != nil && *req.Keyword) {
		chatModel, err = modelProvider.GetChatModelWithContext(ctx, tenantIDs[0], "")
		if err != nil {
			return nil, fmt.Errorf("default chat model unavailable: %w", err)
		} else {
			common.Info("Fetched chat model (tenant default) for cross_languages/keyword_extraction",
				zap.String("tenantID", tenantIDs[0]),
				zap.String("providerName", chatModel.ModelDriver.Name()),
				zap.String("modelName", *chatModel.ModelName))
		}
	}

	// Apply cross_languages on the question (translate question)
	if chatModel != nil && len(req.CrossLanguages) > 0 {
		translated, err := CrossLanguages(ctx, chatModel, req.Question, req.CrossLanguages)
		if err != nil {
			return nil, err
		} else {
			modifiedQuestion = translated
		}
	}

	// Apply keyword extraction on the question (append keywords to question)
	if chatModel != nil && req.Keyword != nil && *req.Keyword {
		extractedKeywords, err := KeywordExtraction(ctx, chatModel, modifiedQuestion, 3)
		if err != nil {
			return nil, err
		} else if extractedKeywords != "" {
			modifiedQuestion = modifiedQuestion + " " + extractedKeywords
		}
	}

	if modifiedQuestion != req.Question {
		common.Info("Modified question after transformations",
			zap.String("originalQuestion", req.Question),
			zap.String("modifiedQuestion", modifiedQuestion),
			zap.Strings("crossLanguages", req.CrossLanguages),
			zap.Bool("keywordExtraction", req.Keyword != nil && *req.Keyword))
	}

	// Get tag-based rank features via LabelQuestion
	metadataSvc := &MetadataService{kbDAO: s.kbDAO, docEngine: s.docEngine}
	labels, err := metadataSvc.LabelQuestionContext(ctx, userID, modifiedQuestion, kbRecords)
	if err != nil {
		return nil, err
	}
	common.Debug("LabelQuestion result", zap.Any("labels", labels))

	// Get embedding model for the tenant
	var embeddingModel *models.EmbeddingModel
	if kbRecords[0].TenantEmbdID != nil {
		embeddingModel, err = modelProvider.GetEmbeddingModelByIDWithContext(ctx, tenantIDs[0], *kbRecords[0].TenantEmbdID)
	} else {
		embeddingModel, err = modelProvider.GetEmbeddingModelWithContext(ctx, tenantIDs[0], embdID)
	}
	if err != nil {
		return nil, fmt.Errorf("failed to get embedding model: %w", err)
	}
	embeddingModel.APIConfig.Context = ctx
	common.Info("Fetched embedding model for retrieval",
		zap.String("tenantID", tenantIDs[0]),
		zap.String("embdID", embdID))

	if rerankModel != nil {
		rerankModel.APIConfig.Context = ctx
		common.Info("Fetched rerank model",
			zap.String("tenantID", tenantIDs[0]),
			zap.String("rerankCompositeName", rerankCompositeName))
	}

	retrievalReq := &nlp.RetrievalRequest{
		TenantIDs:              tenantIDs,
		Question:               modifiedQuestion,
		KbIDs:                  kbIDs,
		DocIDs:                 docIDs,
		Page:                   getPageNum(req.Page, 1),
		PageSize:               getPageSize(req.Size, 30),
		Top:                    req.TopK,
		SimilarityThreshold:    req.SimilarityThreshold,
		VectorSimilarityWeight: req.VectorSimilarityWeight,
		RerankModel:            rerankModel,
		RankFeature:            &labels,
		EmbeddingModel:         embeddingModel,
		Highlight:              req.Highlight,
	}

	// Call RetrievalService to perform retrieval
	retrievalResult, err := nlp.NewRetrievalService(s.docEngine).Retrieval(ctx, retrievalReq)
	if err != nil {
		return nil, fmt.Errorf("retrieval search failed: %w", err)
	}

	filteredChunks := retrievalResult.Chunks

	// Graph rows are trusted KB aggregates produced by a separate scoped
	// pipeline. They do not claim document identity or measured similarity.
	var graphChunks []map[string]interface{}
	if req.UseKG != nil && *req.UseKG {
		pipeline := kg.NewPipeline(s.docEngine)
		for _, kb := range kbRecords {
			graphChat := graphChats[kb.TenantID]
			graph, err := pipeline.Retrieval(ctx, userID, []string{kb.ID}, modifiedQuestion, graphChat, embeddingModel)
			if err != nil {
				return nil, fmt.Errorf("knowledge graph retrieval failed: %w", err)
			}
			if graph != nil && graph.Content != "" {
				graphChunks = append(graphChunks, map[string]interface{}{"chunk_id": "knowledge_graph_" + kb.ID, "kb_id": kb.ID, "doc_id": "", "content_with_weight": graph.Content, "content_ltks": "", "knowledge_graph": true, "similarity": 1.0, "vector_similarity": nil, "term_similarity": nil})
			}
		}
	}

	// Apply retrieval_by_children - aggregate child chunks into parent chunks
	filteredChunks, err = nlp.RetrievalByChildrenChecked(ctx, filteredChunks, tenantIDs, s.docEngine)
	if err != nil {
		return nil, err
	}

	filteredChunks = append(graphChunks, filteredChunks...)

	// Remove vector field from each chunk
	for i := range filteredChunks {
		delete(filteredChunks[i], "vector")
	}

	common.Info("RetrievalTest completed", zap.String("userID", userID), zap.Any("kbID", req.DatasetIDs), zap.String("question", req.Question), zap.Int64("chunkCount", int64(len(filteredChunks))))

	return &RetrievalTestResponse{
		embedding: embeddingModel,
		Chunks:    filteredChunks,
		DocAggs:   retrievalResult.DocAggs,
		Labels:    &labels,
		Total:     retrievalResult.Total,
	}, nil
}

func emptyRetrievalTestResponse() *RetrievalTestResponse {
	labels := map[string]float64{}
	return &RetrievalTestResponse{Chunks: []map[string]interface{}{}, DocAggs: []map[string]interface{}{}, Labels: &labels}
}

func retrievalModelSelector(ctx context.Context, tenantID string, modelType entity.ModelType, numericID *int64, selector string) (string, error) {
	if numericID == nil && (selector == "" || strings.Contains(selector, "@")) {
		return selector, nil
	}
	query := dao.DB.WithContext(ctx).Where("tenant_id = ? AND status = ?", tenantID, "1")
	if numericID != nil {
		if *numericID <= 0 {
			return "", fmt.Errorf("model binding must be positive")
		}
		query = query.Where("id = ?", *numericID)
	} else {
		query = query.Where("llm_name = ?", selector)
	}
	var bindings []entity.TenantLLM
	if err := query.Find(&bindings).Error; err != nil {
		return "", err
	}
	typed := make([]entity.TenantLLM, 0, len(bindings))
	for _, binding := range bindings {
		if binding.ModelType != nil && modelTypeMatches(*binding.ModelType, modelType) {
			typed = append(typed, binding)
		}
	}
	bindings = typed
	if len(bindings) != 1 || bindings[0].LLMName == nil || *bindings[0].LLMName == "" || bindings[0].LLMFactory == "" {
		return "", fmt.Errorf("active model binding unavailable")
	}
	return *bindings[0].LLMName + "@" + bindings[0].LLMFactory, nil
}

// Helper functions

// ptrString converts a pointer to a formatted string
func ptrString[T any](p *T) string {
	if p == nil {
		return "<nil>"
	}
	return fmt.Sprintf("%v", *p)
}

func getPageNum(page *int, defaultVal int) int {
	if page != nil && *page > 0 {
		return *page
	}
	return defaultVal
}

func getPageSize(size *int, defaultVal int) int {
	if size != nil && *size > 0 {
		return *size
	}
	return defaultVal
}

// buildRetrievalTestResults preserves the local retrieval response mapper for callers that
// still provide engine-shaped chunks. The new retrieval service already emits these names,
// so canonical fields pass through unchanged.
func buildRetrievalTestResults(chunks []map[string]interface{}) []map[string]interface{} {
	results := make([]map[string]interface{}, 0, len(chunks))
	for _, chunk := range chunks {
		result := make(map[string]interface{}, len(chunk)+2)
		for key, value := range chunk {
			result[key] = value
		}
		if _, ok := result["chunk_id"]; !ok {
			if value, exists := chunk["id"]; exists {
				result["chunk_id"] = value
			} else if value, exists := chunk["_id"]; exists {
				result["chunk_id"] = value
			}
		}
		if value, ok := chunk["content"]; ok {
			if _, exists := result["content_ltks"]; !exists {
				result["content_ltks"] = value
			}
			if _, exists := result["content_with_weight"]; !exists {
				result["content_with_weight"] = value
			}
		}
		results = append(results, result)
	}
	return results
}

// GetChunkRequest request for getting a single chunk
type GetChunkRequest struct {
	ChunkID    string `json:"chunk_id"`
	DatasetID  string `json:"dataset_id"`
	DocumentID string `json:"document_id"`
}

// GetChunkResponse response for getting a single chunk
type GetChunkResponse struct {
	Chunk    map[string]interface{} `json:"chunk"`
	tenantID string
}

var ErrChunkNotFound = errors.New("chunk not found in the requested document")
var ErrInvalidChunkScope = errors.New("dataset, document and chunk IDs are required")

// Get reads only the authorized dataset and validates the stored document binding.
func (s *ChunkService) Get(ctx context.Context, req *GetChunkRequest, userID string) (*GetChunkResponse, error) {
	if req == nil || strings.TrimSpace(req.ChunkID) == "" || strings.TrimSpace(req.DocumentID) == "" || strings.TrimSpace(req.DatasetID) == "" {
		return nil, ErrInvalidChunkScope
	}
	datasetID, err := normalizeDatasetID(req.DatasetID)
	if err != nil {
		return nil, ErrInvalidChunkScope
	}
	kb, err := s.kbDAO.GetReadableByID(ctx, datasetID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, fmt.Errorf("authorize dataset: %w", err)
	}
	if kb.ID == "" || strings.TrimSpace(kb.TenantID) == "" {
		return nil, fmt.Errorf("authorized dataset identity is missing")
	}
	var doc entity.Document
	err = dao.DB.WithContext(ctx).Where("id = ? AND kb_id = ? AND status = ?", req.DocumentID, kb.ID, string(entity.StatusValid)).First(&doc).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, ErrChunkNotFound
	}
	if err != nil {
		return nil, fmt.Errorf("read document: %w", err)
	}
	if s.docEngine == nil {
		return nil, fmt.Errorf("doc engine not initialized")
	}
	readChunk := s.docEngine.GetChunk
	if reader, ok := s.docEngine.(engine.ManagementChunkReader); ok {
		readChunk = reader.GetChunkForManagement
	}
	raw, err := readChunk(ctx, "multirag_"+kb.TenantID, req.ChunkID, []string{kb.ID})
	if err != nil {
		return nil, fmt.Errorf("read chunk: %w", err)
	}
	if raw == nil {
		return nil, ErrChunkNotFound
	}
	c, ok := raw.(map[string]interface{})
	if !ok {
		return nil, fmt.Errorf("invalid stored chunk object")
	}
	if c["id"] != req.ChunkID || c["doc_id"] != doc.ID {
		return nil, ErrChunkNotFound
	}
	scopes, _, err := types.ConditionValues(c["kb_id"])
	if err != nil || len(scopes) != 1 || scopes[0] != kb.ID {
		return nil, fmt.Errorf("stored chunk dataset identity mismatch")
	}
	// Format to match Python output
	result := make(map[string]interface{})
	skipFields := map[string]bool{
		"authors": true, "_id": true, "_score": true, "SCORE": true,
	}
	for k, v := range c {
		if skipFields[k] || strings.HasSuffix(k, "_vec") || strings.Contains(k, "_sm_") || strings.HasSuffix(k, "_tks") || strings.HasSuffix(k, "_ltks") {
			continue
		}
		switch k {
		case "content":
			result["content_with_weight"] = v
		case "docnm":
			result["docnm_kwd"] = v
		case "important_keywords":
			utility.SetFieldArray(result, "important_kwd", v)
		case "questions":
			utility.SetFieldArray(result, "question_kwd", v)
		case "entities_kwd", "entity_kwd", "entity_type_kwd", "from_entity_kwd",
			"name_kwd", "raptor_kwd", "removed_kwd", "source_id", "tag_kwd",
			"to_entity_kwd", "toc_kwd", "authors_tks", "doc_type_kwd":
			if utility.IsEmpty(v) {
				result[k] = []interface{}{}
			} else {
				result[k] = v
			}
		case "tag_feas":
			if utility.IsEmpty(v) {
				result[k] = map[string]interface{}{}
			} else {
				result[k] = v
			}
		case "create_timestamp_flt", "rank_flt", "weight_flt":
			if floatVal, ok := utility.ToFloat64(v); ok {
				result[k] = utility.JSONFloat64(floatVal)
			}
		default:
			result[k] = v
		}
	}
	result["id"], result["doc_id"], result["kb_id"] = req.ChunkID, doc.ID, kb.ID
	return &GetChunkResponse{Chunk: result, tenantID: kb.TenantID}, nil
}

// ListChunksRequest request for listing chunks of a document
type ListChunksRequest struct {
	DocID        string `json:"doc_id" binding:"required"`
	Page         *int   `json:"page,omitempty"`
	Size         *int   `json:"size,omitempty"`
	Keywords     string `json:"keywords,omitempty"`
	AvailableInt *int   `json:"available_int,omitempty"`
}

// ListChunksResponse response for listing chunks
type ListChunksResponse struct {
	Chunks []map[string]interface{} `json:"chunks"`
	Doc    map[string]interface{}   `json:"doc"`
	Total  int64                    `json:"total"`
}

// List retrieves the chunks belonging to a document.
func (s *ChunkService) List(req *ListChunksRequest, userID string) (*ListChunksResponse, error) {
	if s.docEngine == nil {
		return nil, fmt.Errorf("doc engine not initialized")
	}
	if req.DocID == "" {
		return nil, fmt.Errorf("doc_id is required")
	}

	ctx := context.Background()

	tenants, err := s.userTenantDAO.GetActiveByUserID(userID)
	if err != nil {
		return nil, fmt.Errorf("failed to get user tenants: %w", err)
	}
	if len(tenants) == 0 {
		return nil, fmt.Errorf("user has no accessible tenants")
	}

	// Get document to find its tenant
	docDAO := dao.NewDocumentDAO()
	doc, err := docDAO.GetByID(req.DocID)
	if err != nil || doc == nil {
		return nil, fmt.Errorf("document not found")
	}

	// Get knowledge base to find tenant
	kb, err := s.kbDAO.GetReadableByID(ctx, doc.KbID, userID)
	if err != nil || kb == nil {
		return nil, fmt.Errorf("knowledge base not found")
	}

	// Find which tenant this document belongs to
	var targetTenantID string
	for _, tenant := range tenants {
		if tenant.TenantID == kb.TenantID {
			targetTenantID = tenant.TenantID
			break
		}
	}
	if targetTenantID == "" {
		return nil, fmt.Errorf("user does not have access to this document")
	}

	kbIDs, err := s.kbDAO.GetKBIDsByTenantID(targetTenantID)
	if err != nil {
		return nil, fmt.Errorf("failed to get kb ids: %w", err)
	}

	indexName := fmt.Sprintf("multirag_%s", targetTenantID)
	page := getPageNum(req.Page, 1)
	size := getPageSize(req.Size, 30)
	keywords := req.Keywords

	// Build search request - same as retrieval test but filtered by doc_id
	searchReq := &types.SearchRequest{
		IndexNames: []string{indexName},
		MatchExprs: []interface{}{keywords},
		KbIDs:      kbIDs,
		Offset:     (page - 1) * size,
		Limit:      size,
		Filter: map[string]interface{}{
			"doc_id": req.DocID,
		},
	}
	if req.AvailableInt != nil {
		searchReq.Filter["available_int"] = *req.AvailableInt
	}

	searchResp, err := s.docEngine.Search(ctx, searchReq)
	if err != nil {
		return nil, fmt.Errorf("search failed: %w", err)
	}

	// Format output to match Python
	chunks := make([]map[string]interface{}, 0, len(searchResp.Chunks))
	for _, chunk := range searchResp.Chunks {
		formatted := make(map[string]interface{})
		skipFields := map[string]bool{
			"_id": true, "authors": true, "_score": true, "SCORE": true,
			"important_kwd_empty_count": true, "kb_id": true, "mom_id": true, "page_num_int": true,
		}
		for k, v := range chunk {
			if skipFields[k] || strings.HasSuffix(k, "_vec") || strings.Contains(k, "_sm_") || strings.HasSuffix(k, "_ltks") || strings.HasSuffix(k, "_tks") {
				continue
			}
			switch k {
			case "img_id":
				if strVal, ok := v.(string); ok {
					formatted["image_id"] = strVal
				} else {
					formatted["image_id"] = ""
				}
			case "position_int":
				formatted["positions"] = v
			case "id":
				formatted["chunk_id"] = v
			case "content":
				formatted["content_with_weight"] = v
			case "docnm":
				formatted["docnm_kwd"] = v
			case "important_keywords":
				utility.SetFieldArray(formatted, "important_kwd", v)
			case "questions":
				utility.SetFieldArray(formatted, "question_kwd", v)
			case "entities_kwd", "entity_kwd", "entity_type_kwd", "from_entity_kwd",
				"name_kwd", "raptor_kwd", "removed_kwd",
				"source_id", "tag_kwd", "to_entity_kwd", "toc_kwd", "doc_type_kwd":
				if utility.IsEmpty(v) {
					formatted[k] = []interface{}{}
				} else {
					formatted[k] = v
				}
			default:
				// Handle _kwd fields that need "###" splitting
				if strings.HasSuffix(k, "_kwd") && k != "knowledge_graph_kwd" {
					if strVal, ok := v.(string); ok && strings.Contains(strVal, "###") {
						parts := strings.Split(strVal, "###")
						var filtered []interface{}
						for _, p := range parts {
							if p != "" {
								filtered = append(filtered, p)
							}
						}
						formatted[k] = filtered
					} else {
						formatted[k] = v
					}
				} else {
					formatted[k] = v
				}
			}
		}
		chunks = append(chunks, formatted)
	}

	// Build document info (matching Python doc.to_dict())
	timeFormat := "2006-01-02T15:04:05"
	docInfo := map[string]interface{}{
		"id":               doc.ID,
		"thumbnail":        doc.Thumbnail,
		"kb_id":            doc.KbID,
		"parser_id":        doc.ParserID,
		"pipeline_id":      doc.PipelineID,
		"parser_config":    doc.ParserConfig,
		"source_type":      doc.SourceType,
		"type":             doc.Type,
		"created_by":       doc.CreatedBy,
		"name":             doc.Name,
		"location":         doc.Location,
		"size":             doc.Size,
		"token_num":        doc.TokenNum,
		"chunk_num":        doc.ChunkNum,
		"progress":         utility.JSONFloat64(doc.Progress),
		"progress_msg":     doc.ProgressMsg,
		"process_begin_at": utility.FormatTimeToString(doc.ProcessBeginAt, timeFormat),
		"process_duration": doc.ProcessDuration,
		"content_hash":     doc.ContentHash,
		"suffix":           doc.Suffix,
		"run":              doc.Run,
		"status":           doc.Status,
		"create_time":      doc.CreateTime,
		"create_date":      utility.FormatTimeToString(doc.CreateDate, timeFormat),
		"update_time":      doc.UpdateTime,
		"update_date":      utility.FormatTimeToString(doc.UpdateDate, timeFormat),
	}

	return &ListChunksResponse{
		Total:  searchResp.Total,
		Chunks: chunks,
		Doc:    docInfo,
	}, nil
}

// UpdateChunkRequest request for updating a chunk
type UpdateChunkRequest struct {
	DatasetID    string        `json:"dataset_id"`
	DocumentID   string        `json:"document_id"`
	ChunkID      string        `json:"chunk_id"`
	Content      *string       `json:"content,omitempty"`
	ImportantKwd []string      `json:"important_keywords,omitempty"`
	Questions    []string      `json:"questions,omitempty"`
	Available    *bool         `json:"available,omitempty"`
	Positions    []interface{} `json:"positions,omitempty"`
	TagKwd       []string      `json:"tag_kwd,omitempty"`
	TagFeas      interface{}   `json:"tag_feas,omitempty"`
}

// UpdateChunk updates a chunk's fields
func (s *ChunkService) UpdateChunk(ctx context.Context, req *UpdateChunkRequest, userID string) error {
	if req == nil {
		return ErrInvalidChunkScope
	}
	read, err := s.Get(ctx, &GetChunkRequest{DatasetID: req.DatasetID, DocumentID: req.DocumentID, ChunkID: req.ChunkID}, userID)
	if err != nil {
		return err
	}
	existing := read.Chunk
	datasetID := existing["kb_id"].(string)
	indexName := "multirag_" + read.tenantID
	// Build update dict like Python does (doc.py update_chunk)
	d := make(map[string]interface{})

	// Content - use new value or existing
	if req.Content != nil {
		d["content_with_weight"] = *req.Content
	} else {
		if v, ok := existing["content_with_weight"].(string); ok {
			d["content_with_weight"] = v
		} else if v, ok := existing["content"].(string); ok {
			d["content_with_weight"] = v
		} else {
			d["content_with_weight"] = ""
		}
	}

	// Tokenize content
	contentStr := d["content_with_weight"].(string)
	d["content_ltks"], _ = tokenizer.Tokenize(contentStr)
	d["content_sm_ltks"], _ = tokenizer.FineGrainedTokenize(d["content_ltks"].(string))

	// Important keywords - convert []string to []interface{} for TransformChunkFields
	if req.ImportantKwd != nil {
		impKwd := make([]interface{}, len(req.ImportantKwd))
		for i, v := range req.ImportantKwd {
			impKwd[i] = v
		}
		d["important_kwd"] = impKwd
	}

	// Questions
	if req.Questions != nil {
		// Filter out empty questions and trim
		filteredQuestions := []string{}
		for _, q := range req.Questions {
			q = strings.TrimSpace(q)
			if q != "" {
				filteredQuestions = append(filteredQuestions, q)
			}
		}
		d["question_kwd"] = filteredQuestions
	}

	// Available
	if req.Available != nil {
		if *req.Available {
			d["available_int"] = 1
		} else {
			d["available_int"] = 0
		}
	}

	// Positions
	if req.Positions != nil {
		d["position_int"] = req.Positions
	}

	// Tag keywords
	if req.TagKwd != nil {
		d["tag_kwd"] = req.TagKwd
	}

	// Tag features
	if req.TagFeas != nil {
		d["tag_feas"] = req.TagFeas
	}

	// Call update
	condition := map[string]interface{}{
		"id":     req.ChunkID,
		"doc_id": req.DocumentID,
	}

	err = s.docEngine.UpdateChunks(ctx, condition, d, indexName, datasetID)
	if err != nil {
		return fmt.Errorf("failed to update chunk: %w", err)
	}

	return nil
}

// RemoveChunksRequest request for removing chunks
type RemoveChunksRequest struct {
	DatasetID string   `json:"-"`
	DocID     string   `json:"doc_id"`
	ChunkIDs  []string `json:"chunk_ids,omitempty"`
	DeleteAll bool     `json:"delete_all,omitempty"`
}

// RemoveChunks removes chunks from the dataset table.
// If ChunkIDs is empty and DeleteAll is true, removes all chunks for the document.
// Otherwise removes only the specified chunks.
func (s *ChunkService) RemoveChunks(ctx context.Context, req *RemoveChunksRequest, userID string) (int64, error) {
	if req == nil || strings.TrimSpace(req.DocID) == "" || strings.TrimSpace(req.DatasetID) == "" {
		return 0, ErrInvalidChunkScope
	}
	if (len(req.ChunkIDs) > 0) == req.DeleteAll {
		return 0, fmt.Errorf("provide either chunk_ids or delete_all")
	}
	seen := map[string]bool{}
	for _, id := range req.ChunkIDs {
		if strings.TrimSpace(id) == "" || seen[id] {
			return 0, fmt.Errorf("distinct non-empty chunk IDs required")
		}
		seen[id] = true
	}
	var doc entity.Document
	err := dao.DB.WithContext(ctx).Where("id = ? AND kb_id = ? AND status = ?", req.DocID, req.DatasetID, string(entity.StatusValid)).First(&doc).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return 0, ErrChunkNotFound
	}
	if err != nil {
		return 0, fmt.Errorf("read document: %w", err)
	}
	kb, err := s.kbDAO.GetReadableByID(ctx, doc.KbID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return 0, ErrDatasetAccessDenied
	}
	if err != nil {
		return 0, fmt.Errorf("authorize dataset: %w", err)
	}
	if s.docEngine == nil {
		return 0, fmt.Errorf("doc engine not initialized")
	}
	indexName := "multirag_" + kb.TenantID
	// Build condition
	condition := make(map[string]interface{})
	switch {
	case len(req.ChunkIDs) > 0 && req.DeleteAll:
		return 0, fmt.Errorf("chunk_ids and delete_all are mutually exclusive")
	case len(req.ChunkIDs) > 0:
		// Delete specific chunks - convert []string to []interface{} for buildFilterFromCondition
		chunkIDsIf := make([]interface{}, len(req.ChunkIDs))
		for i, id := range req.ChunkIDs {
			chunkIDsIf[i] = id
		}
		condition["id"] = chunkIDsIf
		condition["doc_id"] = req.DocID
	case req.DeleteAll:
		// Delete all chunks for this document
		condition["doc_id"] = req.DocID
	default:
		return 0, fmt.Errorf("either chunk_ids or delete_all must be provided")
	}

	deletedCount, err := s.docEngine.DeleteChunks(ctx, condition, indexName, doc.KbID)
	if err != nil {
		return 0, fmt.Errorf("failed to delete chunks: %w", err)
	}

	return deletedCount, nil
}

const maximumPageNumber = 100000

func (s *ChunkService) buildParseTasks(ctx context.Context, doc *entity.Document, bucket, objectName string, priority int64) ([]*entity.Task, error) {
	now := time.Now()
	ranges, err := s.parseTaskRanges(ctx, doc, bucket, objectName)
	if err != nil {
		return nil, err
	}
	tasks := make([]*entity.Task, 0, len(ranges))
	for _, pageRange := range ranges {
		taskID := common.GenerateUUID()
		progressMsg := ""
		digest := s.parseTaskDigest(doc, pageRange.from, pageRange.to)
		chunkIDs := ""
		tasks = append(tasks, &entity.Task{
			ID:          taskID,
			DocID:       doc.ID,
			FromPage:    pageRange.from,
			ToPage:      pageRange.to,
			TaskType:    "",
			Priority:    priority,
			BeginAt:     &now,
			Progress:    0,
			ProgressMsg: &progressMsg,
			Digest:      &digest,
			ChunkIDs:    &chunkIDs,
		})
	}
	return tasks, nil
}

type parsePageRange struct {
	from int64
	to   int64
}

func (s *ChunkService) parseTaskRanges(ctx context.Context, doc *entity.Document, bucket, objectName string) ([]parsePageRange, error) {
	if doc.Type == "pdf" {
		return s.pdfParseTaskRanges(ctx, doc, bucket, objectName)
	}
	if doc.ParserID == string(entity.ParserTypeTable) {
		return s.tableParseTaskRanges(ctx, doc, bucket, objectName)
	}
	return []parsePageRange{{from: 0, to: maximumTaskPageNumber}}, nil
}

func (s *ChunkService) pdfParseTaskRanges(ctx context.Context, doc *entity.Document, bucket, objectName string) ([]parsePageRange, error) {
	binary, err := NewDocumentFileService().readObject(ctx, bucket, objectName)
	if err != nil {
		return nil, err
	}
	pages := estimatePDFPageCount(binary)
	pageSize := int64(parserConfigInt(doc.ParserConfig, "task_page_size", 12))
	if doc.ParserID == string(entity.ParserTypePaper) {
		pageSize = int64(parserConfigInt(doc.ParserConfig, "task_page_size", 22))
	}
	if doc.ParserID == string(entity.ParserTypeOne) ||
		doc.ParserID == string(entity.ParserTypeKG) ||
		parserConfigString(doc.ParserConfig, "layout_recognize", "DeepDOC") != "DeepDOC" ||
		parserConfigBool(doc.ParserConfig, "toc_extraction", false) {
		pageSize = maximumTaskPageNumber
	}
	if pageSize <= 0 {
		pageSize = 12
	}

	pageRanges := parserConfigPageRanges(doc.ParserConfig)
	ranges := make([]parsePageRange, 0)
	for _, configuredRange := range pageRanges {
		start := configuredRange.from - 1
		if start < 0 {
			start = 0
		}
		end := configuredRange.to - 1
		if pages >= 0 && end > pages {
			end = pages
		}
		for page := start; page < end; page += pageSize {
			to := page + pageSize
			if to > end {
				to = end
			}
			ranges = append(ranges, parsePageRange{from: page, to: to})
		}
	}
	if len(ranges) == 0 {
		ranges = append(ranges, parsePageRange{from: 0, to: maximumTaskPageNumber})
	}
	return ranges, nil
}

func (s *ChunkService) tableParseTaskRanges(ctx context.Context, doc *entity.Document, bucket, objectName string) ([]parsePageRange, error) {
	binary, err := NewDocumentFileService().readObject(ctx, bucket, objectName)
	if err != nil {
		return nil, err
	}
	rows := estimateTableRowCount(docName(doc), binary)
	if rows <= 0 {
		return []parsePageRange{{from: 0, to: maximumTaskPageNumber}}, nil
	}
	ranges := make([]parsePageRange, 0, (rows+2999)/3000)
	for row := int64(0); row < int64(rows); row += 3000 {
		to := row + 3000
		if to > int64(rows) {
			to = int64(rows)
		}
		ranges = append(ranges, parsePageRange{from: row, to: to})
	}
	return ranges, nil
}

func (s *ChunkService) parseQueueName(doc *entity.Document, priority int64) string {
	suffix := "common"
	if doc.ParserID == string(entity.ParserTypeResume) {
		suffix = "resume"
	}
	return fmt.Sprintf("te.%d.%s", priority, suffix)
}

func (s *ChunkService) parseTaskDigest(doc *entity.Document, fromPage, toPage int64) string {
	hasher := xxhash.New()
	config := chunkingConfigForDigest(doc)
	keys := make([]string, 0, len(config))
	for key := range config {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	for _, key := range keys {
		hasher.WriteString(stableString(config[key]))
	}
	hasher.WriteString(doc.ID)
	hasher.WriteString(strconv.FormatInt(fromPage, 10))
	hasher.WriteString(strconv.FormatInt(toPage, 10))
	return fmt.Sprintf("%016x", hasher.Sum64())
}

func parseTaskMessage(task *entity.Task) map[string]interface{} {
	beginAt := ""
	if task.BeginAt != nil {
		beginAt = task.BeginAt.Format("2006-01-02 15:04:05")
	}
	digest := ""
	if task.Digest != nil {
		digest = *task.Digest
	}
	return map[string]interface{}{
		"id":        task.ID,
		"doc_id":    task.DocID,
		"from_page": task.FromPage,
		"to_page":   task.ToPage,
		"progress":  task.Progress,
		"priority":  task.Priority,
		"begin_at":  beginAt,
		"digest":    digest,
	}
}

func chunkingConfigForDigest(doc *entity.Document) map[string]interface{} {
	return map[string]interface{}{
		"doc_id":        doc.ID,
		"kb_id":         doc.KbID,
		"parser_id":     doc.ParserID,
		"parser_config": copyParserConfigForDigest(doc.ParserConfig),
	}
}

func copyParserConfigForDigest(config map[string]interface{}) map[string]interface{} {
	copied := make(map[string]interface{}, len(config))
	for key, value := range config {
		if key == "raptor" || key == "graphrag" {
			continue
		}
		copied[key] = value
	}
	return copied
}

func stableString(value interface{}) string {
	binary, err := json.Marshal(value)
	if err != nil {
		return fmt.Sprint(value)
	}
	return string(binary)
}

func parserConfigInt(config map[string]interface{}, key string, fallback int) int {
	value, ok := config[key]
	if !ok || value == nil {
		return fallback
	}
	switch typedValue := value.(type) {
	case int:
		return typedValue
	case int64:
		return int(typedValue)
	case float64:
		return int(typedValue)
	case json.Number:
		if intValue, err := typedValue.Int64(); err == nil {
			return int(intValue)
		}
	case string:
		if intValue, err := strconv.Atoi(strings.TrimSpace(typedValue)); err == nil {
			return intValue
		}
	}
	return fallback
}

func parserConfigString(config map[string]interface{}, key, fallback string) string {
	value, ok := config[key]
	if !ok || value == nil {
		return fallback
	}
	if stringValue, ok := value.(string); ok {
		return stringValue
	}
	return fmt.Sprint(value)
}

func parserConfigBool(config map[string]interface{}, key string, fallback bool) bool {
	value, ok := config[key]
	if !ok || value == nil {
		return fallback
	}
	switch typedValue := value.(type) {
	case bool:
		return typedValue
	case string:
		switch strings.ToLower(strings.TrimSpace(typedValue)) {
		case "true", "1", "yes", "on":
			return true
		case "false", "0", "no", "off":
			return false
		}
	}
	return fallback
}

func parserConfigPageRanges(config map[string]interface{}) []parsePageRange {
	defaultRanges := []parsePageRange{{from: 1, to: maximumPageNumber}}
	raw, ok := config["pages"]
	if !ok || raw == nil {
		return defaultRanges
	}
	rawRanges, ok := raw.([]interface{})
	if !ok || len(rawRanges) == 0 {
		return defaultRanges
	}

	ranges := make([]parsePageRange, 0, len(rawRanges))
	for _, rawRange := range rawRanges {
		rangeValues, ok := rawRange.([]interface{})
		if !ok || len(rangeValues) < 2 {
			continue
		}
		from, okFrom := toInt64(rangeValues[0])
		to, okTo := toInt64(rangeValues[1])
		if okFrom && okTo && to > from {
			ranges = append(ranges, parsePageRange{from: from, to: to})
		}
	}
	if len(ranges) == 0 {
		return defaultRanges
	}
	return ranges
}

func toInt64(value interface{}) (int64, bool) {
	switch typedValue := value.(type) {
	case int:
		return int64(typedValue), true
	case int64:
		return typedValue, true
	case float64:
		return int64(typedValue), true
	case json.Number:
		intValue, err := typedValue.Int64()
		return intValue, err == nil
	case string:
		intValue, err := strconv.ParseInt(strings.TrimSpace(typedValue), 10, 64)
		return intValue, err == nil
	default:
		return 0, false
	}
}

var pdfPagePattern = regexp.MustCompile(`/Type\s*/Page\b`)

func estimatePDFPageCount(binary []byte) int64 {
	if len(binary) == 0 {
		return 0
	}
	return int64(len(pdfPagePattern.FindAll(binary, -1)))
}

func estimateTableRowCount(name string, binary []byte) int {
	switch strings.ToLower(filepath.Ext(name)) {
	case ".xlsx":
		if rows, err := countXLSXRows(binary); err == nil {
			return rows
		}
	case ".csv", ".tsv", ".txt":
		return countDelimitedRows(name, binary)
	}
	return 0
}

func countDelimitedRows(name string, binary []byte) int {
	reader := csv.NewReader(bytes.NewReader(binary))
	reader.FieldsPerRecord = -1
	reader.ReuseRecord = true
	if strings.EqualFold(filepath.Ext(name), ".tsv") {
		reader.Comma = '\t'
	}
	rows := 0
	for {
		_, err := reader.Read()
		if err == nil {
			rows++
			continue
		}
		if err == io.EOF {
			break
		}
		rows = bytes.Count(binary, []byte{'\n'})
		if len(binary) > 0 && binary[len(binary)-1] != '\n' {
			rows++
		}
		break
	}
	return rows
}

func countXLSXRows(binary []byte) (int, error) {
	zipReader, err := zip.NewReader(bytes.NewReader(binary), int64(len(binary)))
	if err != nil {
		return 0, err
	}
	maxRows := 0
	for _, file := range zipReader.File {
		if !strings.HasPrefix(file.Name, "xl/worksheets/") || !strings.HasSuffix(file.Name, ".xml") {
			continue
		}
		rows, err := countWorksheetRows(file)
		if err != nil {
			return 0, err
		}
		if rows > maxRows {
			maxRows = rows
		}
	}
	return maxRows, nil
}

func countWorksheetRows(file *zip.File) (int, error) {
	reader, err := file.Open()
	if err != nil {
		return 0, err
	}
	defer reader.Close()

	decoder := xml.NewDecoder(reader)
	rows := 0
	for {
		token, err := decoder.Token()
		if err == io.EOF {
			break
		}
		if err != nil {
			return 0, err
		}
		start, ok := token.(xml.StartElement)
		if ok && start.Name.Local == "row" {
			rows++
		}
	}
	return rows, nil
}

func docName(doc *entity.Document) string {
	if doc.Name == nil {
		return ""
	}
	return *doc.Name
}

func (s *ChunkService) Parse(ctx context.Context, userID, datasetID string, req *ParseFileRequest) (map[string]any, common.ErrorCode, error) {
	if req == nil || len(req.DocumentIDs) == 0 {
		return nil, common.CodeDataError, errors.New("`document_ids` is required")
	}
	seen := map[string]int{}
	var ids, duplicates []string
	for _, id := range req.DocumentIDs {
		if strings.TrimSpace(id) == "" {
			return nil, common.CodeDataError, errors.New("Empty document id")
		}
		seen[id]++
		switch seen[id] {
		case 1:
			ids = append(ids, id)
		case 2:
			duplicates = append(duplicates, fmt.Sprintf("Duplicate document ids: %s ", id))
		}
	}
	sort.Strings(ids)
	db := dao.GetDB().WithContext(ctx)
	// Validate the complete selection before replacing any history. Document locks
	// precede task and dataset locks, matching stop and delete.
	if _, err := authorizeDocumentDelete(db, datasetID, userID, false); err != nil {
		if errors.Is(err, ErrDocumentDeleteForbidden) {
			return nil, common.CodeOperatingError, ErrDatasetAccessDenied
		}
		return nil, common.CodeServerError, errors.New("Document authorization unavailable")
	}
	code := common.CodeServerError
	var history []map[string]any
	var base, firstTaskID string
	var deleteAttempted bool
	err := db.Transaction(func(tx *gorm.DB) error {
		docs, existingTasks, err := lockedDeleteDocuments(tx, datasetID, ids)
		if err != nil {
			if errors.Is(err, ErrDocumentDeleteForbidden) {
				code = common.CodeDataError
				return errors.New("Documents not found in dataset")
			}
			return err
		}
		kb, err := authorizeDocumentDelete(tx, datasetID, userID, true)
		if err != nil {
			return err
		}
		for _, task := range existingTasks {
			if (task.TaskType == "dataflow" || task.TaskType == "dataflow_rerun") && task.Progress >= 0 && task.Progress < 1 {
				code = common.CodeDataError
				return errors.New("Can't parse document that is currently being processed")
			}
		}
		for _, doc := range docs {
			if doc.Status != nil && *doc.Status != "1" {
				code = common.CodeDataError
				return errors.New("Documents not found in dataset")
			}
			if doc.Run != nil && *doc.Run == string(entity.TaskStatusRunning) {
				code = common.CodeDataError
				return errors.New("Can't parse document that is currently being processed")
			}
		}
		if s.docEngine == nil {
			return errors.New("document engine unavailable")
		}
		base = "multirag_" + kb.TenantID
		if s.engineType == server.EngineInfinity {
			base += "_" + kb.Name
		}
		exists, err := s.docEngine.ChunkStoreExists(ctx, base, kb.ID)
		if err != nil {
			return err
		}
		files := &DocumentFileService{db: tx}
		var tasks []*entity.Task
		var streams []string
		var messages []map[string]any
		var tokens, chunks int64
		for _, doc := range docs {
			bucket, key, err := files.getDocumentStorageAddress(ctx, &doc)
			if err != nil {
				return err
			}
			batch, err := s.buildParseTasks(ctx, &doc, bucket, key, 0)
			if err != nil {
				return err
			}
			for _, task := range batch {
				tasks = append(tasks, task)
				msg := parseTaskMessage(task)
				msg["dataset_commit_id"] = datasetID
				messages = append(messages, msg)
				streams = append(streams, s.parseQueueName(&doc, 0))
			}
			if doc.ChunkNum < 0 || doc.TokenNum < 0 {
				return errors.New("invalid document counters")
			}
			tokens += doc.TokenNum
			chunks += doc.ChunkNum
		}
		if !exists && chunks > 0 {
			return errors.New("document history is unavailable")
		}
		if exists {
			history, err = s.parseChunkHistory(ctx, base, datasetID, ids)
			if err != nil {
				return err
			}
		}
		if tokens > kb.TokenNum || chunks > kb.ChunkNum {
			return errors.New("invalid dataset counters")
		}
		now := time.Now()
		for start := 0; start < len(ids); start += documentDeletePageSize {
			part := ids[start:min(start+documentDeletePageSize, len(ids))]
			// Index, analysis and managed dataflow tasks can share the same doc_id.
			if err := tx.Where("doc_id IN ? AND task_type = ?", part, "").Delete(&entity.Task{}).Error; err != nil {
				return err
			}
			if err := tx.Model(&entity.Document{}).Where("id IN ? AND kb_id=?", part, kb.ID).Updates(map[string]any{
				"run": string(entity.TaskStatusRunning), "progress_msg": "Task is queued...", "process_begin_at": now, "progress": 0, "chunk_num": 0, "token_num": 0,
			}).Error; err != nil {
				return err
			}
		}
		if tokens != 0 || chunks != 0 {
			if err := tx.Model(&entity.Knowledgebase{}).Where("id=?", datasetID).Updates(map[string]any{"token_num": gorm.Expr("token_num - ?", tokens), "chunk_num": gorm.Expr("chunk_num - ?", chunks)}).Error; err != nil {
				return err
			}
		}
		if err := dao.NewTaskDAO().CreateMany(tx, tasks); err != nil {
			return err
		}
		firstTaskID = tasks[0].ID
		// A consumer waits for this dataset transaction. A failed publication rolls
		// back the document state, previous tasks and counters together.
		if err := redisengine.Get().QueueDatasetTasks(ctx, streams, messages); err != nil {
			return err
		}
		if exists && len(history) > 0 {
			deleteAttempted = true
			removed, err := s.docEngine.DeleteChunks(ctx, map[string]any{"doc_id": ids}, base, datasetID)
			if err != nil {
				return err
			}
			if removed != int64(len(history)) {
				return errors.New("document chunk count changed during reparse")
			}
		}
		return nil
	})
	if err != nil {
		if deleteAttempted {
			// A lost SQL commit acknowledgement can still mean success. Recheck under
			// the dataset lock before restoring the previous index contents.
			restore := dao.DB.WithContext(context.WithoutCancel(ctx)).Transaction(func(tx *gorm.DB) error {
				docs, _, err := lockedDeleteDocuments(tx, datasetID, ids)
				if err != nil {
					return err
				}
				if _, err := authorizeDocumentDelete(tx, datasetID, userID, true); err != nil {
					return err
				}
				var count int64
				if err := tx.Model(&entity.Task{}).Where("id=?", firstTaskID).Count(&count).Error; err != nil {
					return err
				}
				if count > 0 {
					return nil
				}
				for _, d := range docs {
					if d.Run != nil && *d.Run == string(entity.TaskStatusRunning) {
						return errors.New("document already claimed")
					}
				}
				restoreCtx := context.WithoutCancel(ctx)
				current, err := s.parseChunkHistory(restoreCtx, base, datasetID, ids)
				if err != nil {
					return err
				}
				present := make(map[string]bool, len(current))
				for _, row := range current {
					present[row["id"].(string)] = true
				}
				var missing []map[string]any
				for _, row := range history {
					if !present[row["id"].(string)] {
						missing = append(missing, row)
					}
				}
				if len(missing) == 0 {
					return nil
				}
				if restorer, ok := s.docEngine.(interface {
					RestoreChunkHistory(context.Context, []map[string]any, string, string) error
				}); ok {
					return restorer.RestoreChunkHistory(restoreCtx, missing, base, datasetID)
				}
				failed, err := s.docEngine.InsertChunks(restoreCtx, missing, base, datasetID)
				if err == nil && len(failed) > 0 {
					return errors.New("partial document history restore")
				}
				return err
			})
			if restore != nil {
				return nil, common.CodeServerError, errors.New("Failed to restore document index history")
			}
		}
		if code != common.CodeServerError {
			return nil, code, err
		}
		return nil, code, errors.New("Failed to submit document parsing")
	}
	if len(duplicates) > 0 {
		return map[string]any{"success_count": len(ids), "errors": duplicates}, common.CodeSuccess, nil
	}
	return nil, common.CodeSuccess, nil
}

// Capture the stored rows, including disabled chunks and vectors, so that a
// partially applied index delete can be compensated independently of SQL.
func (s *ChunkService) parseChunkHistory(ctx context.Context, base, kb string, ids []string) ([]map[string]any, error) {
	var rows []map[string]any
	selected := map[string]bool{}
	for _, id := range ids {
		selected[id] = true
	}
	seen := map[string]bool{}
	for offset := 0; ; {
		page, err := s.docEngine.Search(ctx, &types.SearchRequest{IndexNames: []string{base}, KbIDs: []string{kb}, Filter: map[string]any{"doc_id": ids}, SelectFields: []string{"*"}, Limit: documentDeletePageSize, Offset: offset, OrderBy: (&types.OrderByExpr{}).Asc("id"), IncludeUnavailable: true})
		if err != nil {
			return nil, err
		}
		if page == nil || page.Total < 0 || int64(offset+len(page.Chunks)) > page.Total {
			return nil, errors.New("invalid chunk history page")
		}
		for _, row := range page.Chunks {
			id, _ := row["id"].(string)
			doc, _ := row["doc_id"].(string)
			if id == "" || seen[id] || !selected[doc] || row["kb_id"] != kb {
				return nil, errors.New("invalid chunk in document history")
			}
			seen[id] = true
			// ES decorates search hits with transport metadata.
			clean := make(map[string]any, len(row))
			for k, v := range row {
				if !strings.HasPrefix(k, "_") || k == "_id" && s.engineType == server.EngineElasticsearch {
					clean[k] = v
				}
			}
			rows = append(rows, clean)
		}
		offset += len(page.Chunks)
		if int64(offset) == page.Total {
			return rows, nil
		}
		if len(page.Chunks) == 0 {
			return nil, errors.New("incomplete document chunk history")
		}
	}
}
