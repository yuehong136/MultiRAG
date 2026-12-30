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

// retrieval_nlp.go — NLPRetrievalAdapter wiring.
//
// The agent tool layer (tool/retrieval_service.go) declares a
// minimal RetrievalService interface. Until this file landed, the
// only registered implementation was the stub that returns
// ErrRetrievalServiceMissing. NLPRetrievalAdapter bridges the
// agent-side interface to the production nlp.RetrievalService —
// the same service that powers chat / dataset search / chunk
// retrieval across the rest of the codebase.
//
// Wiring is one line at boot:
//
//	tool.SetRetrievalService(tool.NewNLPRetrievalAdapter(
//	    nlp.NewRetrievalService(docEngine),
//	))
//
// Translation rules:
//
//   tool.RetrievalRequest.Query      → nlp.RetrievalRequest.Question
//   tool.RetrievalRequest.DatasetIDs → nlp.RetrievalRequest.KbIDs
//   tool.RetrievalRequest.TopN       → nlp.RetrievalRequest.PageSize
//                                       (Page=1, Top=TopN*4 so rerank
//                                        has headroom)
//   tool.RetrievalRequest.UseKG      → ErrGraphRAGNotSupported (out of
//                                       scope per plan  + §9 Q3)
//
// Chunk shape translation: nlp's Chunks are []map[string]any with
// keys chunk_id, doc_id, docnm_kwd, content_with_weight,
// content_ltks, similarity, term_similarity, vector_similarity. The
// tool side wants a flat RetrievalChunk{ID, Content, DocumentID,
// Score}. We pick the most user-facing fields:
//   - ID         ← chunk_id
//   - Content    ← content_with_weight (fallback to content_ltks)
//   - DocumentID ← doc_id
//   - Score      ← similarity (fallback to avg of term+vector)
//
// Defensive defaults: missing or wrong-typed chunk fields become
// empty strings / 0.0 rather than panicking — a single malformed
// chunk from the doc engine shouldn't take down the whole
// retrieval call.

package tool

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strings"

	"gorm.io/gorm"
	"multirag/internal/agent/runtime"

	"multirag/internal/agenticrag"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
	"multirag/internal/service/nlp"
)

// NLPRetrievalAdapter wraps *nlp.RetrievalService behind the
// agent-tool RetrievalService interface. The adapter is safe to
// share across goroutines — the wrapped service is stateless
// beyond its docEngine + documentDAO handles, both of which the
// nlp package treats as concurrent-safe.
type NLPRetrievalAdapter struct {
	store engine.DocEngine
	bind  func(context.Context, *gorm.DB, *entity.Knowledgebase) (*models.EmbeddingModel, error)
	svc   *nlp.RetrievalService
}

// NewNLPRetrievalAdapter wraps an already-constructed
// *nlp.RetrievalService.
func NewNLPRetrievalAdapter(svc *nlp.RetrievalService) *NLPRetrievalAdapter {
	return &NLPRetrievalAdapter{svc: svc}
}

// NewNLPRetrievalAdapterFromDeps is the convenience constructor
// for the common boot path:
//
//	tool.SetRetrievalService(tool.NewNLPRetrievalAdapterFromDeps(docEngine))
//
// matches chat_session.go's newChatSessionServiceWithRetrieval
// call site.
func NewNLPRetrievalAdapterFromDeps(docEngine engine.DocEngine) *NLPRetrievalAdapter {
	if docEngine == nil {
		return NewNLPRetrievalAdapter(nil)
	}
	return &NLPRetrievalAdapter{svc: nlp.NewRetrievalService(docEngine), store: docEngine}
}

