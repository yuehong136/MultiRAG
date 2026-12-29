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
	docsvc "multirag/internal/service/document"

	"bytes"
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"image"
	"image/color"
	"image/draw"
	_ "image/gif"
	"image/jpeg"
	_ "image/png"
	"math"
	"reflect"
	"strings"
	"sync"
	"time"

	"github.com/google/uuid"
	_ "golang.org/x/image/webp"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/entity/models"

	"multirag/internal/service"
	"multirag/internal/storage"
	"multirag/internal/tokenizer"
	"multirag/internal/utility"
)

var chunkImageMergeLocks = struct {
	sync.Mutex
	locks map[string]*chunkImageMergeLock
}{locks: make(map[string]*chunkImageMergeLock)}

type chunkImageMergeLock struct {
	mu   sync.Mutex
	refs int
}

// ChunkService owns document-scoped management operations. Answer generation
// shares the same retrieval instance and request-bound model catalog.
type ChunkService struct {
	models                  *service.ModelProviderService
	getEmbeddingModelFunc   func(context.Context, *entity.Knowledgebase) (*models.EmbeddingModel, error)
	tokenizeFunc            func(string) (string, error)
	fineGrainedTokenizeFunc func(string) (string, error)
	numTokensFunc           func(string) int
	*service.ChunkService
	docEngine engine.DocEngine

	kbDAO *dao.KnowledgebaseDAO
}

func NewChunkService(stores ...engine.DocEngine) *ChunkService {
	return NewChunkServiceWithModels(service.NewModelProviderService(), stores...)
}

