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
	"bytes"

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

	"multirag/internal/service/graph"
	"multirag/internal/service/nlp"
)

// ChunkService binds the retrieval catalog, dataset permissions and store shared by chat and search.
type ChunkService struct {
	models     *ModelProviderService
	docEngine  engine.DocEngine
	engineType server.EngineType

	kbDAO *dao.KnowledgebaseDAO
}

// NewChunkService creates the shared retrieval dependencies.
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
		models:     provider,
		docEngine:  store,
		engineType: engineType,

		kbDAO: dao.NewKnowledgebaseDAO(),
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
	TenantRerankID         *ModelReference        `json:"tenant_rerank_id,omitempty"`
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
		rerankCompositeName, err = retrievalModelSelector(ctx, rerankTenantID, entity.ModelTypeRerank, (*string)(req.TenantRerankID), selector)
		if err != nil {
			return nil, fmt.Errorf("selected rerank model unavailable: %w", err)
		}
		if req.TenantRerankID != nil {
			rerankModel, err = modelProvider.GetRerankModelByIDWithContext(ctx, rerankTenantID, string(*req.TenantRerankID))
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
			return nil, errMixedEmbeddingModels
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
		pipeline := graph.NewPipeline(s.docEngine)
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

func retrievalModelSelector(ctx context.Context, tenantID string, modelType entity.ModelType, reference *string, selector string) (string, error) {
	if reference == nil {
		if id, ok := registeredSelector(selector); ok {
			reference = &id
		} else if selector == "" || strings.Contains(selector, "@") {
			return selector, nil
		}
	}
	query := dao.DB.WithContext(ctx).Where("tenant_id = ? AND status = ?", tenantID, "1")
	if reference != nil {
		if id, ok := registeredSelector(*reference); ok {
			if _, _, _, err := getModelInstanceAndProviderByID(dao.DB.WithContext(ctx), tenantID, id, modelType); err != nil {
				return "", err
			}
			return "model:" + id, nil
		}
		numeric, err := legacyBindingID(*reference)
		if err != nil {
			return "", err
		}
		query = query.Where("id = ?", numeric)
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
	TenantID string                 `json:"-"`
}

var ErrDocumentDisabled = errors.New("Enable the document before enabling its chunks.")
var ErrChunkNotFound = errors.New("chunk not found in the requested document")
var ErrInvalidChunkScope = errors.New("dataset, document and chunk IDs are required")

// ListChunksRequest request for listing chunks of a document
type ListChunksRequest struct {
	DatasetID    string `json:"dataset_id,omitempty"`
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

// UpdateChunkRequest request for updating a chunk
type UpdateChunkRequest struct {
	DatasetID    string        `json:"-"`
	DocumentID   string        `json:"-"`
	ChunkID      string        `json:"-"`
	Content      *string       `json:"content,omitempty"`
	ImportantKwd []string      `json:"important_keywords,omitempty"`
	Questions    []string      `json:"questions,omitempty"`
	Available    *bool         `json:"available,omitempty"`
	Positions    []interface{} `json:"positions,omitempty"`
	TagKwd       []string      `json:"tag_kwd,omitempty"`
	TagFeas      interface{}   `json:"tag_feas,omitempty"`
}

// RemoveChunksRequest request for removing chunks
type RemoveChunksRequest struct {
	DatasetID string   `json:"-"`
	DocID     string   `json:"doc_id"`
	ChunkIDs  []string `json:"chunk_ids,omitempty"`
	DeleteAll bool     `json:"delete_all,omitempty"`
}

// SourcedChunk is the allowlisted public citation projection. Raw engine vectors
// can never enter a reference; citation hydration remains a separate scoped read.
type SourcedChunk struct {
	ID               string `json:"id"`
	Content          string `json:"content"`
	DocID            string `json:"document_id"`
	DocName          string `json:"document_name"`
	DatasetID        string `json:"dataset_id"`
	ImageID          string `json:"image_id"`
	Positions        any    `json:"positions"`
	URL              string `json:"url"`
	Similarity       any    `json:"similarity"`
	VectorSimilarity any    `json:"vector_similarity"`
	TermSimilarity   any    `json:"term_similarity"`
	DocType          any    `json:"doc_type"`
	DocumentMetadata any    `json:"document_metadata"`
	RowID            any    `json:"row_id"`
}

func NewSourcedChunks(rows []map[string]interface{}) ([]SourcedChunk, error) {
	chunks := make([]SourcedChunk, 0, len(rows))
	seen := map[string]bool{}
	for _, row := range rows {
		text := answerString(row, "content_with_weight", "content", "content_ltks")
		if strings.TrimSpace(text) == "" {
			continue
		}
		id := answerString(row, "chunk_id", "id", "_id")
		if !exactVectorID(id) || strings.ContainsAny(id, "[]\r\n") || seen[id] {
			return nil, fmt.Errorf("invalid or ambiguous citation chunk ID")
		}
		seen[id] = true
		positions := row["positions"]
		if positions == nil {
			positions = row["position_int"]
		}
		if positions == nil {
			positions = []any{}
		}
		chunk := SourcedChunk{ID: id, Content: text, DocID: answerString(row, "doc_id", "document_id"), DocName: answerString(row, "docnm_kwd", "document_name"), DatasetID: referenceKBID(row["kb_id"]), ImageID: answerString(row, "img_id", "image_id"), Positions: positions, URL: answerString(row, "url"), Similarity: row["similarity"], VectorSimilarity: row["vector_similarity"], TermSimilarity: row["term_similarity"], DocType: row["doc_type"], DocumentMetadata: row["document_metadata"]}
		chunk.RowID = row["row_id"]
		if chunk.DocType == nil {
			chunk.DocType = row["doc_type_kwd"]
		}
		if chunk.DatasetID == "" {
			chunk.DatasetID = answerString(row, "dataset_id")
		}
		// UseNumber keeps exact metadata operands, including IDs above 2^53.
		data, err := json.Marshal(chunk)
		if err != nil {
			return nil, err
		}
		decoder := json.NewDecoder(bytes.NewReader(data))
		decoder.UseNumber()
		if err := decoder.Decode(&chunk); err != nil {
			return nil, err
		}
		chunks = append(chunks, chunk)
	}
	return chunks, nil
}

func answerString(row map[string]interface{}, keys ...string) string {
	for _, key := range keys {
		if value, ok := row[key].(string); ok && value != "" {
			return value
		}
	}
	return ""
}

func ChunksFormat(chunks []SourcedChunk) []map[string]interface{} {
	result := make([]map[string]interface{}, 0, len(chunks))
	for _, chunk := range chunks {
		result = append(result, map[string]interface{}{"id": chunk.ID, "row_id": chunk.RowID, "content": chunk.Content, "document_id": chunk.DocID, "document_name": chunk.DocName, "dataset_id": chunk.DatasetID, "image_id": chunk.ImageID, "positions": chunk.Positions, "url": chunk.URL, "similarity": sanitizeJSONFloats(chunk.Similarity), "vector_similarity": sanitizeJSONFloats(chunk.VectorSimilarity), "term_similarity": sanitizeJSONFloats(chunk.TermSimilarity), "doc_type": chunk.DocType, "document_metadata": chunk.DocumentMetadata})
	}
	return result
}

func answerReference(chunks []SourcedChunk) map[string]interface{} {
	aggs := []map[string]interface{}{}
	byDoc := map[string]int{}
	for _, chunk := range chunks {
		if chunk.DocID == "" {
			continue
		}
		key := chunk.DatasetID + "\x00" + chunk.DocID
		if i, ok := byDoc[key]; ok {
			aggs[i]["count"] = aggs[i]["count"].(int) + 1
			continue
		}
		byDoc[key] = len(aggs)
		aggs = append(aggs, map[string]interface{}{"doc_id": chunk.DocID, "doc_name": chunk.DocName, "kb_id": chunk.DatasetID, "count": 1})
	}
	return map[string]interface{}{"chunks": ChunksFormat(chunks), "doc_aggs": aggs}
}

// ParseFileRequest selects existing documents for parsing.
type ParseFileRequest struct {
	DocumentIDs []string `json:"document_ids"`
}

type StopParsingRequest struct {
	DocumentIDs []string `json:"document_ids"`
}

type StopParsingResponse struct {
	Data    map[string]interface{}
	Message string
}

// CheckDuplicateIDs reports each duplicate once, preserving request order.
func CheckDuplicateIDs(ids []string, kind string) ([]string, []string) {
	seen := map[string]int{}
	var unique, duplicates []string
	for _, id := range ids {
		seen[id]++
		switch seen[id] {
		case 1:
			unique = append(unique, id)
		case 2:
			duplicates = append(duplicates, fmt.Sprintf("Duplicate %s ids: %s", kind, id))
		}
	}
	return unique, duplicates
}

// StopParsing also removes indexed history, unlike documents/stop.
func (s *ChunkService) StopParsing(ctx context.Context, userID, datasetID string, req StopParsingRequest) (*StopParsingResponse, common.ErrorCode, error) {
	ids, duplicates := CheckDuplicateIDs(req.DocumentIDs, "document")
	selected, err := normalizedDocumentDeleteIDs(ids, false)
	if err != nil || len(selected) == 0 {
		return nil, common.CodeDataError, errors.New("`document_ids` is required")
	}
	docs := NewDocumentService(s.docEngine)
	docs.engineType = s.engineType
	if _, err := AuthorizeDocumentDelete(docs.db.WithContext(ctx), datasetID, userID, false); err != nil {
		if errors.Is(err, ErrDocumentDeleteForbidden) {
			return nil, common.CodeDataError, fmt.Errorf("You don't own the dataset %s", datasetID)
		}
		return nil, common.CodeServerError, errors.New("Document authorization unavailable")
	}
	code, err := docs.applyDocumentRun(ctx, userID, map[string][]string{datasetID: selected}, documentRun{run: string(entity.TaskStatusCancel), clear: true, strictStop: true})
	switch {
	case errors.Is(err, ErrDocumentStopInactive):
		return &StopParsingResponse{Data: map[string]any{"error_code": "DOC_STOP_PARSING_INVALID_STATE"}}, common.CodeDataError, errors.New("Can't stop parsing document that has not started or already completed")
	case err != nil:
		return nil, code, err
	case len(duplicates) > 0:
		return &StopParsingResponse{Message: fmt.Sprintf("Partially stopped %d documents with %d errors", len(ids), len(duplicates)), Data: map[string]any{"success_count": len(ids), "errors": duplicates}}, common.CodeSuccess, nil
	default:
		return nil, common.CodeSuccess, nil
	}
}

// AddChunkRequest request for adding a chunk
type AddChunkRequest struct {
	DatasetID         string      `json:"dataset_id"`
	DocumentID        string      `json:"document_id"`
	Content           string      `json:"content"`
	ImportantKeywords []string    `json:"important_keywords,omitempty"`
	Questions         []string    `json:"questions,omitempty"`
	TagKwd            []string    `json:"tag_kwd,omitempty"`
	TagFeas           interface{} `json:"tag_feas,omitempty"`
	ImageBase64       *string     `json:"image_base64,omitempty"`
}

// AddChunkResponse response for adding a chunk
type AddChunkResponse struct {
	Chunk map[string]interface{} `json:"chunk"`
}

// ErrorCoder exposes an application error code alongside an error string.
type ErrorCoder interface {
	error
	Code() common.ErrorCode
}