// Search implements RetrievalService. The translation rules live
// at the top of this file.
func (a *NLPRetrievalAdapter) Search(ctx context.Context, db *gorm.DB, req RetrievalRequest) ([]RetrievalChunk, error) {
	if a == nil || a.svc == nil {
		return nil, ErrRetrievalServiceMissing
	}
	if req.UseKG {
		// Plan  + §9 Q3: GraphRAG is out of scope for the
		// Go Canvas. The tool layer also returns the error; we
		// surface it here so any future direct caller of the
		// adapter (bypassing the tool envelope) sees the same
		// contract.
		return nil, ErrGraphRAGNotSupported
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if strings.TrimSpace(req.Query) == "" {
		return nil, fmt.Errorf("retrieval: query is required")
	}
	state, _, err := runtime.GetStateFromContext[*runtime.CanvasState](ctx)
	if err != nil || state == nil {
		return nil, fmt.Errorf("retrieval: authenticated canvas state is required")
	}
	actor, _ := state.GetSys("user_id").(string)
	if actor == "" || req.TenantID != "" && req.TenantID != retrievalTenantID(ctx) {
		return nil, fmt.Errorf("retrieval: authenticated canvas actor is required")
	}
	if len(req.DatasetIDs) == 0 || len(req.DatasetIDs) > 100 {
		return nil, fmt.Errorf("retrieval: between 1 and 100 dataset IDs are required")
	}
	if req.Method != "" {
		return a.searchSources(ctx, db, req)
	}
	if db == nil || nlp.GetQueryBuilder() == nil {
		return nil, ErrRetrievalServiceMissing
	}
	tenantIDs := make([]string, 0, len(req.DatasetIDs))
	kbDAO := dao.NewKnowledgebaseDAO()
	seen := make(map[string]bool, len(req.DatasetIDs))
	for _, datasetID := range req.DatasetIDs {
		kb, err := kbDAO.GetReadableByID(ctx, db, datasetID, actor)
		if err != nil || kb == nil || kb.TenantID == "" {
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			return nil, fmt.Errorf("retrieval: dataset is unavailable")
		}
		if !seen[kb.TenantID] {
			seen[kb.TenantID] = true
			tenantIDs = append(tenantIDs, kb.TenantID)
		}
	}
	topN := req.TopN
	if topN == 0 {
		topN = 8
	}
	if topN < 1 || topN > 100 {
		return nil, fmt.Errorf("retrieval: top_n must be between 1 and 100")
	}

	nlpReq := nlpRequestFromRetrieval(req, tenantIDs, topN)
	res, err := a.svc.WithDB(db).Retrieval(ctx, nlpReq)
	if err != nil {
		return nil, err
	}
	if res == nil || len(res.Chunks) == 0 {
		return []RetrievalChunk{}, nil
	}
	out := make([]RetrievalChunk, 0, len(res.Chunks))
	for _, raw := range res.Chunks {
		out = append(out, translateChunk(raw))
	}
	return out, nil
}

// translateChunk converts one nlp chunk map into a RetrievalChunk.
// Tolerates missing fields (returns zero values) and wrong types
// (returns zero values) so a single bad chunk from the doc engine
// can't break the whole result list.
func translateChunk(raw map[string]any) RetrievalChunk {
	return RetrievalChunk{
		ID:               firstStringFromMap(raw, "chunk_id", "id"),
		Content:          contentFromMap(raw),
		DocumentID:       firstStringFromMap(raw, "doc_id", "document_id"),
		DocumentName:     firstStringFromMap(raw, "docnm_kwd", "document_name"),
		DatasetID:        firstStringFromMap(raw, "kb_id", "dataset_id"),
		ImageID:          firstStringFromMap(raw, "image_id", "img_id"),
		URL:              firstStringFromMap(raw, "url", "document_url", "doc_url"),
		Positions:        firstValueFromMap(raw, "positions", "position_int"),
		Score:            scoreFromMap(raw),
		TermSimilarity:   scoreValueFromMap(raw, "term_similarity"),
		VectorSimilarity: scoreValueFromMap(raw, "vector_similarity"),
	}
}

// stringFromMap returns raw[key].(string) or "" if missing / wrong
// type. Keeps the translator compact.
func stringFromMap(raw map[string]any, key string) string {
	if v, ok := raw[key]; ok {
		if s, ok := v.(string); ok {
			return s
		}
	}
	return ""
}

// contentFromMap picks the most user-facing content field. nlp
// chunks carry content_with_weight (the highlightable string) and
// content_ltks (the tokenised form). content_with_weight is what
// the model sees in Python; we use it here too. Empty / missing →
// fall back to content_ltks; both empty → empty string.
func contentFromMap(raw map[string]any) string {
	if v := stringFromMap(raw, "content_with_weight"); v != "" {
		return v
	}
	return stringFromMap(raw, "content_ltks")
}

// scoreFromMap returns the chunk's similarity score. nlp populates
// three fields — similarity (combined), term_similarity (BM25),
// vector_similarity (cosine). We prefer similarity; if absent or
// zero, average the two sub-scores. Wrong-type values → fall through
// to sub-scores; missing sub-scores → 0.
func scoreFromMap(raw map[string]any) float64 {
	if f, ok := numberFromMap(raw, "similarity"); ok {
		return f
	}
	term, termOK := numberFromMap(raw, "term_similarity")
	vec, vecOK := numberFromMap(raw, "vector_similarity")
	if termOK && vecOK {
		return (term + vec) / 2
	}
	if termOK {
		return term
	}
	if vecOK {
		return vec
	}
	return 0
}

// numberFromMap returns raw[key].(float64) with a tolerant path
// for ints. JSON unmarshaling can produce either.
func numberFromMap(raw map[string]any, key string) (float64, bool) {
	v, ok := raw[key]
	if !ok {
		return 0, false
	}
	switch x := v.(type) {
	case json.Number:
		n, err := x.Float64()
		return n, err == nil
	case float64:
		return x, true
	case float32:
		return float64(x), true
	case int:
		return float64(x), true
	case int64:
		return float64(x), true
	}
	return 0, false
}

func boolPtr(b bool) *bool { return &b }

func nlpRequestFromRetrieval(req RetrievalRequest, tenantIDs []string, topN int) *nlp.RetrievalRequest {
	nlpReq := &nlp.RetrievalRequest{
		DocIDs:    slices.Clone(req.DocScope),
		Question:  req.Query,
		TenantIDs: append([]string(nil), tenantIDs...),
		KbIDs:     append([]string(nil), req.DatasetIDs...),
		Page:      1,
		PageSize:  topN,
		Aggs:      boolPtr(false),
		Highlight: boolPtr(false),
	}
	switch req.Method {
	case agenticrag.Sparse:
		nlpReq.SourceMode = nlp.SourceSparse
	case agenticrag.Dense:
		nlpReq.SourceMode = nlp.SourceDense
	case agenticrag.Hybrid:
		nlpReq.SourceMode = nlp.SourceHybrid
	}
	if req.TopK > 0 {
		nlpReq.Top = &req.TopK
	} else if topN > 0 {
		rerankBudget := topN * 4
		nlpReq.Top = &rerankBudget
	}
	if req.SimilarityThreshold > 0 {
		nlpReq.SimilarityThreshold = &req.SimilarityThreshold
	}
	if req.KeywordsSimilarityWeight != nil {
		vectorSimilarityWeight := 1 - *req.KeywordsSimilarityWeight
		nlpReq.VectorSimilarityWeight = &vectorSimilarityWeight
	}
	return nlpReq
}

func firstStringFromMap(raw map[string]any, keys ...string) string {
	for _, key := range keys {
		if value := stringFromMap(raw, key); value != "" {
			return value
		}
	}
	return ""
}

func firstValueFromMap(raw map[string]any, keys ...string) any {
	for _, key := range keys {
		if value, ok := raw[key]; ok && value != nil {
			return value
		}
	}
	return nil
}

func scoreValueFromMap(raw map[string]any, key string) float64 {
	value, _ := numberFromMap(raw, key)
	return value
}

// WithEmbeddingResolver binds each source model on the caller's connection.
// The supplied adapter is not mutated or shared across tenants.
func (a *NLPRetrievalAdapter) WithEmbeddingResolver(fn func(context.Context, *gorm.DB, *entity.Knowledgebase) (*models.EmbeddingModel, error)) *NLPRetrievalAdapter {
	scoped := *a
	scoped.bind = fn
	return &scoped
}

func (a *NLPRetrievalAdapter) searchSources(ctx context.Context, db *gorm.DB, req RetrievalRequest) ([]RetrievalChunk, error) {
	reader, err := authenticatedReader(ctx)
	if err != nil {
		return nil, err
	}
	if reader.db != db || reader.tenant != req.TenantID || len(req.DatasetIDs) != 1 || req.TopN < 1 || req.TopN > 8 {
		return nil, agenticrag.ErrAccess
	}
	scopes, err := agenticrag.Authorize(ctx, db, reader.actor, req.DatasetIDs, req.DocScope)
	if err != nil {
		return nil, err
	}
	scope := scopes[0]
	if scope.Documents != nil && len(scope.Documents) == 0 {
		return []RetrievalChunk{}, nil
	}
	if req.Method == agenticrag.Ontology || req.Method == agenticrag.Mindmap {
		passages, err := agenticrag.Navigate(ctx, db, a.store, reader.actor, scope, req.Method, req.Query, req.TopN, req.selectSources)
		if err != nil {
			return nil, err
		}
		found := make([]RetrievalChunk, 0, len(passages))
		for _, p := range passages {
			found = append(found, translateChunk(p.Data))
		}
		return found, ctx.Err()
	}
	req.DocScope = scope.Documents
	search := nlpRequestFromRetrieval(req, []string{scope.KB.TenantID}, req.TopN)
	if search.SourceMode == "" || nlp.GetQueryBuilder() == nil {
		return nil, ErrRetrievalServiceMissing
	}
	if search.SourceMode != nlp.SourceSparse {
		if a.bind == nil {
			return nil, ErrRetrievalServiceMissing
		}
		search.EmbeddingModel, err = a.bind(ctx, db, scope.KB)
		if err != nil {
			return nil, err
		}
	}
	response, err := a.svc.WithDB(db).Retrieval(ctx, search)
	if err != nil {
		return nil, err
	}
	if response == nil {
		return nil, ErrRetrievalServiceMissing
	}
	out := make([]RetrievalChunk, 0, len(response.Chunks))
	ids := []string{}
	for _, raw := range response.Chunks {
		chunk := translateChunk(raw)
		if chunk.DatasetID != scope.KB.ID || chunk.DocumentID == "" || chunk.ID == "" {
			return nil, agenticrag.ErrAccess
		}
		out = append(out, chunk)
		ids = append(ids, chunk.DocumentID)
	}
	if err := scope.Recheck(ctx, db, reader.actor, ids); err != nil {
		return nil, err
	}
	return out, nil
}