func NewChunkServiceWithModels(provider *service.ModelProviderService, stores ...engine.DocEngine) *ChunkService {
	store := engine.Get()
	if len(stores) > 0 {
		store = stores[0]
	}
	return &ChunkService{models: provider, ChunkService: service.NewChunkServiceWithModels(provider, store), docEngine: store, kbDAO: dao.NewKnowledgebaseDAO()}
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
	kb, doc, err := s.readChunkDocument(ctx, datasetID, req.DocumentID, userID)
	if err != nil {
		return nil, err
	}
	c, err := s.readDocumentChunk(ctx, kb, doc.ID, req.ChunkID)
	if err != nil {
		return nil, err
	}
	// Format to match Python output
	result := make(map[string]interface{})
	skipFields := map[string]bool{
		"authors": true, "_id": true, "_score": true, "SCORE": true, "doc_type_kwd": true,
	}
	for k, v := range c {
		if skipFields[k] || isChunkRuntimeField(k) {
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
			"to_entity_kwd", "toc_kwd", "authors_tks":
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
	result["doc_type_kwd"] = chunkDocumentType(c)
	result["id"], result["doc_id"], result["kb_id"] = req.ChunkID, doc.ID, kb.ID
	return &service.GetChunkResponse{Chunk: result, TenantID: kb.TenantID}, nil
}

func (s *ChunkService) readChunkDocument(ctx context.Context, datasetID, documentID, userID string) (*entity.Knowledgebase, *entity.Document, error) {
	kb, err := s.kbDAO.GetReadableByID(ctx, dao.DB, datasetID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, nil, service.ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, nil, fmt.Errorf("authorize dataset: %w", err)
	}
	if kb.ID != datasetID || strings.TrimSpace(kb.TenantID) == "" {
		return nil, nil, fmt.Errorf("authorized dataset identity is missing")
	}
	var doc entity.Document
	err = dao.DB.WithContext(ctx).Where("id = ? AND kb_id = ? AND status IN ?", documentID, kb.ID, []string{"0", "1"}).First(&doc).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, nil, service.ErrChunkNotFound
	}
	if err != nil {
		return nil, nil, fmt.Errorf("read document: %w", err)
	}
	return kb, &doc, nil
}

func isChunkRuntimeField(name string) bool {
	return name == "vector" || name == "compile_kwd" || strings.HasSuffix(name, "_vec") ||
		strings.Contains(name, "_sm_") || strings.Contains(name, "_tks") || strings.Contains(name, "_ltks")
}

func chunkInDocument(row map[string]any, datasetID, documentID, chunkID string) bool {
	id, ok := row["id"].(string)
	if !ok || strings.TrimSpace(id) == "" || (chunkID != "" && id != chunkID) ||
		row["doc_id"] != documentID || !utility.IsEmpty(row["compile_kwd"]) {
		return false
	}
	scopes, _, err := types.ConditionValues(row["kb_id"])
	return err == nil && len(scopes) == 1 && scopes[0] == datasetID
}

// readDocumentChunk is shared by the detail route and the list's exact-ID lookup.
// Only management reads may include disabled rows.
func (s *ChunkService) readDocumentChunk(ctx context.Context, kb *entity.Knowledgebase, documentID, chunkID string) (map[string]any, error) {
	if s.docEngine == nil {
		return nil, fmt.Errorf("doc engine not initialized")
	}
	if strings.TrimSpace(chunkID) == "" {
		return nil, service.ErrChunkNotFound
	}
	read := s.docEngine.GetChunk
	if reader, ok := s.docEngine.(engine.ManagementChunkReader); ok {
		read = reader.GetChunkForManagement
	}
	raw, err := read(ctx, "multirag_"+kb.TenantID, chunkID, []string{kb.ID})
	if err != nil {
		return nil, fmt.Errorf("read chunk: %w", err)
	}
	row, ok := raw.(map[string]any)
	if !ok && raw != nil {
		return nil, fmt.Errorf("invalid stored chunk object")
	}
	if !chunkInDocument(row, kb.ID, documentID, chunkID) {
		return nil, service.ErrChunkNotFound
	}
	return row, nil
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
	kb, doc, err := s.readChunkDocument(ctx, datasetID, req.DocID, userID)
	if err != nil {
		return nil, err
	}
	page, size := common.DefaultPage, common.DefaultPageSize
	if req.Page != nil {
		page = *req.Page
	}
	if req.Size != nil {
		size = *req.Size
	}
	if common.ValidatePagination(&page, &size, nil) != nil {
		return nil, service.ErrInvalidChunkScope
	}
	searchResp, err := s.listDocumentChunks(ctx, kb, doc.ID, req, page, size)
	if err != nil {
		return nil, err
	}
	// Keep list keys stable for Go dataset consumers.
	chunks := make([]map[string]interface{}, 0, len(searchResp.Chunks))
	for _, chunk := range searchResp.Chunks {
		formatted, err := formatListedChunk(chunk, kb.ID, doc.ID)
		if err != nil {
			return nil, err
		}
		chunks = append(chunks, formatted)
	}

	// Expose the same document fields as the REST document list.
	var run any
	if doc.Run != nil {
		run = service.MapDocumentRunStatus(doc.Run)
	}
	timeFormat := "2006-01-02T15:04:05"
	docInfo := map[string]interface{}{
		"id":          doc.ID,
		"thumbnail":   doc.Thumbnail,
		"dataset_id":  doc.KbID,
		"token_count": doc.TokenNum,
		"chunk_count": doc.ChunkNum,

		"chunk_method":  doc.ParserID,
		"pipeline_id":   doc.PipelineID,
		"parser_config": doc.ParserConfig,
		"source_type":   doc.SourceType,
		"type":          doc.Type,
		"created_by":    doc.CreatedBy,
		"name":          doc.Name,
		"location":      doc.Location,
		"size":          doc.Size,

		"progress":         utility.JSONFloat64(doc.Progress),
		"progress_msg":     doc.ProgressMsg,
		"process_begin_at": utility.FormatTimeToString(doc.ProcessBeginAt, timeFormat),
		"process_duration": doc.ProcessDuration,
		"content_hash":     doc.ContentHash,
		"suffix":           doc.Suffix,

		"run":         run,
		"status":      doc.Status,
		"create_time": doc.CreateTime,
		"create_date": utility.FormatTimeToString(doc.CreateDate, timeFormat),
		"update_time": doc.UpdateTime,
		"update_date": utility.FormatTimeToString(doc.UpdateDate, timeFormat),
	}

	return &service.ListChunksResponse{
		Total:  searchResp.Total,
		Chunks: chunks,
		Doc:    docInfo,
	}, nil
}

// The type is one string, not a delimited keyword list. An image ID can
// also belong to a text chunk containing an illustration.
func chunkDocumentType(chunk map[string]any) string {
	if kind, ok := chunk["doc_type_kwd"].(string); ok {
		return kind
	}
	return "text"
}

func formatListedChunk(chunk map[string]any, datasetID, documentID string) (map[string]any, error) {
	formatted := make(map[string]interface{})
	skipFields := map[string]bool{
		"_id": true, "authors": true, "_score": true, "SCORE": true,
		"important_kwd_empty_count": true, "kb_id": true, "mom_id": true, "page_num_int": true, "doc_type_kwd": true,
	}
	for k, v := range chunk {
		if skipFields[k] || isChunkRuntimeField(k) {
			continue
		}
		switch k {
		case "id", "chunk_id", "doc_id", "available_int", "extra", "content_with_weight", "img_id", "position_int",
			"content", "docnm", "important_keywords", "important_kwd", "questions", "question_kwd":
			// Prefer the engine's normalized fields, independent of map order.
			continue
		case "entities_kwd", "entity_kwd", "entity_type_kwd", "from_entity_kwd",
			"name_kwd", "raptor_kwd", "removed_kwd",
			"source_id", "tag_kwd", "to_entity_kwd", "toc_kwd":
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
	// The list endpoint exposes public field names only. Document and dataset
	// identifiers come from the authorized scope, not raw index fields.
	formatted["id"] = chunk["id"]
	formatted["doc_type_kwd"] = chunkDocumentType(chunk)
	formatted["dataset_id"], formatted["document_id"] = datasetID, documentID
	content, ok := chunk["content_with_weight"].(string)
	if !ok {
		content, _ = chunk["content"].(string)
	}
	formatted["content"] = content
	if formatted["docnm_kwd"] == nil {
		formatted["docnm_kwd"], _ = chunk["docnm"].(string)
	}
	formatted["important_keywords"] = chunkListValues(chunk, "important_kwd", "important_keywords", ",")
	formatted["questions"] = chunkListValues(chunk, "question_kwd", "questions", "\n")
	if imageID, ok := chunk["img_id"].(string); ok || formatted["image_id"] == nil {
		formatted["image_id"] = imageID
	}
	if chunk["position_int"] != nil {
		formatted["positions"] = chunk["position_int"]
	} else if formatted["positions"] == nil {
		formatted["positions"] = []any{}
	}
	available := true
	if value := chunk["available_int"]; value != nil {
		switch fmt.Sprint(value) {
		case "0", "false":
			available = false
		case "1", "true":
			available = true
		default:
			return nil, errors.New("invalid stored chunk availability")
		}
	}
	formatted["available"] = available
	return formatted, nil
}

// Infinity can return both the original delimited text and its decoded field.
func chunkListValues(chunk map[string]any, decoded, raw, separator string) any {
	value := chunk[decoded]
	if value == nil {
		value = chunk[raw]
	}
	if utility.IsEmpty(value) {
		return []string{}
	}
	if text, ok := value.(string); ok {
		return strings.Split(text, separator)
	}
	return value
}

func (s *ChunkService) listDocumentChunks(ctx context.Context, kb *entity.Knowledgebase, documentID string, req *service.ListChunksRequest, page, size int) (*types.SearchResult, error) {
	if req.ChunkID != "" {
		row, err := s.readDocumentChunk(ctx, kb, documentID, req.ChunkID)
		if errors.Is(err, service.ErrChunkNotFound) {
			return nil, service.ErrListedChunkNotFound
		}
		if err != nil {
			return nil, err
		}
		return &types.SearchResult{Total: 1, Chunks: []map[string]any{row}}, nil
	}
	searchReq := &types.SearchRequest{
		IndexNames: []string{"multirag_" + kb.TenantID}, KbIDs: []string{kb.ID},
		Offset: (page - 1) * size, Limit: size, IncludeUnavailable: true,
		Filter: map[string]interface{}{"doc_id": documentID},
	}
	// Exclude compiled artifacts before counting and applying the window.
	// The engine resolves this restriction against each table's schema.
	searchReq.Filter["must_not"] = map[string]any{"exists": "compile_kwd"}
	isInfinity := engine.Type(s.docEngine) == engine.EngineInfinity
	if keywords := strings.TrimSpace(req.Keywords); keywords != "" {
		// Elasticsearch stores content_with_weight without indexing it. Both
		// engines expose the coarse and fine token fields for text search.
		match := &types.MatchTextExpr{
			MatchingText: keywords, Fields: []string{"content_ltks", "content_sm_ltks"}, TopN: page * size,
		}
		if isInfinity {
			// A ranked top-N truncates Infinity's count and changes the set
			// sorted by id on every page. Filter before sorting this list.
			match.ExtraOptions = map[string]any{"filter_only": true}
			searchReq.OrderBy = (&types.OrderByExpr{}).Asc("id")
		}
		searchReq.MatchExprs = []any{match}
	} else {
		searchReq.OrderBy = (&types.OrderByExpr{}).
			Asc("chunk_order_int").
			Asc("page_num_int").
			Asc("top_int").
			Desc("create_timestamp_flt")
		if isInfinity {
			// Imported rows can share every position field. Unlike the text
			// field in Elasticsearch, Infinity's id is a sortable column.
			searchReq.OrderBy.Asc("id")
		}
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
	for _, row := range searchResp.Chunks {
		if !chunkInDocument(row, kb.ID, documentID, "") {
			return nil, service.ErrChunkNotFound
		}
	}
	return searchResp, nil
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
		tagFeas, err := validateTagFeatures(req.TagFeas)
		if err != nil {
			return writeChunkError{code: common.CodeArgumentError, message: "`tag_feas` " + err.Error()}
		}
		d["tag_feas"] = tagFeas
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
	kb, err := s.kbDAO.GetReadableByID(ctx, dao.DB, doc.KbID, userID)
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

	if deletedCount > 0 {
		// The index mutation is already durable. A disconnected client must
		// not cancel the matching SQL update midway.
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 10*time.Second)
		defer cancel()
		if err := s.decrementChunkStats(cleanup, doc.ID, doc.KbID, deletedCount); err != nil {
			return deletedCount, fmt.Errorf("failed to update chunk stats after deleting %d chunks: %w", deletedCount, err)
		}
	}
	return deletedCount, nil
}

// Deleting a chunk does not tell us its original token cost or processing time.
func (s *ChunkService) decrementChunkStats(ctx context.Context, docID, kbID string, count int64) error {
	return dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		value := gorm.Expr("CASE WHEN chunk_num >= ? THEN chunk_num - ? ELSE 0 END", count, count)
		doc := tx.Model(&entity.Document{}).Where("id = ? AND kb_id = ?", docID, kbID).Update("chunk_num", value)
		if doc.Error != nil {
			return doc.Error
		}
		if doc.RowsAffected != 1 {
			return fmt.Errorf("document not found")
		}
		kb := tx.Model(&entity.Knowledgebase{}).Where("id = ?", kbID).Update("chunk_num", value)
		if kb.Error != nil {
			return kb.Error
		}
		if kb.RowsAffected != 1 {
			return fmt.Errorf("knowledgebase not found")
		}
		return nil
	})
}

func (s *ChunkService) Parse(ctx context.Context, userID, datasetID string, req *service.ParseFileRequest) (map[string]any, common.ErrorCode, error) {
	return docsvc.NewDocumentService(s.docEngine).ParseChunks(ctx, userID, datasetID, req)
}

func (s *ChunkService) AddChunk(ctx context.Context, req *service.AddChunkRequest, userID string) (*service.AddChunkResponse, error) {
	if s.docEngine == nil {
		return nil, writeChunkError{code: common.CodeServerError, message: "doc engine not initialized"}
	}
	if req == nil {
		return nil, writeChunkError{code: common.CodeDataError, message: "invalid request payload"}
	}
	if parsed, parseErr := uuid.Parse(req.DatasetID); parseErr == nil {
		scoped := *req
		scoped.DatasetID = strings.ReplaceAll(parsed.String(), "-", "")
		req = &scoped
	}
	denied := writeChunkError{code: common.CodeDataError, message: "You don't own the dataset or document."}
	kb, err := s.kbDAO.GetReadableByID(ctx, dao.DB, req.DatasetID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, denied
	}
	if err != nil {
		return nil, err
	}
	var doc entity.Document
	err = dao.DB.WithContext(ctx).Where("id=? AND kb_id=? AND status=?", req.DocumentID, kb.ID, "1").Take(&doc).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, denied
	}
	if err != nil {
		return nil, err
	}
	content := strings.TrimSpace(req.Content)
	if content == "" {
		return nil, writeChunkError{code: common.CodeDataError, message: "`content` is required"}
	}

	var tagFeas map[string]float64
	if req.TagFeas != nil {
		tagFeas, err = validateTagFeatures(req.TagFeas)
		if err != nil {
			return nil, writeChunkError{code: common.CodeDataError, message: "`tag_feas` " + err.Error()}
		}
	}

	chunkID := common.ChunkID(req.DocumentID, req.Content)
	indexName := fmt.Sprintf("multirag_%s", kb.TenantID)
	contentLtks, err := s.tokenize(req.Content)
	if err != nil {
		return nil, writeChunkError{code: common.CodeServerError, message: fmt.Sprintf("tokenize content: %v", err)}
	}
	contentSmLtks, err := s.fineGrainedTokenize(contentLtks)
	if err != nil {
		return nil, writeChunkError{code: common.CodeServerError, message: fmt.Sprintf("tokenize content fine-grained: %v", err)}
	}
	importantTks, err := s.tokenize(strings.Join(req.ImportantKeywords, " "))
	if err != nil {
		return nil, writeChunkError{code: common.CodeServerError, message: fmt.Sprintf("tokenize important keywords: %v", err)}
	}
	questionKwd := filterTrimmedStrings(req.Questions)
	questionTks, err := s.tokenize(strings.Join(req.Questions, "\n"))
	if err != nil {
		return nil, writeChunkError{code: common.CodeServerError, message: fmt.Sprintf("tokenize questions: %v", err)}
	}

	now := time.Now()
	docName := ""
	if doc.Name != nil {
		docName = *doc.Name
	}
	importantKeywords := req.ImportantKeywords
	if importantKeywords == nil {
		importantKeywords = []string{}
	}

	chunkData := map[string]interface{}{
		"id": chunkID, "available_int": 1,
		"content_with_weight":  req.Content,
		"content_ltks":         contentLtks,
		"content_sm_ltks":      contentSmLtks,
		"important_kwd":        importantKeywords,
		"important_tks":        importantTks,
		"question_kwd":         questionKwd,
		"question_tks":         questionTks,
		"create_time":          now.Format("2006-01-02 15:04:05"),
		"create_timestamp_flt": float64(now.UnixNano()) / float64(time.Second),
		"kb_id":                req.DatasetID,
		"doc_type_kwd":         "text",
		"docnm_kwd":            docName,
		"doc_id":               req.DocumentID,
	}
	if req.TagKwd != nil {
		chunkData["tag_kwd"] = req.TagKwd
	}
	if tagFeas != nil {
		chunkData["tag_feas"] = tagFeas
	}

	var imageBinary []byte
	if req.ImageBase64 != nil {
		imageBinary, err = decodeChunkImageBase64(*req.ImageBase64)
		if err != nil {
			return nil, writeChunkError{code: common.CodeDataError, message: err.Error()}
		}
		chunkData["img_id"] = fmt.Sprintf("%s-%s", req.DatasetID, chunkID)
		chunkData["doc_type_kwd"] = "image"
	}

	embeddingModel, err := s.getEmbeddingModel(ctx, kb)
	if err != nil {
		return nil, writeChunkError{code: common.CodeServerError, message: fmt.Sprintf("get embedding model: %v", err)}
	}
	embeddingText := req.Content
	if len(questionKwd) > 0 {
		embeddingText = strings.Join(questionKwd, "\n")
	}
	embeddings, err := embeddingModel.Embed(ctx, []string{docName, embeddingText})
	if err != nil {
		return nil, writeChunkError{code: common.CodeServerError, message: fmt.Sprintf("encode chunk embedding: %v", err)}
	}
	if len(embeddings) != 2 {
		return nil, writeChunkError{code: common.CodeServerError, message: fmt.Sprintf("unexpected embedding count: %d", len(embeddings))}
	}
	mergedVec, err := mergeChunkEmbeddings(embeddings[0].Embedding, embeddings[1].Embedding)
	if err != nil {
		return nil, writeChunkError{code: common.CodeServerError, message: err.Error()}
	}
	chunkData[fmt.Sprintf("q_%d_vec", len(mergedVec))] = mergedVec

	// Lock the same image throughout snapshot, index write and any recovery.
	// SQL row locks serialize same-document writes across server processes.
	lockKey := kb.ID + "/" + chunkID
	lock := acquireChunkImageMergeLock(lockKey)
	lock.mu.Lock()
	defer func() { lock.mu.Unlock(); releaseChunkImageMergeLock(lockKey) }()
	if err = ctx.Err(); err != nil {
		return nil, err
	}
	owned, cancel := context.WithTimeout(context.WithoutCancel(ctx), 600*time.Second)
	defer cancel()
	err = dao.DB.WithContext(owned).Transaction(func(tx *gorm.DB) (writeErr error) {
		var current entity.Document
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=? AND kb_id=? AND status='1'", doc.ID, kb.ID).Take(&current).Error; err != nil {
			if errors.Is(err, gorm.ErrRecordNotFound) {
				return denied
			}
			return err
		}
		var currentKB entity.Knowledgebase
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=? AND status='1'", kb.ID).Take(&currentKB).Error; err != nil {
			return err
		}
		if currentKB.TenantID != kb.TenantID || currentKB.EmbdID != kb.EmbdID || !reflect.DeepEqual(currentKB.TenantEmbdID, kb.TenantEmbdID) || !reflect.DeepEqual(current.Name, doc.Name) || (currentKB.CreatedBy != userID && currentKB.Permission != "team") {
			return denied
		}
		var membership entity.UserTenant
		if err := tx.Clauses(clause.Locking{Strength: "SHARE"}).Where("tenant_id=? AND user_id=? AND status='1' AND role IN ?", kb.TenantID, userID, []string{"owner", "admin", "normal"}).Take(&membership).Error; err != nil {
			return denied
		}
		var tenant entity.Tenant
		if err := tx.Clauses(clause.Locking{Strength: "SHARE"}).Where("id=? AND status='1'", kb.TenantID).Take(&tenant).Error; err != nil {
			return denied
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		exists, err := s.docEngine.ChunkStoreExists(ctx, indexName, kb.ID)
		if err != nil {
			return err
		}
		if !exists {
			if err = s.docEngine.CreateChunkStore(ctx, indexName, kb.ID, len(mergedVec), doc.ParserID); err != nil {
				return err
			}
		}
		read := s.docEngine.GetChunk
		if management, ok := s.docEngine.(engine.ManagementChunkReader); ok {
			read = management.GetChunkForManagement
		}
		stored, err := read(ctx, indexName, chunkID, []string{kb.ID})
		if err != nil {
			return err
		}
		previous, ok := stored.(map[string]any)
		if stored != nil {
			scopes, _, scopeErr := types.ConditionValues(previous["kb_id"])
			if !ok || scopeErr != nil || len(scopes) != 1 || scopes[0] != kb.ID || previous["doc_id"] != doc.ID || previous["id"] != chunkID {
				return denied
			}
			if imgID, ok := previous["img_id"].(string); ok && imgID != "" && imageBinary == nil {
				chunkData["img_id"] = imgID
				chunkData["doc_type_kwd"] = "image"
			}
			if available, present := previous["available_int"]; present {
				chunkData["available_int"] = available
			}
		}
		var store chunkImageStore
		var oldImage []byte
		var imageAttempted, indexAttempted bool
		defer func() {
			if writeErr == nil {
				return
			}
			cleanup, stop := context.WithTimeout(context.Background(), 30*time.Second)
			defer stop()
			if indexAttempted {
				if previous == nil {
					_, rollbackErr := s.docEngine.DeleteChunks(cleanup, map[string]any{"id": chunkID, "doc_id": doc.ID}, indexName, kb.ID)
					if rollbackErr != nil {
						writeErr = errors.Join(writeErr, rollbackErr)
					}
				} else {
					delete(previous, "_id")
					failed, rollbackErr := s.docEngine.InsertChunks(cleanup, []map[string]any{previous}, indexName, kb.ID)
					if rollbackErr != nil || len(failed) > 0 {
						writeErr = errors.Join(writeErr, errors.New("chunk restoration failed"), rollbackErr)
					}
				}
			}
			if imageAttempted {
				var rollbackErr error
				if oldImage != nil {
					rollbackErr = putVerifiedChunkImage(cleanup, store, kb.ID, chunkID, oldImage)
				} else {
					rollbackErr = store.RemoveContext(cleanup, kb.ID, chunkID)
					present, checkErr := store.ObjectExistsContext(cleanup, kb.ID, chunkID)
					if checkErr != nil || present {
						rollbackErr = errors.Join(rollbackErr, errors.New("unconfirmed image removal"), checkErr)
					}
				}
				if rollbackErr != nil {
					writeErr = errors.Join(writeErr, errors.New("chunk image restoration failed"), rollbackErr)
				}
			}
		}()
		if imageBinary != nil {
			store, ok = storage.GetStorageFactory().GetStorage().(chunkImageStore)
			if !ok {
				return errors.New("image storage verification unavailable")
			}
			present, err := store.ObjectExistsContext(ctx, kb.ID, chunkID)
			if err != nil {
				return err
			}
			if present {
				if previous == nil || previous["img_id"] != kb.ID+"-"+chunkID {
					return errors.New("unassociated image object already exists")
				}
				oldImage, err = store.GetContext(ctx, kb.ID, chunkID)
				if err != nil || len(oldImage) == 0 {
					return errors.New("unable to read previous image")
				}
			}
			if oldImage != nil {
				imageBinary, err = mergeChunkImages(oldImage, imageBinary)
				if err != nil {
					return err
				}
			}
			imageAttempted = true
			if err = putVerifiedChunkImage(owned, store, kb.ID, chunkID, imageBinary); err != nil {
				return err
			}
		}
		indexAttempted = true
		failed, err := s.docEngine.InsertChunks(owned, []map[string]any{chunkData}, indexName, kb.ID)
		if err != nil {
			return err
		}
		if len(failed) != 0 {
			return errors.New("chunk insertion was not acknowledged")
		}
		if previous != nil {
			return nil
		}
		return s.incrementChunkStats(tx, doc.ID, kb.ID, int64(s.numTokens(req.Content)), 1, 0)
	})
	if err != nil {
		return nil, err
	}
	renamedChunk := map[string]interface{}{
		"id":                 chunkID,
		"content":            req.Content,
		"document_id":        req.DocumentID,
		"document":           docName,
		"important_keywords": importantKeywords,
		"questions":          questionKwd,
		"dataset_id":         req.DatasetID,
		"create_timestamp":   chunkData["create_timestamp_flt"],
		"doc_type_kwd":       chunkData["doc_type_kwd"],
		"create_time":        chunkData["create_time"],
	}
	if req.TagKwd != nil {
		renamedChunk["tag_kwd"] = req.TagKwd
	}
	if imgID, ok := chunkData["img_id"]; ok {
		renamedChunk["image_id"] = imgID
	}

	return &service.AddChunkResponse{Chunk: renamedChunk}, nil
}

