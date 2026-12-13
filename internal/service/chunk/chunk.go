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

package chunk

import (
	"github.com/google/uuid"
	"multirag/internal/service"

	"context"
	"errors"
	"fmt"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"
	"multirag/internal/entity"
	"multirag/internal/server"
	"strings"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/engine/types"

	"multirag/internal/tokenizer"
	"multirag/internal/utility"
)

// ChunkService owns document-scoped management operations. Answer generation
// shares the same retrieval instance and request-bound model catalog.
type ChunkService struct {
	*service.ChunkService
	docEngine  engine.DocEngine
	engineType server.EngineType
	kbDAO      *dao.KnowledgebaseDAO
}

func NewChunkService(stores ...engine.DocEngine) *ChunkService {
	return NewChunkServiceWithModels(service.NewModelProviderService(), stores...)
}

func NewChunkServiceWithModels(provider *service.ModelProviderService, stores ...engine.DocEngine) *ChunkService {
	store := engine.Get()
	if len(stores) > 0 {
		store = stores[0]
	}
	var kind server.EngineType
	if cfg := server.GetConfig(); cfg != nil {
		kind = cfg.DocEngine.Type
	}
	return &ChunkService{ChunkService: service.NewChunkServiceWithModels(provider, store), docEngine: store, engineType: kind, kbDAO: dao.NewKnowledgebaseDAO()}
}

// Get reads only the authorized dataset and validates the stored document binding.
func (s *ChunkService) Get(ctx context.Context, req *service.GetChunkRequest, userID string) (*service.GetChunkResponse, error) {
	if req == nil || strings.TrimSpace(req.ChunkID) == "" || strings.TrimSpace(req.DocumentID) == "" || strings.TrimSpace(req.DatasetID) == "" {
		return nil, service.ErrInvalidChunkScope
	}
	parsed, err := uuid.Parse(req.DatasetID)
	if err != nil || parsed == uuid.Nil {
		return nil, service.ErrInvalidChunkScope
	}
	datasetID := strings.ReplaceAll(parsed.String(), "-", "")
	kb, err := s.kbDAO.GetReadableByID(ctx, datasetID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, service.ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, fmt.Errorf("authorize dataset: %w", err)
	}
	if kb.ID == "" || strings.TrimSpace(kb.TenantID) == "" {
		return nil, fmt.Errorf("authorized dataset identity is missing")
	}
	var doc entity.Document
	err = dao.DB.WithContext(ctx).Where("id = ? AND kb_id = ? AND status IN ?", req.DocumentID, kb.ID, []string{"0", "1"}).First(&doc).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, service.ErrChunkNotFound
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
		return nil, service.ErrChunkNotFound
	}
	c, ok := raw.(map[string]interface{})
	if !ok {
		return nil, fmt.Errorf("invalid stored chunk object")
	}
	if c["id"] != req.ChunkID || c["doc_id"] != doc.ID {
		return nil, service.ErrChunkNotFound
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
	return &service.GetChunkResponse{Chunk: result, TenantID: kb.TenantID}, nil
}

// List retrieves the chunks belonging to a document.
func (s *ChunkService) List(ctx context.Context, req *service.ListChunksRequest, userID string) (*service.ListChunksResponse, error) {
	if s.docEngine == nil {
		return nil, fmt.Errorf("doc engine not initialized")
	}
	if req == nil || strings.TrimSpace(req.DocID) == "" || strings.TrimSpace(req.DatasetID) == "" {
		return nil, service.ErrInvalidChunkScope
	}
	datasetID := req.DatasetID
	if parsed, err := uuid.Parse(datasetID); err == nil {
		if parsed == uuid.Nil {
			return nil, service.ErrInvalidChunkScope
		}
		datasetID = strings.ReplaceAll(parsed.String(), "-", "")
	}
	kb, err := s.kbDAO.GetReadableByID(ctx, datasetID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, service.ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, err
	}
	var doc entity.Document
	err = dao.DB.WithContext(ctx).Where("id = ? AND kb_id = ?", req.DocID, kb.ID).Take(&doc).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, service.ErrChunkNotFound
	}
	if err != nil {
		return nil, err
	}
	indexName := "multirag_" + kb.TenantID
	page, size := 1, 30
	if req.Page != nil {
		page = *req.Page
	}
	if req.Size != nil {
		size = *req.Size
	}
	if page < 1 || size < 1 || size > 10000 || page > int(^uint(0)>>1)/size {
		return nil, service.ErrInvalidChunkScope
	}
	searchReq := &types.SearchRequest{
		IndexNames: []string{indexName}, KbIDs: []string{kb.ID},
		Offset: (page - 1) * size, Limit: size, IncludeUnavailable: true,
		Filter:  map[string]interface{}{"doc_id": doc.ID},
		OrderBy: (&types.OrderByExpr{}).Asc("id"),
	}
	if req.Keywords != "" {
		searchReq.MatchExprs = []any{&types.MatchTextExpr{MatchingText: req.Keywords, Fields: []string{"content_ltks", "content_with_weight"}, TopN: page * size}}
	}
	if req.AvailableInt != nil {
		searchReq.Filter["available_int"] = *req.AvailableInt
	}

	searchResp, err := s.docEngine.Search(ctx, searchReq)
	if err != nil {
		return nil, fmt.Errorf("search failed: %w", err)
	}

	if searchResp == nil || searchResp.Total < 0 {
		return nil, errors.New("invalid chunk list")
	}
	// Keep list keys stable for Go dataset consumers.
	chunks := make([]map[string]interface{}, 0, len(searchResp.Chunks))
	for _, chunk := range searchResp.Chunks {
		ids, _, err := types.ConditionValues(chunk["kb_id"])
		if err != nil || len(ids) != 1 || ids[0] != kb.ID || chunk["doc_id"] != doc.ID || chunk["id"] == nil {
			return nil, service.ErrChunkNotFound
		}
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
			case "important_keywords", "important_kwd":
				utility.SetFieldArray(formatted, "important_kwd", v)
			case "questions", "question_kwd":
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

	return &service.ListChunksResponse{
		Total:  searchResp.Total,
		Chunks: chunks,
		Doc:    docInfo,
	}, nil
}

