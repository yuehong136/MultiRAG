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
	"archive/zip"
	"bytes"
	"encoding/csv"
	"encoding/xml"
	"github.com/cespare/xxhash/v2"
	"github.com/google/uuid"
	"io"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/service"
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

const (
	maximumPageNumber     = 100000
	maximumTaskPageNumber = int64(100000000)
)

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
	binary, err := service.NewDocumentFileService().ReadObject(ctx, bucket, objectName)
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
	binary, err := service.NewDocumentFileService().ReadObject(ctx, bucket, objectName)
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

func (s *ChunkService) Parse(ctx context.Context, userID, datasetID string, req *service.ParseFileRequest) (map[string]any, common.ErrorCode, error) {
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
	if _, err := service.AuthorizeDocumentDelete(db, datasetID, userID, false); err != nil {
		if errors.Is(err, service.ErrDocumentDeleteForbidden) {
			return nil, common.CodeOperatingError, service.ErrDatasetAccessDenied
		}
		return nil, common.CodeServerError, errors.New("Document authorization unavailable")
	}
	code := common.CodeServerError
	var history []map[string]any
	var base, firstTaskID string
	var deleteAttempted bool
	err := db.Transaction(func(tx *gorm.DB) error {
		docs, existingTasks, err := service.LockedDeleteDocuments(tx, datasetID, ids)
		if err != nil {
			if errors.Is(err, service.ErrDocumentDeleteForbidden) {
				code = common.CodeDataError
				return errors.New("Documents not found in dataset")
			}
			return err
		}
		kb, err := service.AuthorizeDocumentDelete(tx, datasetID, userID, true)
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
		files := service.NewDocumentFileService(tx)
		var tasks []*entity.Task
		var streams []string
		var messages []map[string]any
		var tokens, chunks int64
		for _, doc := range docs {
			bucket, key, err := files.GetDocumentStorageAddress(ctx, &doc)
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
		for start := 0; start < len(ids); start += service.DocumentDeletePageSize {
			part := ids[start:min(start+service.DocumentDeletePageSize, len(ids))]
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
				docs, _, err := service.LockedDeleteDocuments(tx, datasetID, ids)
				if err != nil {
					return err
				}
				if _, err := service.AuthorizeDocumentDelete(tx, datasetID, userID, true); err != nil {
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
		page, err := s.docEngine.Search(ctx, &types.SearchRequest{IndexNames: []string{base}, KbIDs: []string{kb}, Filter: map[string]any{"doc_id": ids}, SelectFields: []string{"*"}, Limit: service.DocumentDeletePageSize, Offset: offset, OrderBy: (&types.OrderByExpr{}).Asc("id"), IncludeUnavailable: true})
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