type writeChunkError struct {
	code    common.ErrorCode
	message string
}

func (e writeChunkError) Error() string {
	return e.message
}

func (e writeChunkError) Code() common.ErrorCode {
	return e.code
}

func validateTagFeatures(raw interface{}) (map[string]float64, error) {
	parsed, ok := raw.(map[string]interface{})
	if !ok {
		return nil, fmt.Errorf("must be an object mapping string tags to finite numeric scores greater than 0")
	}
	cleaned := make(map[string]float64, len(parsed))
	for key, value := range parsed {
		key = strings.TrimSpace(key)
		if key == "" {
			return nil, fmt.Errorf("keys must be non-empty strings")
		}
		var numeric float64
		switch typed := value.(type) {
		case float64:
			numeric = typed
		case float32:
			numeric = float64(typed)
		case int:
			numeric = float64(typed)
		case int8:
			numeric = float64(typed)
		case int16:
			numeric = float64(typed)
		case int32:
			numeric = float64(typed)
		case int64:
			numeric = float64(typed)
		default:
			return nil, fmt.Errorf("values must be finite numbers greater than 0")
		}
		if math.IsNaN(numeric) || math.IsInf(numeric, 0) || numeric <= 0 {
			return nil, fmt.Errorf("values must be finite numbers greater than 0")
		}
		cleaned[key] = numeric
	}
	return cleaned, nil
}