// withDocumentLock serializes the store write with document status changes.
// Preflight reads cannot tell us which status won while we waited for the lock.
func withDocumentLock(ctx context.Context, datasetID, documentID string, enable bool, write func(context.Context, bool) error) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	owned := context.WithoutCancel(ctx)
	return dao.DB.WithContext(owned).Transaction(func(tx *gorm.DB) error {
		var doc entity.Document
		err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Select("status").Where("id = ? AND kb_id = ?", documentID, datasetID).Take(&doc).Error
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return service.ErrChunkNotFound
		}
		if err != nil {
			return err
		}
		if doc.Status == nil || (*doc.Status != "0" && *doc.Status != "1") {
			return service.ErrChunkNotFound
		}
		disabled := *doc.Status == "0"
		if disabled && enable {
			return service.ErrDocumentDisabled
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		return write(owned, disabled)
	})
}

// SwitchChunks preflights the complete selection before the first mutation.
func (s *ChunkService) SwitchChunks(ctx context.Context, userID, datasetID, documentID string, availableInt int, chunkIDs []string) error {
	if len(chunkIDs) == 0 || (availableInt != 0 && availableInt != 1) {
		return service.ErrInvalidChunkScope
	}
	seen := map[string]bool{}
	ids := make([]string, 0, len(chunkIDs))
	var indexName, canonical string
	for _, id := range chunkIDs {
		if seen[id] {
			continue
		}
		seen[id] = true
		read, err := s.Get(ctx, &service.GetChunkRequest{DatasetID: datasetID, DocumentID: documentID, ChunkID: id}, userID)
		if err != nil {
			return err
		}
		if indexName != "" && indexName != "multirag_"+read.TenantID {
			return service.ErrInvalidChunkScope
		}
		indexName = "multirag_" + read.TenantID
		canonical = read.Chunk["kb_id"].(string)
		ids = append(ids, id)
	}
	return withDocumentLock(ctx, canonical, documentID, availableInt == 1, func(owned context.Context, _ bool) error {
		for _, id := range ids {
			if err := s.docEngine.UpdateChunks(owned, map[string]any{"id": id, "doc_id": documentID}, map[string]any{"available_int": availableInt}, indexName, canonical); err != nil {
				return fmt.Errorf("switch chunk: %w", err)
			}
		}
		return nil
	})
}

// UpdateChunk updates a chunk's fields
func (s *ChunkService) UpdateChunk(ctx context.Context, req *service.UpdateChunkRequest, userID string) error {
	if req == nil {
		return service.ErrInvalidChunkScope
	}
	read, err := s.Get(ctx, &service.GetChunkRequest{DatasetID: req.DatasetID, DocumentID: req.DocumentID, ChunkID: req.ChunkID}, userID)
	if err != nil {
		return err
	}
	existing := read.Chunk
	datasetID := existing["kb_id"].(string)
	indexName := "multirag_" + read.TenantID
	// Build update dict like Python does (doc.py update_chunk)
	d := make(map[string]interface{})

	if req.Content != nil {
		if strings.TrimSpace(*req.Content) == "" {
			return service.ErrInvalidChunkScope
		}
		tokens, err := tokenizer.Tokenize(*req.Content)
		if err != nil {
			return err
		}
		fine, err := tokenizer.FineGrainedTokenize(tokens)
		if err != nil {
			return err
		}
		d["content_with_weight"] = *req.Content
		d["content_ltks"], d["content_sm_ltks"] = tokens, fine
	}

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

	if len(d) == 0 {
		return service.ErrInvalidChunkScope
	}
	// Call update
	condition := map[string]interface{}{
		"id":     req.ChunkID,
		"doc_id": req.DocumentID,
	}

	return withDocumentLock(ctx, datasetID, req.DocumentID, req.Available != nil && *req.Available, func(owned context.Context, disabled bool) error {
		if disabled {
			d["available_int"] = 0
		}
		err := s.docEngine.UpdateChunks(owned, condition, d, indexName, datasetID)
		if err != nil {
			return fmt.Errorf("failed to update chunk: %w", err)
		}

		return nil
	})
}

// RemoveChunks removes chunks from the dataset table.
// If ChunkIDs is empty and DeleteAll is true, removes all chunks for the document.
// Otherwise removes only the specified chunks.
func (s *ChunkService) RemoveChunks(ctx context.Context, req *service.RemoveChunksRequest, userID string) (int64, error) {
	if req == nil || strings.TrimSpace(req.DocID) == "" || strings.TrimSpace(req.DatasetID) == "" {
		return 0, service.ErrInvalidChunkScope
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
		return 0, service.ErrChunkNotFound
	}
	if err != nil {
		return 0, fmt.Errorf("read document: %w", err)
	}
	kb, err := s.kbDAO.GetReadableByID(ctx, doc.KbID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return 0, service.ErrDatasetAccessDenied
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

func (s *ChunkService) Parse(ctx context.Context, userID, datasetID string, req *service.ParseFileRequest) (map[string]any, common.ErrorCode, error) {
	return service.NewDocumentService(s.docEngine).ParseChunks(ctx, userID, datasetID, req)
}