func decodeChunkImageBase64(raw string) ([]byte, error) {
	if strings.TrimSpace(raw) == "" {
		return nil, fmt.Errorf("`image_base64` must be a non-empty string")
	}
	imageBinary, err := base64.StdEncoding.Strict().DecodeString(raw)
	if err != nil || strings.ContainsAny(raw, "\r\n") {
		return nil, fmt.Errorf("Invalid `image_base64`")
	}
	if len(imageBinary) == 0 {
		return nil, fmt.Errorf("`image_base64` is empty")
	}
	cfg, _, err := image.DecodeConfig(bytes.NewReader(imageBinary))
	if err != nil || cfg.Width < 1 || cfg.Height < 1 || cfg.Width > (20<<20)/cfg.Height {
		return nil, fmt.Errorf("Invalid `image_base64`")
	}
	if _, _, err = image.Decode(bytes.NewReader(imageBinary)); err != nil {
		return nil, fmt.Errorf("Invalid `image_base64`")
	}
	return imageBinary, nil
}

func mergeChunkEmbeddings(a, b []float64) ([]float64, error) {
	if len(a) == 0 || len(b) == 0 || len(a) != len(b) {
		return nil, fmt.Errorf("unexpected embedding dimensions")
	}
	merged := make([]float64, len(a))
	for i := range a {
		merged[i] = 0.1*a[i] + 0.9*b[i]
		if math.IsNaN(merged[i]) || math.IsInf(merged[i], 0) {
			return nil, fmt.Errorf("nonfinite embedding")
		}
	}
	return merged, nil
}

func filterTrimmedStrings(values []string) []string {
	filtered := make([]string, 0, len(values))
	for _, value := range values {
		trimmed := strings.TrimSpace(value)
		if trimmed != "" {
			filtered = append(filtered, trimmed)
		}
	}
	return filtered
}

func (s *ChunkService) tokenize(text string) (string, error) {
	if s.tokenizeFunc != nil {
		return s.tokenizeFunc(text)
	}
	return tokenizer.Tokenize(text)
}

func (s *ChunkService) fineGrainedTokenize(text string) (string, error) {
	if s.fineGrainedTokenizeFunc != nil {
		return s.fineGrainedTokenizeFunc(text)
	}
	return tokenizer.FineGrainedTokenize(text)
}

func (s *ChunkService) numTokens(text string) int {
	if s.numTokensFunc != nil {
		return s.numTokensFunc(text)
	}
	return tokenizer.NumTokensFromString(text)
}

func (s *ChunkService) getEmbeddingModel(ctx context.Context, kb *entity.Knowledgebase) (*models.EmbeddingModel, error) {
	if s.getEmbeddingModelFunc != nil {
		return s.getEmbeddingModelFunc(ctx, kb)
	}
	if kb.TenantEmbdID != nil {
		return s.models.GetEmbeddingModelByIDWithContext(ctx, kb.TenantID, *kb.TenantEmbdID)
	}
	return s.models.GetEmbeddingModel(ctx, kb.TenantID, kb.EmbdID)
}

func (s *ChunkService) incrementChunkStats(tx *gorm.DB, docID, kbID string, tokenNum, chunkNum int64, duration float64) error {
	result := tx.Model(&entity.Document{}).
		Where("id = ? AND kb_id = ?", docID, kbID).
		Updates(map[string]interface{}{
			"token_num":        gorm.Expr("token_num + ?", tokenNum),
			"chunk_num":        gorm.Expr("chunk_num + ?", chunkNum),
			"process_duration": gorm.Expr("process_duration + ?", duration),
		})
	if result.Error != nil {
		return result.Error
	}
	if result.RowsAffected == 0 {
		return fmt.Errorf("document not found")
	}

	result = tx.Model(&entity.Knowledgebase{}).
		Where("id = ?", kbID).
		Updates(map[string]interface{}{
			"token_num": gorm.Expr("token_num + ?", tokenNum),
			"chunk_num": gorm.Expr("chunk_num + ?", chunkNum),
		})
	if result.Error != nil {
		return result.Error
	}
	if result.RowsAffected == 0 {
		return fmt.Errorf("knowledgebase not found")
	}
	return nil
}

type chunkImageStore interface {
	storage.Storage
	storage.ContextReader
	ObjectExistsContext(context.Context, string, string) (bool, error)
	RemoveContext(context.Context, string, string, ...string) error
}

func putVerifiedChunkImage(ctx context.Context, store chunkImageStore, bucket, key string, data []byte) error {
	if err := store.Put(bucket, key, data); err != nil {
		return err
	}
	observed, err := store.GetContext(ctx, bucket, key)
	if err != nil || !bytes.Equal(data, observed) {
		return errors.New("chunk image write could not be verified")
	}
	return nil
}

func mergeChunkImages(oldBinary, imageBinary []byte) ([]byte, error) {
	cfg, _, err := image.DecodeConfig(bytes.NewReader(oldBinary))
	if err != nil || cfg.Width < 1 || cfg.Height < 1 || cfg.Width > (20<<20)/cfg.Height {
		return nil, errors.New("invalid existing image")
	}
	oldImage, _, err := image.Decode(bytes.NewReader(oldBinary))
	if err != nil {
		return nil, err
	}
	newImage, _, err := image.Decode(bytes.NewReader(imageBinary))
	if err != nil {
		return nil, err
	}
	oldBounds, newBounds := oldImage.Bounds(), newImage.Bounds()
	width := oldBounds.Dx()
	if newBounds.Dx() > width {
		width = newBounds.Dx()
	}
	height := oldBounds.Dy() + newBounds.Dy()
	if width > (20<<20)/height {
		return nil, errors.New("merged image too large")
	}
	combined := image.NewRGBA(image.Rect(0, 0, width, height))
	draw.Draw(combined, combined.Bounds(), &image.Uniform{C: color.White}, image.Point{}, draw.Src)
	draw.Draw(combined, oldBounds, oldImage, oldBounds.Min, draw.Src)
	draw.Draw(combined, image.Rect(0, oldBounds.Dy(), newBounds.Dx(), oldBounds.Dy()+newBounds.Dy()), newImage, newBounds.Min, draw.Src)

	var buf bytes.Buffer
	if err := jpeg.Encode(&buf, combined, nil); err != nil {
		return nil, err
	}
	return buf.Bytes(), nil
}

func acquireChunkImageMergeLock(key string) *chunkImageMergeLock {
	chunkImageMergeLocks.Lock()
	defer chunkImageMergeLocks.Unlock()

	lock := chunkImageMergeLocks.locks[key]
	if lock == nil {
		lock = &chunkImageMergeLock{}
		chunkImageMergeLocks.locks[key] = lock
	}
	lock.refs++
	return lock
}

func releaseChunkImageMergeLock(key string) {
	chunkImageMergeLocks.Lock()
	defer chunkImageMergeLocks.Unlock()

	lock := chunkImageMergeLocks.locks[key]
	if lock == nil {
		return
	}
	lock.refs--
	if lock.refs == 0 {
		delete(chunkImageMergeLocks.locks, key)
	}
}

// StopParsing uses the same authorization and cancellation protocol as document updates.
func (s *ChunkService) StopParsing(ctx context.Context, userID, datasetID string, req service.StopParsingRequest) (*service.StopParsingResponse, common.ErrorCode, error) {
	return docsvc.NewDocumentService(s.docEngine).StopParsing(ctx, userID, datasetID, req)
}
