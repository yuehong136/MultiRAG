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
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"math/big"
	"mime/multipart"
	"net/http"
	"net/url"
	"path/filepath"
	"reflect"
	"regexp"
	"slices"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	redisengine "multirag/internal/engine/redis"
	"multirag/internal/engine/types"
	"multirag/internal/entity"
	"multirag/internal/server"
	"multirag/internal/storage"
	"multirag/internal/tokenizer"
	"multirag/internal/utility"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
)

// DocumentService document service
type DocumentService struct {
	deletion    *DocumentDeleteService
	stopping    *DocumentStopService
	db          *gorm.DB
	documentDAO *dao.DocumentDAO
	kbDAO       *dao.KnowledgebaseDAO
	docEngine   engine.DocEngine
	engineType  server.EngineType
	metadataSvc *MetadataService
}

// NewDocumentService create document service
func NewDocumentService(documentEngines ...engine.DocEngine) *DocumentService {
	store := engine.Get()
	if len(documentEngines) > 0 {
		store = documentEngines[0]
	}
	engineType := documentEngineType(store)
	return &DocumentService{
		db:          dao.DB,
		documentDAO: dao.NewDocumentDAO(),
		kbDAO:       dao.NewKnowledgebaseDAO(),
		docEngine:   store,
		engineType:  engineType,
		metadataSvc: &MetadataService{kbDAO: dao.NewKnowledgebaseDAO(), docEngine: store},
	}
}

// CreateDocumentRequest create document request
type CreateDocumentRequest struct {
	Name      string `json:"name" binding:"required"`
	KbID      string `json:"kb_id" binding:"required"`
	ParserID  string `json:"parser_id" binding:"required"`
	CreatedBy string `json:"-"`
	Type      string `json:"type"`
	Source    string `json:"source"`
}

// UpdateDocumentRequest update document request
type UpdateDocumentRequest struct {
	Name        *string  `json:"name"`
	Run         *string  `json:"run"`
	TokenNum    *int64   `json:"token_num"`
	ChunkNum    *int64   `json:"chunk_num"`
	Progress    *float64 `json:"progress"`
	ProgressMsg *string  `json:"progress_msg"`
}

// DocumentResponse document response
type DocumentResponse struct {
	ID              string  `json:"id"`
	Name            *string `json:"name,omitempty"`
	KbID            string  `json:"kb_id"`
	ParserID        string  `json:"parser_id"`
	PipelineID      *string `json:"pipeline_id,omitempty"`
	Type            string  `json:"type"`
	SourceType      string  `json:"source_type"`
	CreatedBy       string  `json:"created_by"`
	Location        *string `json:"location,omitempty"`
	Size            int64   `json:"size"`
	TokenNum        int64   `json:"token_num"`
	ChunkNum        int64   `json:"chunk_num"`
	Progress        float64 `json:"progress"`
	ProgressMsg     *string `json:"progress_msg,omitempty"`
	ProcessDuration float64 `json:"process_duration"`
	Suffix          string  `json:"suffix"`
	Run             *string `json:"run,omitempty"`
	Status          *string `json:"status,omitempty"`
	CreatedAt       string  `json:"created_at"`
	UpdatedAt       string  `json:"updated_at"`
}

// CreateDocument registers a document without an uploaded object.
func (s *DocumentService) CreateDocument(ctx context.Context, req *CreateDocumentRequest) (*entity.Document, error) {
	if req == nil || strings.TrimSpace(req.Name) == "" {
		return nil, errors.New("invalid document name")
	}
	kb, err := s.readableMetadataKB(ctx, req.KbID, req.CreatedBy)
	if err != nil {
		return nil, err
	}
	doc := s.newDatasetDocument(kb, req.CreatedBy, req.Name, "", req.Type, nil, req.Source, 0, nil)
	doc.ParserID = req.ParserID
	if err := s.insertDocument(ctx, kb, doc, nil, true); err != nil {
		return nil, err
	}
	return doc, nil
}

// GetDocumentByID get document by ID
func (s *DocumentService) GetDocumentByID(ctx context.Context, userID, id string) (*DocumentResponse, error) {
	var document entity.Document
	if err := s.documentDAO.ReadableDocuments(ctx, userID).Where("id = ?", id).Take(&document).Error; err != nil {
		return nil, err
	}
	return s.toResponse(&document), nil
}

// UpdateDocument only allows the authenticated dataset owner to mutate a document.
func (s *DocumentService) UpdateDocument(ctx context.Context, userID, id string, req *UpdateDocumentRequest) error {
	changes := map[string]any{}
	if req.Name != nil {
		changes["name"] = *req.Name
	}
	if req.Run != nil {
		changes["run"] = *req.Run
	}
	if req.TokenNum != nil {
		changes["token_num"] = *req.TokenNum
	}
	if req.ChunkNum != nil {
		changes["chunk_num"] = *req.ChunkNum
	}
	if req.Progress != nil {
		changes["progress"] = *req.Progress
	}
	if req.ProgressMsg != nil {
		changes["progress_msg"] = *req.ProgressMsg
	}
	if len(changes) == 0 {
		return ErrInvalidChunkScope
	}
	err := s.documentDAO.UpdateOwnedDocument(ctx, userID, id, changes)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return ErrDatasetAccessDenied
	}
	return err
}

// SetDocumentDeleteService supplies explicit lifecycle dependencies before serving.
func (s *DocumentService) SetDocumentDeleteService(deletion *DocumentDeleteService) {
	s.deletion = deletion
}

func (s *DocumentService) DeleteDocuments(ctx context.Context, datasetID, userID string, ids []string, deleteAll bool) (int, error) {
	if s.deletion != nil {
		return s.deletion.DeleteDocuments(ctx, datasetID, userID, ids, deleteAll)
	}
	client := redisengine.Get()
	if client == nil {
		return 0, ErrDocumentDeleteRetryable
	}
	deletion := NewDocumentDeleteService(s.db, client.GetClient(), s.docEngine, storage.GetStorageFactory().GetStorage(), s.engineType)
	return deletion.DeleteDocuments(ctx, datasetID, userID, ids, deleteAll)
}

// ListDocuments list documents
func (s *DocumentService) ListDocuments(ctx context.Context, userID string, page, pageSize int) ([]*DocumentResponse, int64, error) {
	offset := (page - 1) * pageSize
	var documents []*entity.Document
	var total int64
	scope := s.documentDAO.ReadableDocuments(ctx, userID)
	if err := scope.Count(&total).Error; err != nil {
		return nil, 0, err
	}
	if err := scope.Order("id").Offset(offset).Limit(pageSize).Find(&documents).Error; err != nil {
		return nil, 0, err
	}

	responses := make([]*DocumentResponse, len(documents))
	for i, doc := range documents {
		responses[i] = s.toResponse(doc)
	}

	return responses, total, nil
}

// toResponse convert entity.Document to DocumentResponse
func (s *DocumentService) toResponse(doc *entity.Document) *DocumentResponse {
	createdAt := ""
	if doc.CreateTime != nil {
		createdAt = entity.TimeFromTimestamp(*doc.CreateTime).Format("2006-01-02 15:04:05")
	}
	updatedAt := ""
	if doc.UpdateTime != nil {
		updatedAt = entity.TimeFromTimestamp(*doc.UpdateTime).Format("2006-01-02 15:04:05")
	}
	return &DocumentResponse{
		ID:              doc.ID,
		Name:            doc.Name,
		KbID:            doc.KbID,
		ParserID:        doc.ParserID,
		PipelineID:      doc.PipelineID,
		Type:            doc.Type,
		SourceType:      doc.SourceType,
		CreatedBy:       doc.CreatedBy,
		Location:        doc.Location,
		Size:            doc.Size,
		TokenNum:        doc.TokenNum,
		ChunkNum:        doc.ChunkNum,
		Progress:        doc.Progress,
		ProgressMsg:     doc.ProgressMsg,
		ProcessDuration: doc.ProcessDuration,
		Suffix:          doc.Suffix,
		Run:             doc.Run,
		Status:          doc.Status,
		CreatedAt:       createdAt,
		UpdatedAt:       updatedAt,
	}
}

// ListDocumentsByKBID reads only active documents after fresh actor/dataset authorization.
func (s *DocumentService) ListDocumentsByKBID(ctx context.Context, kbID, userID string, page, pageSize int) ([]*DocumentResponse, int64, error) {
	if _, err := s.readableMetadataKB(ctx, kbID, userID); err != nil {
		return nil, 0, err
	}
	if page < 1 || pageSize < 1 || pageSize > 100 {
		return nil, 0, ErrInvalidChunkScope
	}
	query := s.db.WithContext(ctx).Model(&entity.Document{}).Where("kb_id=? AND status=?", kbID, string(entity.StatusValid))
	var total int64
	if err := query.Count(&total).Error; err != nil {
		return nil, 0, err
	}
	var documents []entity.Document
	if err := query.Order("id").Offset((page - 1) * pageSize).Limit(pageSize).Find(&documents).Error; err != nil {
		return nil, 0, err
	}
	responses := make([]*DocumentResponse, 0, len(documents))
	for i := range documents {
		responses = append(responses, s.toResponse(&documents[i]))
	}
	return responses, total, ctx.Err()
}

// readableMetadataKB uses the DAO's active tenant/membership predicate and checks
// the current actor's account state before any metadata index is read.
func (s *DocumentService) readableMetadataKB(ctx context.Context, kbID, userID string) (*entity.Knowledgebase, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if strings.TrimSpace(kbID) == "" || strings.TrimSpace(userID) == "" {
		return nil, ErrDatasetAccessDenied
	}
	if s.db == nil || s.kbDAO == nil {
		return nil, fmt.Errorf("metadata SQL is unavailable")
	}
	kb, err := s.kbDAO.GetReadableByID(ctx, kbID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, err
	}
	var actor entity.User
	err = s.db.WithContext(ctx).Select("id").Where("id=? AND status=? AND is_active=?", userID, string(entity.StatusValid), true).Take(&actor).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, err
	}
	if kb.ID != kbID || strings.TrimSpace(kb.TenantID) == "" {
		return nil, fmt.Errorf("metadata dataset identity is missing")
	}
	return kb, nil
}

// scopedMetadataRows validates the complete SQL document selection before the
// index call and checks every returned row before decoding any metadata.
func (s *DocumentService) scopedMetadataRows(ctx context.Context, kb *entity.Knowledgebase, docIDs []string) ([]map[string]interface{}, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if docIDs != nil && len(docIDs) == 0 {
		return []map[string]interface{}{}, nil
	}
	query := s.db.WithContext(ctx).Model(&entity.Document{}).Where("kb_id=? AND status=?", kb.ID, string(entity.StatusValid))
	selected := map[string]bool{}
	if docIDs != nil {
		for _, id := range docIDs {
			if strings.TrimSpace(id) == "" {
				return nil, ErrInvalidChunkScope
			}
			selected[id] = true
		}
		query = query.Where("id IN ?", docIDs)
	}
	var activeIDs []string
	if err := query.Order("id").Pluck("id", &activeIDs).Error; err != nil {
		return nil, err
	}
	if docIDs != nil && len(activeIDs) != len(selected) {
		return nil, ErrChunkNotFound
	}
	if len(activeIDs) == 0 {
		return []map[string]interface{}{}, nil
	}
	allowed := make(map[string]bool, len(activeIDs))
	for _, id := range activeIDs {
		allowed[id] = true
	}
	if s.metadataSvc == nil {
		return nil, fmt.Errorf("document metadata service is unavailable")
	}
	var found *SearchMetadataResult
	var err error
	if docIDs == nil {
		// Keep the metadata directory's complete paged scan for an all-documents
		// request. SQL's active selection filters stale directory rows below.
		found, err = s.metadataSvc.SearchMetadataByKBsContext(ctx, []string{kb.ID}, 1000)
	} else {
		found, err = s.metadataSvc.SearchMetadataContext(ctx, kb.ID, kb.TenantID, activeIDs, len(activeIDs))
	}
	if err != nil {
		return nil, err
	}
	if found == nil {
		return nil, fmt.Errorf("document metadata result is unavailable")
	}
	rows := make([]map[string]interface{}, 0, len(found.Chunks))
	seen := map[string]bool{}
	for _, row := range found.Chunks {
		id, ok := row["id"].(string)
		if !ok || id == "" || row["kb_id"] != kb.ID || seen[id] {
			return nil, fmt.Errorf("document metadata scope mismatch")
		}
		seen[id] = true
		if !allowed[id] {
			if docIDs == nil {
				continue
			}
			return nil, fmt.Errorf("document metadata scope mismatch")
		}
		fields, err := decodeDocumentMetadata(row["meta_fields"])
		if err != nil {
			return nil, err
		}
		rows = append(rows, map[string]interface{}{"id": id, "kb_id": kb.ID, "meta_fields": fields})
	}
	return rows, ctx.Err()
}

// GetMetadataSummaryRequest request for metadata summary
type GetMetadataSummaryRequest struct {
	KBID   string   `json:"kb_id" binding:"required"`
	DocIDs []string `json:"doc_ids"`
}

// GetMetadataSummaryResponse response for metadata summary
type GetMetadataSummaryResponse struct {
	Summary map[string]interface{} `json:"summary"`
}

// GetMetadataSummary authorizes the full selection and preserves nil versus empty.
func (s *DocumentService) GetMetadataSummary(ctx context.Context, kbID, userID string, docIDs []string) (map[string]interface{}, error) {
	kb, err := s.readableMetadataKB(ctx, kbID, userID)
	if err != nil {
		return nil, err
	}
	rows, err := s.scopedMetadataRows(ctx, kb, docIDs)
	if err != nil {
		return nil, err
	}
	return aggregateMetadata(rows), nil
}

// metadataScope authorizes SQL identities before touching the document engine.
func (s *DocumentService) metadataScope(ctx context.Context, docID, userID string) (*entity.Document, *entity.Knowledgebase, error) {
	if strings.TrimSpace(docID) == "" {
		return nil, nil, ErrInvalidChunkScope
	}
	var doc entity.Document
	err := s.db.WithContext(ctx).Where("id = ? AND status = ?", docID, string(entity.StatusValid)).First(&doc).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, nil, ErrChunkNotFound
	}
	if err != nil {
		return nil, nil, err
	}
	kb, err := s.readableMetadataKB(ctx, doc.KbID, userID)
	if err != nil {
		return nil, nil, err
	}
	if s.docEngine == nil || strings.TrimSpace(kb.TenantID) == "" {
		return nil, nil, fmt.Errorf("document engine or tenant identity is missing")
	}
	return &doc, kb, nil
}

// SetDocumentMetadata merges keys after SQL authorization.
func (s *DocumentService) SetDocumentMetadata(ctx context.Context, docID, userID string, meta map[string]interface{}) error {
	doc, kb, err := s.metadataScope(ctx, docID, userID)
	if err != nil {
		return err
	}
	return s.docEngine.UpdateMetadata(ctx, doc.ID, kb.ID, meta, kb.TenantID)
}

// DeleteDocumentMetadata uses nil only for an omitted keys selection. An explicit
// empty selection is rejected before SQL or storage and never deletes the row.
func (s *DocumentService) DeleteDocumentMetadata(ctx context.Context, docID, userID string, keys []string) error {
	if keys != nil {
		if err := types.ValidateMetadataKeys(keys); err != nil {
			return fmt.Errorf("%w: %v", ErrInvalidChunkScope, err)
		}
	}
	doc, kb, err := s.metadataScope(ctx, docID, userID)
	if err != nil {
		return err
	}
	if keys != nil {
		return s.docEngine.DeleteMetadataKeys(ctx, doc.ID, kb.ID, keys, kb.TenantID)
	}
	_, err = s.docEngine.DeleteMetadata(ctx, map[string]interface{}{"id": doc.ID, "kb_id": kb.ID}, kb.TenantID)
	return err
}

// GetDocumentMetadataByID validates an active exact-KB document before index access.
func (s *DocumentService) GetDocumentMetadataByID(ctx context.Context, docID, userID string) (map[string]interface{}, error) {
	doc, kb, err := s.metadataScope(ctx, docID, userID)
	if err != nil {
		return nil, err
	}
	rows, err := s.scopedMetadataRows(ctx, kb, []string{doc.ID})
	if err != nil {
		return nil, err
	}
	if len(rows) == 0 {
		return map[string]interface{}{}, nil
	}
	return rows[0]["meta_fields"].(map[string]interface{}), nil
}

// GetMetadataByKBs authorizes every dataset before reading the first index.
func (s *DocumentService) GetMetadataByKBs(ctx context.Context, userID string, kbIDs []string) (map[string]interface{}, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	kbs := make([]*entity.Knowledgebase, 0, len(kbIDs))
	seen := map[string]bool{}
	for _, id := range kbIDs {
		if seen[id] {
			continue
		}
		kb, err := s.readableMetadataKB(ctx, id, userID)
		if err != nil {
			return nil, err
		}
		seen[id] = true
		kbs = append(kbs, kb)
	}
	flattened := map[string]map[string][]string{}
	for _, kb := range kbs {
		rows, err := s.scopedMetadataRows(ctx, kb, nil)
		if err != nil {
			return nil, err
		}
		for _, row := range rows {
			docID := row["id"].(string)
			for field, raw := range row["meta_fields"].(map[string]interface{}) {
				if field == "kb_id" || field == "id" {
					continue
				}
				if flattened[field] == nil {
					flattened[field] = map[string][]string{}
				}
				values, ok := raw.([]interface{})
				if !ok {
					values = []interface{}{raw}
					if list, ok := raw.([]string); ok {
						values = make([]interface{}, len(list))
						for i, value := range list {
							values[i] = value
						}
					}
				}
				for _, value := range values {
					if value != nil {
						label := fmt.Sprintf("%v", value)
						flattened[field][label] = append(flattened[field][label], docID)
					}
				}
			}
		}
	}
	result := map[string]interface{}{}
	for field, values := range flattened {
		result[field] = values
	}
	return result, ctx.Err()
}

// valueInfo holds count and order of first appearance
type valueInfo struct {
	count      int
	firstOrder int
}

// aggregateMetadata aggregates metadata from search results
func aggregateMetadata(chunks []map[string]interface{}) map[string]interface{} {
	// summary: map[fieldName]map[value]valueInfo
	summary := make(map[string]map[string]valueInfo)
	typeCounter := make(map[string]map[string]int)
	orderCounter := 0

	for _, chunk := range chunks {
		// For metadata table, the actual metadata is in the "meta_fields" JSON field
		// Extract it first
		metaFieldsVal := chunk["meta_fields"]
		if metaFieldsVal == nil {
			continue
		}

		// Parse meta_fields - could be a string (JSON) or a map
		var metaFields map[string]interface{}
		switch v := metaFieldsVal.(type) {
		case string:
			// Parse JSON string
			if err := json.Unmarshal([]byte(v), &metaFields); err != nil {
				continue
			}
		case []byte:
			// Handle byte slice - Infinity returns concatenated JSON objects with length prefixes
			rawBytes := v

			// Try to detect and handle length-prefixed format
			// Format: [4-byte length][JSON][4-byte length][JSON]...
			parsedMetaFields := make(map[string]interface{})
			offset := 0
			for offset < len(rawBytes) {
				// Need at least 4 bytes for length prefix
				if offset+4 > len(rawBytes) {
					break
				}

				// Read 4-byte length (little-endian, not big-endian!)
				length := uint32(rawBytes[offset]) | uint32(rawBytes[offset+1])<<8 |
					uint32(rawBytes[offset+2])<<16 | uint32(rawBytes[offset+3])<<24

				// Check if length looks valid (not too large)
				if length > 10000 || length == 0 {
					// Try to find next '{' from current position
					nextBrace := -1
					for i := offset; i < len(rawBytes) && i < offset+100; i++ {
						if rawBytes[i] == '{' {
							nextBrace = i
							break
						}
					}
					if nextBrace > offset {
						// Skip to the next '{'
						offset = nextBrace
						continue
					}
					break
				}

				// Extract JSON data
				jsonStart := offset + 4
				jsonEnd := jsonStart + int(length)
				if jsonEnd > len(rawBytes) {
					jsonEnd = len(rawBytes)
				}

				jsonBytes := rawBytes[jsonStart:jsonEnd]

				// Try to parse this JSON
				var singleMeta map[string]interface{}
				if err := json.Unmarshal(jsonBytes, &singleMeta); err == nil {
					// Merge metadata from this document
					for k, vv := range singleMeta {
						if existing, ok := parsedMetaFields[k]; ok {
							// Combine values
							if existList, ok := existing.([]interface{}); ok {
								if newList, ok := vv.([]interface{}); ok {
									parsedMetaFields[k] = append(existList, newList...)
								} else {
									parsedMetaFields[k] = append(existList, vv)
								}
							} else {
								parsedMetaFields[k] = []interface{}{existing, vv}
							}
						} else {
							parsedMetaFields[k] = vv
						}
					}
				}

				offset = jsonEnd
			}

			// If we successfully parsed multiple JSON objects, use the merged result
			if len(parsedMetaFields) > 0 {
				metaFields = parsedMetaFields
			} else {
				// Fallback: try the original parsing method
				startIdx := -1
				for i, b := range rawBytes {
					if b == '{' {
						startIdx = i
						break
					}
				}
				if startIdx > 0 {
					strVal := string(rawBytes[startIdx:])
					if err := json.Unmarshal([]byte(strVal), &metaFields); err != nil {
						metaFields = map[string]interface{}{"raw": strVal}
					}
				} else if err := json.Unmarshal(rawBytes, &metaFields); err != nil {
					metaFields = map[string]interface{}{"raw": string(rawBytes)}
				}
			}
		case map[string]interface{}:
			metaFields = v
		default:
			continue
		}

		// Now iterate over the extracted metadata fields
		for k, v := range metaFields {
			// Skip nil values
			if v == nil {
				continue
			}

			// Determine value type
			valueType := getMetaValueType(v)

			// Track type counts
			if valueType != "" {
				if _, ok := typeCounter[k]; !ok {
					typeCounter[k] = make(map[string]int)
				}
				typeCounter[k][valueType] = typeCounter[k][valueType] + 1
			}

			// Flatten nested values before counting, including empty arrays.
			for _, vv := range flattenMetadataSummaryValues(v) {
				if vv == nil {
					continue
				}
				sv := fmt.Sprintf("%v", vv)

				if _, ok := summary[k]; !ok {
					summary[k] = make(map[string]valueInfo)
				}

				if existing, ok := summary[k][sv]; ok {
					// Already exists, just increment count
					existing.count++
					summary[k][sv] = existing
				} else {
					// First time seeing this value - record order
					summary[k][sv] = valueInfo{count: 1, firstOrder: orderCounter}
					orderCounter++
				}
			}
		}
	}

	// Build result with type information and sorted values
	result := make(map[string]interface{})
	for k, v := range summary {
		// Sort by count descending, then by firstOrder ascending (to match Python stable sort)
		// values: [value, count, firstOrder]
		values := make([][3]interface{}, 0, len(v))
		for val, info := range v {
			values = append(values, [3]interface{}{val, info.count, info.firstOrder})
		}
		// Use stable sort - sort by count descending, then by firstOrder
		sort.SliceStable(values, func(i, j int) bool {
			cntI := values[i][1].(int)
			cntJ := values[j][1].(int)
			if cntI != cntJ {
				return cntI > cntJ // count descending
			}
			// If counts equal, use firstOrder ascending (earlier appearance first)
			return values[i][2].(int) < values[j][2].(int)
		})

		// Determine dominant type
		valueType := "string"
		if typeCounts, ok := typeCounter[k]; ok {
			maxCount := 0
			for t, c := range typeCounts {
				if c > maxCount {
					maxCount = c
					valueType = t
				}
			}
		}

		// Convert from [value, count, firstOrder] to [value, count] for output
		outputValues := make([][2]interface{}, len(values))
		for i, val := range values {
			outputValues[i] = [2]interface{}{val[0], val[1]}
		}

		result[k] = map[string]interface{}{
			"type":   valueType,
			"values": outputValues,
		}
	}

	return result
}

// getMetaValueType determines the type of a metadata value
func getMetaValueType(value interface{}) string {
	if value == nil {
		return ""
	}

	switch v := value.(type) {
	case []interface{}:
		if len(v) > 0 {
			return "list"
		}
		return ""
	case bool:
		return "string"
	case int, int8, int16, int32, int64:
		return "number"
	case float32, float64, json.Number:
		return "number"
	case string:
		if isTimeString(v) {
			return "time"
		}
		return "string"
	}
	return "string"
}

// isTimeString checks if a string is an ISO 8601 datetime
func isTimeString(s string) bool {
	matched, _ := regexp.MatchString(`^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$`, s)
	return matched
}

type UpdateDatasetDocumentRequest struct {
	Name         *string        `json:"name"`
	ChunkMethod  *string        `json:"chunk_method"`
	ParserID     *string        `json:"parser_id"`
	ChunkCount   *int64         `json:"chunk_count"`
	TokenCount   *int64         `json:"token_count"`
	PipelineID   *string        `json:"pipeline_id"`
	Enabled      *int           `json:"enabled"`
	Progress     *float64       `json:"progress"`
	ParserConfig map[string]any `json:"parser_config"`
	MetaFields   map[string]any `json:"meta_fields"`
}

// PATCH /api/v1/datasets/:dataset_id/documents/:document_id.
type UpdateDatasetDocumentResponse struct {
	ID              string                 `json:"id"`
	Thumbnail       *string                `json:"thumbnail,omitempty"`
	DatasetID       string                 `json:"dataset_id"`
	ChunkMethod     string                 `json:"chunk_method"`
	PipelineID      *string                `json:"pipeline_id"`
	ParserConfig    map[string]interface{} `json:"parser_config"`
	SourceType      string                 `json:"source_type"`
	Type            string                 `json:"type"`
	CreatedBy       string                 `json:"created_by"`
	Name            *string                `json:"name,omitempty"`
	Location        *string                `json:"location,omitempty"`
	Size            int64                  `json:"size"`
	TokenCount      int64                  `json:"token_count"`
	ChunkCount      int64                  `json:"chunk_count"`
	Progress        float64                `json:"progress"`
	ProgressMsg     *string                `json:"progress_msg,omitempty"`
	ProcessBeginAt  *time.Time             `json:"process_begin_at,omitempty"`
	ProcessDuration float64                `json:"process_duration"`
	ContentHash     *string                `json:"content_hash,omitempty"`
	MetaFields      map[string]interface{} `json:"meta_fields,omitempty"`
	Suffix          string                 `json:"suffix"`
	Run             string                 `json:"run"`
	Status          *string                `json:"status,omitempty"`
	CreateTime      *int64                 `json:"create_time,omitempty"`
	CreateDate      *time.Time             `json:"create_date,omitempty"`
	UpdateTime      *int64                 `json:"update_time,omitempty"`
	UpdateDate      *time.Time             `json:"update_date,omitempty"`
}

func (s *DocumentService) validateDatasetDocumentUpdate(tx *gorm.DB, doc *entity.Document, req *UpdateDatasetDocumentRequest, present map[string]bool) (common.ErrorCode, error) {
	if req == nil {
		return common.CodeDataError, errors.New("Invalid request payload")
	}
	if present["chunk_count"] && req.ChunkCount != nil && *req.ChunkCount != doc.ChunkNum {
		return common.CodeDataError, errors.New("Can't change `chunk_count`.")
	}
	if present["token_count"] && req.TokenCount != nil && *req.TokenCount != doc.TokenNum {
		return common.CodeDataError, errors.New("Can't change `token_count`.")
	}
	// Match math.isclose with relative tolerance only. An explicit zero
	// cannot replace even a very small nonzero progress value.
	if present["progress"] && req.Progress != nil && math.Abs(*req.Progress-doc.Progress) > 1e-9*math.Max(math.Abs(*req.Progress), math.Abs(doc.Progress)) {
		return common.CodeDataError, errors.New("Can't change `progress`.")
	}

	if present["enabled"] {
		if req.Enabled == nil || (*req.Enabled != 0 && *req.Enabled != 1) {
			return common.CodeDataError, errors.New("`enabled` value invalid, only accept 0 or 1")
		}
	}

	if present["chunk_method"] && present["parser_id"] {
		return common.CodeDataError, errors.New("Supply only one parser field")
	}
	if present["chunk_method"] || present["parser_id"] {
		if present["pipeline_id"] && req.PipelineID != nil && strings.TrimSpace(*req.PipelineID) != "" {
			return common.CodeDataError, errors.New("Nonempty pipeline_id conflicts with a builtin parser")
		}
		value := req.ParserID
		if present["chunk_method"] {
			value = req.ChunkMethod
		}
		if value == nil {
			return common.CodeDataError, errors.New("A builtin parser is required")
		}
		id := strings.TrimSpace(*value)
		if err := validateParserID(id); err != nil {
			return common.CodeDataError, err
		}
		filename := ""
		if doc.Name != nil {
			filename = *doc.Name
		}
		kind := utility.FileType(doc.Type)
		if kind != utility.FileTypeVISUAL && kind != utility.FileTypeAURAL {
			kind = utility.GetFileType(filename)
		}
		if kind == utility.FileTypeVIDEO {
			kind = utility.FileTypeVISUAL
		}
		if required := selectUploadParser(kind, filename, ""); required != "" && id != required {
			return common.CodeDataError, fmt.Errorf("This document requires the %s builtin parser", required)
		}
	}
	if present["name"] && req.Name != nil {
		if err := s.validateDocumentName(tx, doc, *req.Name); err != nil {
			return common.CodeDataError, err
		}
	}

	if present["meta_fields"] {
		if err := validateMetaFields(req.MetaFields); err != nil {
			return common.CodeDataError, err
		}
	}

	return common.CodeSuccess, nil
}

func (s *DocumentService) validateDocumentName(tx *gorm.DB, doc *entity.Document, newName string) error {
	if strings.TrimSpace(newName) == "" {
		return errors.New("File name can't be empty.")
	}
	if len([]byte(newName)) > 255 {
		return errors.New("File name must be 255 bytes or less.")
	}

	oldName := ""
	if doc.Name != nil {
		oldName = *doc.Name
	}

	if strings.ToLower(filepath.Ext(newName)) != strings.ToLower(filepath.Ext(oldName)) {
		return errors.New("The extension of file can't be changed")
	}

	docs, err := s.documentDAO.GetByNameAndKBID(tx, newName, doc.KbID)
	if err != nil {
		return err
	}
	for _, d := range docs {
		if d.ID != doc.ID && d.Name != nil && *d.Name == newName {
			return errors.New("Duplicated document name in the same dataset.")
		}
	}

	return nil
}

func validateMetaFields(meta map[string]any) error {
	if meta == nil {
		return nil
	}

	for _, v := range meta {
		switch typed := v.(type) {
		case string, json.Number, float64, int, int64, float32:
			continue
		case []any:
			for _, item := range typed {
				switch item.(type) {
				case string, json.Number, float64, int, int64, float32:
					continue
				default:
					return fmt.Errorf("The type is not supported in list: %v", typed)
				}
			}
		default:
			return fmt.Errorf("The type is not supported: %v", v)
		}
	}

	return nil
}

func chunkImageStorageKey(defaultBucket string, chunk map[string]interface{}) (string, bool) {
	imgID := firstStringField(chunk, "img_id")
	if imgID != "" {
		prefix := defaultBucket + "-"
		if strings.HasPrefix(imgID, prefix) && len(imgID) > len(prefix) {
			return strings.TrimPrefix(imgID, prefix), true
		}
		return imgID, true
	}

	chunkID := firstStringField(chunk, "id", "_id")
	if chunkID == "" {
		return "", false
	}
	return chunkID, true
}

func firstStringField(m map[string]interface{}, keys ...string) string {
	for _, key := range keys {
		if value, ok := m[key]; ok {
			if s, ok := value.(string); ok {
				return s
			}
		}
	}
	return ""
}

func (s *DocumentService) toUpdateDatasetDocumentResponse(doc *entity.Document, metaFields map[string]interface{}) *UpdateDatasetDocumentResponse {
	if metaFields == nil {
		metaFields = map[string]interface{}{}
	}
	return &UpdateDatasetDocumentResponse{
		ID:              doc.ID,
		Thumbnail:       doc.Thumbnail,
		DatasetID:       doc.KbID,
		ChunkMethod:     doc.ParserID,
		PipelineID:      doc.PipelineID,
		ParserConfig:    map[string]interface{}(doc.ParserConfig),
		SourceType:      doc.SourceType,
		Type:            doc.Type,
		CreatedBy:       doc.CreatedBy,
		Name:            doc.Name,
		Location:        doc.Location,
		Size:            doc.Size,
		TokenCount:      doc.TokenNum,
		ChunkCount:      doc.ChunkNum,
		Progress:        doc.Progress,
		ProgressMsg:     doc.ProgressMsg,
		ProcessBeginAt:  doc.ProcessBeginAt,
		ProcessDuration: doc.ProcessDuration,
		ContentHash:     doc.ContentHash,
		MetaFields:      metaFields,
		Suffix:          doc.Suffix,
		Run:             mapDocumentRunStatus(doc.Run),
		Status:          doc.Status,
		CreateTime:      doc.CreateTime,
		CreateDate:      doc.CreateDate,
		UpdateTime:      doc.UpdateTime,
		UpdateDate:      doc.UpdateDate,
	}
}

// UpdateDatasetDocument locks the owning dataset before checking names and
// composes every SQL change against the same, locked document version.
func (s *DocumentService) UpdateDatasetDocument(ctx context.Context, userID, datasetID, documentID string, req *UpdateDatasetDocumentRequest, present map[string]bool) (*UpdateDatasetDocumentResponse, common.ErrorCode, error) {
	var response *UpdateDatasetDocumentResponse
	code := common.CodeServerError
	if err := ctx.Err(); err != nil {
		return nil, code, err
	}
	// Keep SQL ownership locks while an accepted index or object operation
	// drains, even for native drivers that do not observe HTTP cancellation.
	owned := context.WithoutCancel(ctx)
	err := s.db.WithContext(owned).Transaction(func(tx *gorm.DB) error {
		var kb entity.Knowledgebase
		err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).
			Where("id = ? AND tenant_id = ? AND status = ?", datasetID, userID, "1").
			Where("EXISTS (SELECT 1 FROM t_ai_tenants t WHERE t.id = t_ai_knowledgebases.tenant_id AND t.status = '1')").
			Take(&kb).Error
		if errors.Is(err, gorm.ErrRecordNotFound) {
			code = common.CodeDataError
			return errors.New("You don't own the dataset.")
		}
		if err != nil {
			return err
		}
		doc, err := s.documentDAO.GetByDocumentIDAndDatasetID(tx, documentID, datasetID)
		if errors.Is(err, gorm.ErrRecordNotFound) {
			code = common.CodeDataError
			return errors.New("The dataset doesn't own the document.")
		}
		if err != nil {
			return err
		}
		if validationCode, err := s.validateDatasetDocumentUpdate(tx, doc, req, present); err != nil {
			code = validationCode
			return err
		}
		switchedConfig, err := documentPipelineSwitch(tx, &kb, doc, req, present)
		if err != nil {
			if errors.Is(err, errPipelineUnavailable) || errors.Is(err, errDocumentPipelineConfig) {
				code = common.CodeDataError
			}
			return err
		}
		if s.docEngine == nil {
			return errors.New("Document index unavailable.")
		}
		oldMeta, err := s.readPatchMetadata(ctx, &kb, doc.ID)
		if err != nil {
			return err
		}
		updates := map[string]any{}
		renamed := present["name"] && req.Name != nil && (doc.Name == nil || *doc.Name != *req.Name)
		if renamed {
			if err := s.updateDocumentNameOnly(tx, doc, kb.TenantID, *req.Name); err != nil {
				return err
			}
			updates["name"] = *req.Name
		}
		config := req.ParserConfig
		reset := false
		switch {
		case present["pipeline_id"] && req.PipelineID != nil && strings.TrimSpace(*req.PipelineID) != "":
			updates["pipeline_id"] = strings.TrimSpace(*req.PipelineID)
			reset = ResolveIngestionPipelineID(doc, &kb) != strings.TrimSpace(*req.PipelineID)
		case present["parser_id"] && req.ParserID != nil && strings.TrimSpace(*req.ParserID) != "":
			parserID := strings.TrimSpace(*req.ParserID)
			changed := common.CanonicalParserID(parserID) != common.CanonicalParserID(doc.ParserID)
			if changed {
				updates["parser_id"] = parserID
			}
			updates["pipeline_id"] = ""
			reset = changed || ResolveIngestionPipelineID(doc, &kb) != ""
		case present["chunk_method"] && req.ChunkMethod != nil:
			reset, config = s.updateChunkMethod(doc, req, present, updates)
			reset = reset || ResolveIngestionPipelineID(doc, &kb) != ""
			updates["pipeline_id"] = ""
		case present["pipeline_id"]:
			var next *string
			if req.PipelineID != nil {
				empty := ""
				next = &empty
			}
			before := ResolveIngestionPipelineID(doc, &kb)
			selected := *doc
			selected.PipelineID = next
			reset = before != ResolveIngestionPipelineID(&selected, &kb)
			updates["pipeline_id"] = next
		}
		if switchedConfig != nil {
			updates["parser_config"] = switchedConfig
		} else if len(config) > 0 {
			updates["parser_config"] = s.updateDocumentParserConfig(doc, config)
		}
		statusChanged := present["enabled"] && req.Enabled != nil && (doc.Status == nil || *doc.Status != strconv.Itoa(*req.Enabled))
		if statusChanged {
			updates["status"] = strconv.Itoa(*req.Enabled)
		}
		if reset {
			if err := s.decrementDocumentAndKBCountersForReparse(tx, &kb, doc, updates); err != nil {
				return err
			}
		}
		if len(updates) > 0 || present["meta_fields"] {
			now := time.Now()
			stamp := now.UnixMilli()
			if doc.UpdateTime != nil {
				stamp = max(stamp, *doc.UpdateTime+1)
			}
			updates["update_time"], updates["update_date"] = stamp, now
			if err := tx.Model(&entity.Document{}).Where("id = ? AND kb_id = ?", doc.ID, kb.ID).Updates(updates).Error; err != nil {
				return err
			}
		}
		updatedDoc, err := s.documentDAO.GetByDocumentIDAndDatasetID(tx, doc.ID, kb.ID)
		if err != nil {
			return err
		}
		if err := ctx.Err(); err != nil {
			return err
		}
		meta := oldMeta
		if present["meta_fields"] {
			if err = s.replaceDocumentMetadata(owned, &kb, doc.ID, req.MetaFields); err == nil {
				meta, err = s.readPatchMetadata(owned, &kb, doc.ID)
			}
		}
		if err == nil && (reset || renamed || statusChanged) {
			err = s.updateDatasetDocumentChunks(owned, tx, &kb, doc, req, reset, renamed, statusChanged)
		}
		if err != nil {
			if present["meta_fields"] {
				// Infinity replaces its row in two operations. Restore the old
				// metadata on an unacknowledged replacement or later failure.
				return errors.Join(err, s.replaceDocumentMetadata(owned, &kb, doc.ID, oldMeta))
			}
			return err
		}
		response = s.toUpdateDatasetDocumentResponse(updatedDoc, meta)
		return nil
	})
	if err != nil {
		if code == common.CodeServerError {
			return nil, code, errors.New("Unable to update dataset document.")
		}
		return nil, code, err
	}
	return response, common.CodeSuccess, nil
}

func (s *DocumentService) readPatchMetadata(ctx context.Context, kb *entity.Knowledgebase, docID string) (map[string]any, error) {
	exists, err := s.docEngine.MetadataStoreExists(ctx, kb.TenantID)
	if err != nil || !exists {
		return nil, err
	}
	metadata := MetadataService{docEngine: s.docEngine}
	result, err := metadata.SearchMetadataContext(ctx, kb.ID, kb.TenantID, []string{docID}, 1)
	if err != nil {
		return nil, err
	}
	if len(result.Chunks) == 0 {
		return nil, nil
	}
	if len(result.Chunks) != 1 || result.Chunks[0]["kb_id"] != kb.ID || result.Chunks[0]["id"] != docID {
		return nil, errors.New("Document metadata scope mismatch.")
	}
	return decodeDocumentMetadata(result.Chunks[0]["meta_fields"])
}

// patchDocumentMetadata only touches fields changed by the batch operation.
// Unrelated writes made after the selection snapshot must survive.
func (s *DocumentService) patchDocumentMetadata(ctx context.Context, kb *entity.Knowledgebase, id string, before, after map[string]any) error {
	var removed []string
	for key := range before {
		if _, present := after[key]; !present {
			removed = append(removed, key)
		}
	}
	changed := make(map[string]any)
	for key, value := range after {
		if old, present := before[key]; !present || !reflect.DeepEqual(old, value) {
			changed[key] = value
		}
	}
	if len(removed) > 0 {
		sort.Strings(removed)
		if err := s.docEngine.DeleteMetadataKeys(ctx, id, kb.ID, removed, kb.TenantID); err != nil {
			return err
		}
	}
	if len(changed) == 0 {
		return nil
	}
	return s.docEngine.UpdateMetadata(ctx, id, kb.ID, changed, kb.TenantID)
}

func (s *DocumentService) replaceDocumentMetadata(ctx context.Context, kb *entity.Knowledgebase, docID string, meta map[string]any) error {
	if len(meta) == 0 {
		exists, err := s.docEngine.MetadataStoreExists(ctx, kb.TenantID)
		if err != nil || !exists {
			return err
		}
		_, err = s.docEngine.DeleteMetadata(ctx, map[string]any{"id": docID, "kb_id": kb.ID}, kb.TenantID)
		return err
	}
	failures, err := s.docEngine.InsertMetadata(ctx, []map[string]any{{"id": docID, "kb_id": kb.ID, "meta_fields": meta}}, kb.TenantID)
	if err != nil {
		return err
	}
	if len(failures) > 0 {
		return errors.New("Document metadata replacement failed.")
	}
	return nil
}

func (s *DocumentService) updateDocumentNameOnly(tx *gorm.DB, doc *entity.Document, tenantID, newName string) error {
	files, err := readDocumentDeleteFiles(tx, tenantID, []string{doc.ID}, true)
	if err != nil {
		return err
	}
	for _, file := range files.files {
		if err := tx.Model(&entity.File{}).Where("id = ? AND tenant_id = ?", file.ID, tenantID).Update("name", newName).Error; err != nil {
			return err
		}
	}
	return nil
}

var errDocumentPipelineConfig = errors.New("Invalid document pipeline parameters.")

// A component may have an arbitrary ID. Never erase document-wide settings
// when a canvas reuses one of the keys from DocumentParserConfigPatch.
func isDocumentParserSetting(key string) bool {
	switch key {
	case "auto_keywords", "auto_questions", "chunk_token_num", "delimiter", "graphrag",
		"html4excel", "layout_recognize", "parent_child", "enable_children", "children_delimiter",
		"raptor", "compilation_template_group_id", "tag_kb_ids", "topn_tags", "filename_embd_weight",
		"task_page_size", "pages", "image_context_size", "table_context_size", "toc_extraction",
		"overlapped_percent", "mineru_parse_method", "mineru_formula_enable", "mineru_table_enable",
		"mineru_lang", "enable_metadata", "metadata", "built_in_metadata", "llm_id", "analyze_hyperlink",
		"hyperlink_urls", "video_prompt", "table_column_overrides", "table_column_mode", "table_column_roles",
		"ext", "field_map", "table_column_names":
		return true
	}
	return false
}

// Only a different, nonempty canvas can inherit stale per-node overrides.
// The old canvas might have been deleted. Inspect only the authorized target.
func documentPipelineSwitch(tx *gorm.DB, kb *entity.Knowledgebase, doc *entity.Document, req *UpdateDatasetDocumentRequest, present map[string]bool) (entity.JSONMap, error) {
	if !present["pipeline_id"] || present["chunk_method"] || present["parser_id"] {
		return nil, nil
	}
	selected := *doc
	selected.PipelineID = req.PipelineID
	target := ResolveIngestionPipelineID(&selected, kb)
	if target == "" {
		return nil, nil
	}
	if target == ResolveIngestionPipelineID(doc, kb) {
		if req.PipelineID != nil {
			return nil, requireOwnedPipeline(tx, kb.TenantID, target)
		}
		return nil, nil
	}
	var row entity.UserCanvas
	err := tx.Clauses(clause.Locking{Strength: "SHARE"}).Select("dsl").Where("id=? AND user_id=?", target, kb.TenantID).Take(&row).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, errPipelineUnavailable
	}
	if err != nil {
		return nil, err
	}
	dsl := map[string]any(row.DSL)
	if inner, ok := dsl["dsl"].(map[string]any); ok {
		dsl = inner
	}
	components, _ := dsl["components"].(map[string]any)
	base := common.DeepMergeMaps(doc.ParserConfig, nil)
	inherit := target == ResolveIngestionPipelineID(nil, kb)
	for id, raw := range components {
		_, stored := base[id]
		saved, hasSaved := kb.ParserConfig[id]
		incoming, explicit := req.ParserConfig[id]
		if isDocumentParserSetting(id) && (stored || explicit || inherit && hasSaved) {
			return nil, errDocumentPipelineConfig
		}
		delete(base, id)
		node, _ := raw.(map[string]any)
		obj, _ := node["obj"].(map[string]any)
		if inherit && hasSaved {
			if !validDocumentNodeParams(obj, saved) {
				return nil, errDocumentPipelineConfig
			}
			base[id] = saved
		}
		if explicit && !validDocumentNodeParams(obj, incoming) {
			return nil, errDocumentPipelineConfig
		}
	}
	return common.DeepMergeMaps(base, req.ParserConfig), nil
}

func validDocumentNodeParams(obj map[string]any, value any) bool {
	params, ok := value.(map[string]any)
	_, outputs := params["outputs"]
	return ok && params != nil && !outputs && obj["component_name"] != "File"
}

func (s *DocumentService) updateDocumentParserConfig(doc *entity.Document, config map[string]any) entity.JSONMap {
	merged := common.DeepMergeMaps(doc.ParserConfig, config)
	if _, ok := config["raptor"]; !ok {
		delete(merged, "raptor")
	}
	return merged
}

func (s *DocumentService) updateChunkMethod(doc *entity.Document, req *UpdateDatasetDocumentRequest, present map[string]bool, updates map[string]any) (bool, map[string]any) {
	method := strings.TrimSpace(*req.ChunkMethod)
	changed := common.CanonicalParserID(doc.ParserID) != common.CanonicalParserID(method)
	if changed {
		updates["parser_id"] = method
	}
	if changed && !present["parser_config"] {
		return true, common.GetParserConfig(method, nil)
	}
	return changed, req.ParserConfig
}

func (s *DocumentService) decrementDocumentAndKBCountersForReparse(tx *gorm.DB, kb *entity.Knowledgebase, doc *entity.Document, updates map[string]any) error {
	updates["run"], updates["progress"], updates["progress_msg"] = string(entity.TaskStatusUnstart), 0, ""
	updates["process_duration"], updates["token_num"], updates["chunk_num"] = 0, 0, 0
	if doc.TokenNum == 0 && doc.ChunkNum == 0 {
		return nil
	}
	if doc.TokenNum < 0 || doc.ChunkNum < 0 || kb.TokenNum < doc.TokenNum || kb.ChunkNum < doc.ChunkNum {
		return errors.New("Dataset counters are inconsistent with the document.")
	}
	return tx.Model(&entity.Knowledgebase{}).Where("id = ? AND tenant_id = ?", kb.ID, kb.TenantID).Updates(map[string]any{
		"token_num": gorm.Expr("token_num - ?", doc.TokenNum),
		"chunk_num": gorm.Expr("chunk_num - ?", doc.ChunkNum),
	}).Error
}

func (s *DocumentService) updateDatasetDocumentChunks(ctx context.Context, tx *gorm.DB, kb *entity.Knowledgebase, doc *entity.Document, req *UpdateDatasetDocumentRequest, reset, renamed, statusChanged bool) error {
	cleanup := s.deletion
	if cleanup == nil {
		cleanup = NewDocumentDeleteService(s.db, nil, s.docEngine, storage.GetStorageFactory().GetStorage(), s.engineType)
		if client := redisengine.Get(); client != nil {
			cleanup.redis = client.GetClient()
		}
	}
	base, err := cleanup.documentDeleteBase(kb)
	if err != nil {
		return err
	}
	exists, err := s.docEngine.ChunkStoreExists(ctx, base, kb.ID)
	if err != nil {
		return err
	}
	if !exists && doc.ChunkNum > 0 {
		return errors.New("Document chunk store unavailable.")
	}
	if reset {
		return s.resetDocumentForReparse(ctx, tx, cleanup, kb, doc, base, exists)
	}
	if !exists {
		return nil
	}
	fields := map[string]any{}
	if renamed {
		title, err := tokenizer.Tokenize(*req.Name)
		if err != nil {
			return err
		}
		fine, err := tokenizer.FineGrainedTokenize(title)
		if err != nil {
			return err
		}
		fields["docnm_kwd"], fields["title_tks"], fields["title_sm_tks"] = *req.Name, title, fine
	}
	if statusChanged {
		fields["available_int"] = *req.Enabled
	}
	return s.docEngine.UpdateChunks(ctx, map[string]any{"doc_id": doc.ID}, fields, base, kb.ID)
}

// A retry may see no chunks after a successful delete followed by a storage
// outage. Keep the image addresses in the existing runtime store until the
// index deletion has been verified and storage has acknowledged every removal.
func reparseImageKey(kb *entity.Knowledgebase, docID string) string {
	return fmt.Sprintf("document-reparse-images:%q:%q:%q", kb.TenantID, kb.ID, docID)
}

func (s *DocumentService) resetDocumentForReparse(ctx context.Context, tx *gorm.DB, cleanup *DocumentDeleteService, kb *entity.Knowledgebase, doc *entity.Document, base string, exists bool) error {
	if cleanup.redis == nil {
		return errors.New("Document image recovery store unavailable.")
	}
	receipt := reparseImageKey(kb, doc.ID)
	filter := map[string]any{"doc_id": doc.ID}
	if exists {
		keys := []string{}
		if err := cleanup.walkDocumentDeleteRows(ctx, kb, filter, func(row map[string]any) error {
			if row["doc_id"] != doc.ID || row["kb_id"] != kb.ID {
				return errors.New("Chunk scope mismatch.")
			}
			key, ok := chunkImageStorageKey(kb.ID, row)
			if !ok || !validDocumentDeleteObject(documentDeleteObject{kb.ID, key}) {
				return errors.New("Invalid chunk image address.")
			}
			keys = append(keys, key)
			return nil
		}); err != nil {
			return err
		}
		if len(keys) > 0 {
			if err := cleanup.redis.SAdd(ctx, receipt, keys).Err(); err != nil {
				return err
			}
		}
	}
	keys, err := cleanup.redis.SMembers(ctx, receipt).Result()
	if err != nil {
		return err
	}
	sort.Strings(keys)
	objects := make([]documentDeleteObject, 0, len(keys))
	for _, key := range keys {
		obj := documentDeleteObject{kb.ID, key}
		if !validDocumentDeleteObject(obj) {
			return errors.New("Invalid pending image address.")
		}
		if (doc.Location == nil || *doc.Location != key) && (doc.Thumbnail == nil || *doc.Thumbnail != key) {
			objects = append(objects, obj)
		}
	}
	// The dataset is already locked for rename serialization. Avoid waiting
	// on an image producer that could itself be waiting for this dataset.
	if err := tryLockDocumentDeleteObjects(tx, objects); err != nil {
		return err
	}
	if exists {
		if _, err := s.docEngine.DeleteChunks(ctx, filter, base, kb.ID); err != nil {
			return err
		}
		if err := cleanup.walkDocumentDeleteRows(ctx, kb, filter, func(map[string]any) error { return errors.New("Document chunks remain after reparse reset.") }); err != nil {
			return err
		}
	}
	if len(keys) == 0 {
		return nil
	}
	if err := s.deleteChunkImages(ctx, tx, cleanup, kb, doc, objects); err != nil {
		return err
	}
	return cleanup.redis.Del(ctx, receipt).Err()
}

func (s *DocumentService) deleteChunkImages(ctx context.Context, tx *gorm.DB, cleanup *DocumentDeleteService, kb *entity.Knowledgebase, doc *entity.Document, objects []documentDeleteObject) error {
	// All SQL documents and files survive a reparse. Their source and
	// thumbnail addresses must therefore remain protected, including this doc.
	var sourceKeys []string
	if err := tx.Table("t_ai_files f").Select("f.location").Joins("JOIN t_ai_file2documents l ON l.file_id=f.id").Where("l.document_id=? AND f.location IS NOT NULL", doc.ID).Pluck("f.location", &sourceKeys).Error; err != nil {
		return err
	}
	objects = slices.DeleteFunc(objects, func(obj documentDeleteObject) bool { return slices.Contains(sourceKeys, obj.key) })
	available, err := cleanup.unreferencedDocumentObjects(ctx, tx, kb, objects, []string{doc.ID}, nil)
	if err != nil {
		return err
	}
	remover, ok := cleanup.objects.(documentContextRemover)
	if len(available) > 0 && !ok {
		return errors.New("Chunk image storage unavailable.")
	}
	for _, obj := range available {
		err := remover.RemoveContext(ctx, obj.bucket, obj.key, kb.TenantID)
		if err != nil && !errors.Is(err, storage.ErrNotFound) && !errors.Is(err, storage.ErrBucketNotFound) {
			return err
		}
	}
	return nil
}

var ErrDocumentStatusForbidden = errors.New("dataset unavailable or no authorization")

const documentStatusError = "Failed to update document status; retry to reconcile."
const documentStatusRecoveryError = "Document status recovery could not be confirmed; retry to reconcile."

// NewDocumentStatusService supplies explicit storage dependencies for isolated hosts.
func NewDocumentStatusService(db *gorm.DB, store engine.DocEngine, engineType server.EngineType) *DocumentService {
	return &DocumentService{db: db, documentDAO: dao.NewDocumentDAO(), docEngine: store, engineType: engineType}
}

func writableStatusDataset(tx *gorm.DB, datasetID, userID string) (*entity.Knowledgebase, error) {
	var kb entity.Knowledgebase
	if err := tx.Where("id = ? AND status = ?", datasetID, "1").Take(&kb).Error; err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, ErrDocumentStatusForbidden
		}
		return nil, err
	}
	if kb.TenantID == userID {
		return &kb, nil
	}
	var count int64
	if err := tx.Table("t_ai_user_tenants").Where("tenant_id = ? AND user_id = ? AND status = ? AND role IN ?", kb.TenantID, userID, "1", []string{"owner", "admin"}).Count(&count).Error; err != nil {
		return nil, err
	}
	if count != 1 {
		return nil, ErrDocumentStatusForbidden
	}
	return &kb, nil
}

// BatchUpdateDocumentStatus commits each distinct ID separately. An accepted
// write must finish before releasing its row lock even on client disconnect.
func (s *DocumentService) BatchUpdateDocumentStatus(ctx context.Context, userID, datasetID, status string, documentIDs []string) (map[string]interface{}, common.ErrorCode, error) {
	if (status != "0" && status != "1") || len(documentIDs) == 0 || strings.TrimSpace(datasetID) == "" || strings.TrimSpace(userID) == "" {
		return nil, common.CodeArgumentError, errors.New("invalid document status request")
	}
	for _, id := range documentIDs {
		if strings.TrimSpace(id) == "" {
			return nil, common.CodeArgumentError, errors.New("invalid document ID")
		}
	}
	owned := context.WithoutCancel(ctx)
	if _, err := writableStatusDataset(s.db.WithContext(owned), datasetID, userID); err != nil {
		if errors.Is(err, ErrDocumentStatusForbidden) {
			return nil, common.CodeAuthenticationError, ErrDocumentStatusForbidden
		}
		return nil, common.CodeServerError, errors.New(documentStatusError)
	}
	results := make(map[string]interface{}, len(documentIDs))
	failed := false
	for _, id := range documentIDs {
		if _, exists := results[id]; exists {
			continue
		}
		if msg := s.changeDocumentStatus(owned, datasetID, userID, id, status); msg != "" {
			failed = true
			results[id] = map[string]string{"error": msg}
		} else {
			results[id] = map[string]string{"status": status}
		}
	}
	if failed {
		return results, common.CodeServerError, errors.New("Partial failure")
	}
	return results, common.CodeSuccess, nil
}

func (s *DocumentService) changeDocumentStatus(ctx context.Context, datasetID, userID, id, status string) (message string) {
	tx := s.db.WithContext(ctx).Begin()
	if tx.Error != nil {
		return documentStatusError
	}
	var doc entity.Document
	if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ? AND kb_id = ?", id, datasetID).Take(&doc).Error; err != nil {
		tx.Rollback()
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return "Document not found in this dataset."
		}
		return documentStatusError
	}
	kb, err := writableStatusDataset(tx, datasetID, userID)
	if err != nil {
		tx.Rollback()
		return "No authorization."
	}
	prefix := fmt.Sprintf("multirag_%s_%s", kb.TenantID, kb.Name)

	// Some documents have stale SQL counts. Check the exact index scope on
	// every retry, including when the requested status is already committed.
	var count int64
	var update func(context.Context, map[string]interface{}, map[string]interface{}, string, string) error
	if s.docEngine == nil {
		err = errors.New("document store unavailable")
	} else if s.engineType == server.EngineInfinity {
		factory, ok := s.docEngine.(interface {
			OpenDocumentStatusStore() (types.DocumentStatusStore, error)
		})
		if !ok {
			err = errors.New("isolated status connection unavailable")
		} else {
			var store types.DocumentStatusStore
			store, err = factory.OpenDocumentStatusStore()
			if err == nil {
				defer func() {
					if store.Close() != nil {
						message = documentStatusRecoveryError
					}
				}()
				count, err = store.DocumentChunkCount(ctx, prefix, datasetID, id)
				update = store.UpdateDataset
			}
		}
	} else if counter, ok := s.docEngine.(interface {
		DocumentChunkCount(context.Context, string, string, string) (int64, error)
	}); ok {
		if s.engineType == server.EngineElasticsearch {
			prefix = "multirag_" + kb.TenantID
		}
		count, err = counter.DocumentChunkCount(ctx, prefix, datasetID, id)
		update = s.docEngine.UpdateChunks
	} else {
		err = errors.New("document status store unavailable")
	}
	if err == nil && (count < 0 || doc.ChunkNum > 0 && count == 0) {
		err = errors.New("indexed document rows unavailable")
	}
	write := func(target string) error {
		return update(ctx, map[string]interface{}{"doc_id": id}, map[string]interface{}{"available_int": statusInt(target)}, prefix, datasetID)
	}
	attempted := err == nil && count > 0
	if attempted {
		err = write(status)
	}
	if err == nil {
		err = s.documentDAO.UpdateStatus(tx, id, datasetID, status)
	}
	if err == nil {
		err = tx.Commit().Error
	}
	if err == nil {
		return ""
	}
	if rollback := tx.Rollback().Error; rollback != nil && !errors.Is(rollback, gorm.ErrInvalidTransaction) && !errors.Is(rollback, sql.ErrTxDone) {
		return documentStatusRecoveryError
	}
	if attempted {
		// Re-lock and restore the current SQL winner after an uncertain write/commit.
		recovery := s.db.WithContext(context.WithoutCancel(ctx)).Begin()
		if recovery.Error != nil {
			return documentStatusRecoveryError
		}
		defer recovery.Rollback()
		var current entity.Document
		if recovery.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ? AND kb_id = ?", id, datasetID).Take(&current).Error != nil {
			return documentStatusRecoveryError
		}
		target := "1"
		if current.Status != nil && *current.Status == "0" {
			target = "0"
		}
		if write(target) != nil {
			return documentStatusRecoveryError
		}
		if recovery.Rollback().Error != nil {
			return documentStatusRecoveryError
		}
	}
	return documentStatusError
}
func statusInt(status string) int {
	if status == "0" {
		return 0
	}
	return 1
}

func flattenMetadataSummaryValues(value interface{}) []interface{} {
	switch typed := value.(type) {
	case []interface{}:
		result := make([]interface{}, 0, len(typed))
		for _, item := range typed {
			result = append(result, flattenMetadataSummaryValues(item)...)
		}
		return result
	case []string:
		result := make([]interface{}, 0, len(typed))
		for _, item := range typed {
			result = append(result, item)
		}
		return result
	case nil:
		return nil
	default:
		return []interface{}{typed}
	}
}

// MetadataUpdate is one update item: set key to value.
type DocumentMetadataUpdate struct {
	Key       string      `json:"key"`
	Value     interface{} `json:"value"`
	Match     interface{} `json:"match,omitempty"`
	ValueType string      `json:"valueType,omitempty"`
}

// MetadataDelete removes a whole key, or a specific value from a list field.
type DocumentMetadataDelete struct {
	Key   string      `json:"key"`
	Value interface{} `json:"value,omitempty"`
}

// MetadataSelector selects which documents to target.
type DocumentMetadataSelector struct {
	DocumentIDs       []string               `json:"document_ids"`
	MetadataCondition map[string]interface{} `json:"metadata_condition"`
}

// UnmarshalJSON distinguishes omitted restrictions (all documents) from
// explicit nulls and rejects duplicate fields before they can widen a write.
func (s *DocumentMetadataSelector) UnmarshalJSON(raw []byte) error {
	dec := json.NewDecoder(bytes.NewReader(raw))
	if token, err := dec.Token(); err != nil || token != json.Delim('{') {
		return errors.New("selector must be an object")
	}
	var parsed DocumentMetadataSelector
	for dec.More() {
		key, err := dec.Token()
		if err != nil {
			return err
		}
		switch key {
		case "document_ids":
			if parsed.DocumentIDs != nil || dec.Decode(&parsed.DocumentIDs) != nil || parsed.DocumentIDs == nil {
				return errors.New("invalid document_ids")
			}
		case "metadata_condition":
			if parsed.MetadataCondition != nil || dec.Decode(&parsed.MetadataCondition) != nil || parsed.MetadataCondition == nil {
				return errors.New("invalid metadata_condition")
			}
		default:
			return errors.New("unknown document selector field")
		}
	}
	if _, err := dec.Token(); err != nil {
		return err
	}
	if err := parsed.validate(); err != nil {
		return err
	}
	*s = parsed
	return nil
}

func (s *DocumentMetadataSelector) validate() error {
	for _, id := range s.DocumentIDs {
		if strings.TrimSpace(id) == "" {
			return errors.New("document_ids must contain nonempty strings")
		}
	}
	if len(s.MetadataCondition) == 0 {
		return nil
	}
	for key := range s.MetadataCondition {
		if key != "logic" && key != "conditions" {
			return errors.New("unknown metadata_condition field")
		}
	}
	if logic, ok := s.MetadataCondition["logic"]; ok && logic != "and" && logic != "or" {
		return errors.New("invalid metadata_condition logic")
	}
	if _, ok := s.MetadataCondition["conditions"].([]any); !ok {
		return errors.New("metadata_condition requires a conditions array")
	}
	return nil
}

// BatchUpdateDocumentMetadatasResponse summarises the operation.
type BatchUpdateDocumentMetadatasResponse struct {
	Updated     int `json:"updated"`
	MatchedDocs int `json:"matched_docs"`
}

// BatchUpdateDocumentMetadatas implements the shared logic for
// PATCH /datasets/:dataset_id/documents/metadatas  and
// POST  /datasets/:dataset_id/metadata/update.
func (s *DocumentService) BatchUpdateDocumentMetadatas(
	ctx context.Context, userID string,
	datasetID string,
	selector *DocumentMetadataSelector,
	updates []DocumentMetadataUpdate,
	deletes []DocumentMetadataDelete,
) (*BatchUpdateDocumentMetadatasResponse, common.ErrorCode, error) {
	if selector == nil {
		selector = &DocumentMetadataSelector{}
	}
	if code, err := validateBatchUpdateDocumentMetadatasRequest(selector, updates, deletes); err != nil {
		return nil, code, err
	}

	// Resolve the dataset's active membership and every document ID before
	// touching the tenant index. An omitted selection means all documents,
	// while an explicit empty selection never broadens the operation.
	kb, err := s.readableMetadataKB(ctx, datasetID, userID)
	if errors.Is(err, ErrDatasetAccessDenied) {
		return nil, common.CodeDataError, fmt.Errorf("You don't own the dataset %s.", datasetID)
	}
	if err != nil || s.docEngine == nil {
		return nil, common.CodeServerError, errors.New("Document metadata unavailable.")
	}
	ids := slices.Clone(selector.DocumentIDs)
	if ids != nil && len(ids) == 0 {
		return &BatchUpdateDocumentMetadatasResponse{}, common.CodeSuccess, nil
	}
	slices.Sort(ids)
	ids = slices.Compact(ids)
	query := s.db.WithContext(ctx).Model(&entity.Document{}).Where("kb_id = ? AND status = ?", kb.ID, "1")
	if ids != nil {
		query = query.Where("id IN ?", ids)
	}
	var documents []string
	if err := query.Order("id").Pluck("id", &documents).Error; err != nil {
		return nil, common.CodeServerError, errors.New("Document lookup failed.")
	}
	if ids != nil && !slices.Equal(ids, documents) {
		return nil, common.CodeDataError, fmt.Errorf("These documents do not belong to dataset %s.", datasetID)
	}
	if len(documents) == 0 {
		return &BatchUpdateDocumentMetadatasResponse{}, common.CodeSuccess, nil
	}

	current := make(map[string]map[string]any, len(documents))
	exists, err := s.docEngine.MetadataStoreExists(ctx, kb.TenantID)
	if err != nil {
		return nil, common.CodeServerError, errors.New("Metadata store unavailable.")
	}
	var rows []map[string]any
	if exists {
		for start := 0; start < len(documents); start += DocumentDeletePageSize {
			part := documents[start:min(start+DocumentDeletePageSize, len(documents))]
			page, err := s.scopedMetadataRows(ctx, kb, part)
			if err != nil {
				return nil, common.CodeServerError, errors.New("Document metadata read failed.")
			}
			rows = append(rows, page...)
			for _, row := range page {
				current[row["id"].(string)] = row["meta_fields"].(map[string]any)
			}
		}
	}

	if len(selector.MetadataCondition) > 0 {
		directory, err := flattenMetadataRows(rows)
		if err != nil {
			return nil, common.CodeServerError, errors.New("Document metadata filter failed.")
		}
		documents = common.MetaFilter(directory, common.ParseAndConvert(selector.MetadataCondition))
	}
	response := &BatchUpdateDocumentMetadatasResponse{MatchedDocs: len(documents)}
	for _, id := range documents {
		before := current[id]
		meta := cloneDocumentMetadata(before)
		changed := applyDocumentMetadataUpdates(meta, updates)
		changed = applyDocumentMetadataDeletes(meta, deletes) || changed
		if !changed || (len(meta) == 0 && len(before) == 0) || reflect.DeepEqual(before, meta) {
			continue
		}
		if err := s.patchDocumentMetadata(ctx, kb, id, before, meta); err != nil {
			return response, common.CodeServerError, errors.New("Document metadata update failed. Read back before retrying.")
		}
		response.Updated++
	}
	return response, common.CodeSuccess, nil
}

func (s *DocumentService) UploadDocumentInfos(ctx context.Context, userID string, files []*multipart.FileHeader) ([]AgentUploadDescriptor, common.ErrorCode, error) {
	data, err := NewFileService().UploadInfos(ctx, userID, files)
	if err != nil {
		return nil, common.CodeDataError, err
	}
	return data, common.CodeSuccess, nil
}

func (s *DocumentService) UploadDocumentInfoByURL(ctx context.Context, userID, rawURL string) (*AgentUploadDescriptor, common.ErrorCode, error) {
	data, err := NewFileService().UploadFromURL(ctx, userID, rawURL)
	if err != nil {
		return nil, common.CodeDataError, err
	}
	return data, common.CodeSuccess, nil
}

func validateBatchUpdateDocumentMetadatasRequest(
	selector *DocumentMetadataSelector,
	updates []DocumentMetadataUpdate,
	deletes []DocumentMetadataDelete,
) (common.ErrorCode, error) {
	for _, upd := range updates {
		if strings.TrimSpace(upd.Key) == "" || upd.Value == nil {
			return common.CodeDataError, errors.New("Each update requires key and value.")
		}
	}
	for _, del := range deletes {
		if strings.TrimSpace(del.Key) == "" {
			return common.CodeDataError, errors.New("Each delete requires key.")
		}
	}
	if selector != nil {
		if err := selector.validate(); err != nil {
			return common.CodeDataError, err
		}
	}
	return common.CodeSuccess, nil
}

func cloneDocumentMetadata(meta map[string]interface{}) map[string]interface{} {
	if meta == nil {
		return map[string]interface{}{}
	}
	cloned := make(map[string]interface{}, len(meta))
	for k, v := range meta {
		cloned[k] = cloneDocumentMetadataValue(v)
	}
	return cloned
}

func cloneDocumentMetadataValue(v interface{}) interface{} {
	switch typed := v.(type) {
	case []interface{}:
		cp := make([]interface{}, len(typed))
		copy(cp, typed)
		return cp
	case []string:
		cp := make([]interface{}, 0, len(typed))
		for _, item := range typed {
			cp = append(cp, item)
		}
		return cp
	default:
		return typed
	}
}

func applyDocumentMetadataUpdates(meta map[string]interface{}, updates []DocumentMetadataUpdate) bool {
	changed := false
	for _, upd := range updates {
		key := strings.TrimSpace(upd.Key)
		if key == "" {
			continue
		}
		normalizedValue := normalizeDocumentMetadataUpdateValue(upd.Value, upd.ValueType)
		matchProvided := upd.Match != nil && !(fmt.Sprintf("%v", upd.Match) == "")
		current, exists := meta[key]
		if !exists {
			if matchProvided {
				continue
			}
			if listVal, ok := toMetadataInterfaceSlice(normalizedValue); ok {
				meta[key] = dedupeDocumentMetadataList(listVal)
			} else {
				meta[key] = normalizedValue
			}
			changed = true
			continue
		}

		if curList, ok := toMetadataInterfaceSlice(current); ok {
			if !matchProvided {
				newList := append([]interface{}{}, curList...)
				if appendList, ok := toMetadataInterfaceSlice(normalizedValue); ok {
					newList = append(newList, appendList...)
				} else {
					newList = append(newList, normalizedValue)
				}
				newList = dedupeDocumentMetadataList(newList)
				if !reflect.DeepEqual(curList, newList) {
					meta[key] = newList
					changed = true
				}
				continue
			}

			replaced := false
			newList := make([]interface{}, 0, len(curList))
			for _, item := range curList {
				if documentMetadataValuesEqual(item, upd.Match) {
					if replacementList, ok := toMetadataInterfaceSlice(normalizedValue); ok {
						newList = append(newList, replacementList...)
					} else {
						newList = append(newList, normalizedValue)
					}
					replaced = true
				} else {
					newList = append(newList, item)
				}
			}
			newList = dedupeDocumentMetadataList(newList)
			if replaced && !reflect.DeepEqual(curList, newList) {
				meta[key] = newList
				changed = true
			}
			continue
		}

		if !matchProvided {
			if !reflect.DeepEqual(current, normalizedValue) {
				meta[key] = normalizedValue
				changed = true
			}
			continue
		}
		if documentMetadataValuesEqual(current, upd.Match) && !reflect.DeepEqual(current, normalizedValue) {
			meta[key] = normalizedValue
			changed = true
		}
	}
	return changed
}

func applyDocumentMetadataDeletes(meta map[string]interface{}, deletes []DocumentMetadataDelete) bool {
	changed := false
	for _, del := range deletes {
		key := strings.TrimSpace(del.Key)
		current, exists := meta[key]
		if key == "" || !exists {
			continue
		}

		if curList, ok := toMetadataInterfaceSlice(current); ok {
			if del.Value == nil {
				delete(meta, key)
				changed = true
				continue
			}
			newList := make([]interface{}, 0, len(curList))
			for _, item := range curList {
				if !documentMetadataValuesEqual(item, del.Value) {
					newList = append(newList, item)
				}
			}
			if len(newList) != len(curList) {
				if len(newList) == 0 {
					delete(meta, key)
				} else {
					meta[key] = newList
				}
				changed = true
			}
			continue
		}

		if del.Value == nil || documentMetadataValuesEqual(current, del.Value) {
			delete(meta, key)
			changed = true
		}
	}
	return changed
}

func toMetadataInterfaceSlice(v interface{}) ([]interface{}, bool) {
	switch typed := v.(type) {
	case []interface{}:
		cp := make([]interface{}, len(typed))
		copy(cp, typed)
		return cp, true
	case []string:
		cp := make([]interface{}, 0, len(typed))
		for _, item := range typed {
			cp = append(cp, item)
		}
		return cp, true
	default:
		return nil, false
	}
}

func dedupeDocumentMetadataList(items []interface{}) []interface{} {
	result := make([]interface{}, 0, len(items))
	seen := make(map[string]struct{}, len(items))
	for _, item := range items {
		key := fmt.Sprintf("%T:%v", item, item)
		if _, ok := seen[key]; ok {
			continue
		}
		seen[key] = struct{}{}
		result = append(result, item)
	}
	return result
}

func documentMetadataValuesEqual(a, b interface{}) bool {
	return fmt.Sprintf("%v", a) == fmt.Sprintf("%v", b)
}

func normalizeDocumentMetadataUpdateValue(value interface{}, valueType string) interface{} {
	switch strings.ToLower(strings.TrimSpace(valueType)) {
	case "list":
		if list, ok := normalizeMetadataListValue(value); ok {
			return list
		}
		return []interface{}{value}
	case "number":
		scalar, ok := firstScalarMetadataValue(value)
		if !ok {
			return value
		}
		switch typed := scalar.(type) {
		case float64, float32, int, int8, int16, int32, int64:
			return typed
		case json.Number:
			if i, err := typed.Int64(); err == nil {
				return i
			}
			if f, err := typed.Float64(); err == nil {
				return f
			}
		case string:
			trimmed := strings.TrimSpace(typed)
			if trimmed == "" {
				return ""
			}
			if i, err := strconv.ParseInt(trimmed, 10, 64); err == nil {
				return i
			}
			if f, err := strconv.ParseFloat(trimmed, 64); err == nil && !math.IsNaN(f) && !math.IsInf(f, 0) {
				return f
			}
			return trimmed
		}
		return scalar
	case "string", "time":
		if scalar, ok := firstScalarMetadataValue(value); ok {
			return fmt.Sprintf("%v", scalar)
		}
		return ""
	default:
		return value
	}
}

func normalizeMetadataListValue(value interface{}) ([]interface{}, bool) {
	switch typed := value.(type) {
	case []interface{}:
		result := make([]interface{}, 0, len(typed))
		for _, item := range typed {
			if nested, ok := normalizeMetadataListValue(item); ok {
				result = append(result, nested...)
				continue
			}
			if item != nil {
				result = append(result, item)
			}
		}
		return result, true
	case []string:
		result := make([]interface{}, 0, len(typed))
		for _, item := range typed {
			result = append(result, item)
		}
		return result, true
	default:
		return nil, false
	}
}

func firstScalarMetadataValue(value interface{}) (interface{}, bool) {
	if list, ok := normalizeMetadataListValue(value); ok {
		for _, item := range list {
			if item != nil {
				return item, true
			}
		}
		return nil, false
	}
	if value == nil {
		return nil, false
	}
	return value, true
}

// ListIngestionTasks scopes both list variants to the authenticated principal.
// The DAO accepts a page number, so it alone computes the SQL offset.
func (s *DocumentService) ListIngestionTasks(ctx context.Context, userID string, datasetID *string, page, pageSize int) ([]*entity.IngestionTask, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if strings.TrimSpace(userID) == "" {
		return nil, ErrDatasetAccessDenied
	}
	tasks := NewIngestionTaskService()
	if datasetID == nil {
		return tasks.ListByUser(userID, nil, page, pageSize)
	}
	if strings.TrimSpace(*datasetID) == "" {
		return nil, ErrDatasetAccessDenied
	}
	if _, err := s.kbDAO.GetReadableByID(ctx, *datasetID, userID); err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, ErrDatasetAccessDenied
		}
		return nil, err
	}
	return tasks.ListByUser(userID, datasetID, page, pageSize)
}

func normalizeWebDocumentName(name, contentType string, blob []byte) string {
	filename := filepath.Base(strings.ReplaceAll(strings.TrimSpace(name), "\\", "/"))
	if filepath.Ext(filename) != "" {
		return filename
	}
	lowerCT := strings.ToLower(strings.TrimSpace(strings.Split(contentType, ";")[0]))
	switch {
	case lowerCT == "application/pdf" || http.DetectContentType(blob) == "application/pdf" || bytesLooksLikePDF(blob):
		return filename + ".pdf"
	case lowerCT == "text/html" || lowerCT == "application/xhtml+xml" || looksLikeHTML(blob):
		return filename + ".html"
	default:
		return filename
	}
}

// newDatasetDocument builds a Document row for an upload, deriving parser_id,
// suffix and content hash. blob may be nil for the empty/virtual document.
func (s *DocumentService) newDatasetDocument(kb *entity.Knowledgebase, tenantID, filename, location, filetype string, parserConfig entity.JSONMap, src string, size int64, blob []byte) *entity.Document {
	docID := utility.GenerateUUID()
	zero, enabled := "0", "1"
	suffix := ""
	if i := strings.LastIndex(filename, "."); i >= 0 {
		suffix = filename[i+1:]
	}
	loc := location
	doc := &entity.Document{
		ID:           docID,
		KbID:         kb.ID,
		ParserID:     selectUploadParser(utility.FileType(filetype), filename, kb.ParserID),
		PipelineID:   kb.PipelineID,
		ParserConfig: parserConfig,
		CreatedBy:    tenantID,
		Type:         filetype,
		SourceType:   src,
		Name:         &filename,
		Location:     &loc,
		Size:         size,
		Suffix:       suffix,
		Run:          &zero,
		Status:       &enabled,
	}
	if blob != nil {
		hash := contentHashHex(blob)
		doc.ContentHash = &hash
	}
	return doc
}

// docToRawMap serialises a freshly created Document into the raw key shape the
// handler remaps (chunk_num→chunk_count, kb_id→dataset_id, parser_id→chunk_method).
func docToRawMap(doc *entity.Document) map[string]interface{} {
	m := map[string]interface{}{
		"id":            doc.ID,
		"kb_id":         doc.KbID,
		"parser_id":     doc.ParserID,
		"parser_config": map[string]interface{}(doc.ParserConfig),
		"created_by":    doc.CreatedBy,
		"type":          doc.Type,
		"source_type":   doc.SourceType,
		"size":          doc.Size,
		"chunk_num":     doc.ChunkNum,
		"token_num":     doc.TokenNum,
		"suffix":        doc.Suffix,
		"run":           "0",
	}
	if doc.Name != nil {
		m["name"] = *doc.Name
	}
	if doc.Location != nil {
		m["location"] = *doc.Location
	}
	if doc.PipelineID != nil {
		m["pipeline_id"] = *doc.PipelineID
	}
	if doc.ContentHash != nil {
		m["content_hash"] = *doc.ContentHash
	}
	return m
}

var uploadCounter = regexp.MustCompile(`^(.*)\(([0-9]+)\)$`)

func uploadNameParts(name string) (string, string) {
	if i := strings.LastIndexByte(name, '.'); i > 0 && i < len(name)-1 {
		return name[:i], name[i:]
	}
	return name, ""
}

// uniqueUploadName increments a terminal counter before the last suffix,
// including names already numbered by Python's duplicate_name.
func uniqueUploadName(name string, taken map[string]bool) string {
	if !taken[name] {
		return name
	}
	base, ext := uploadNameParts(name)
	var counter big.Int
	if parts := uploadCounter.FindStringSubmatch(base); parts != nil {
		base = strings.TrimRightFunc(parts[1], unicode.IsSpace)
		counter.SetString(parts[2], 10)
	}
	one := big.NewInt(1)
	for {
		counter.Add(&counter, one)
		candidate := base + "(" + counter.String() + ")" + ext
		if !taken[candidate] {
			return candidate
		}
	}
}

// maxUploadDocSize bounds a single uploaded file held in memory, mirroring the
// Python DOC_MAXIMUM_SIZE default (128 MiB; overridable there via MAX_CONTENT_LENGTH).
const maxUploadDocSize = 128 * 1024 * 1024

func readFileHeaderBytes(fh *multipart.FileHeader) ([]byte, error) {
	if fh.Size > maxUploadDocSize {
		return nil, fmt.Errorf("file exceeds the maximum allowed size of %d bytes", maxUploadDocSize)
	}
	src, err := fh.Open()
	if err != nil {
		return nil, err
	}
	defer src.Close()
	blob, err := io.ReadAll(io.LimitReader(src, maxUploadDocSize+1))
	if err != nil {
		return nil, err
	}
	if len(blob) > maxUploadDocSize {
		return nil, fmt.Errorf("file exceeds the maximum allowed size of %d bytes", maxUploadDocSize)
	}
	return blob, nil
}

// UploadLocalDocuments processes files independently so a bad file doesn't
// discard documents already linked by this request.
func (s *DocumentService) UploadLocalDocuments(ctx context.Context, kb *entity.Knowledgebase, userID string, files []*multipart.FileHeader, parentPath string, parserConfigOverride map[string]interface{}) ([]map[string]interface{}, []string) {
	var results []map[string]interface{}
	var failures []string
	parent := strings.Trim(parentPath, "/")
	for _, fh := range files {
		if fh == nil {
			failures = append(failures, "No file selected!")
			continue
		}
		if ctx.Err() != nil {
			failures = append(failures, "Upload canceled")
			break
		}
		name := fh.Filename
		typ := utility.FilenameType(name)
		if typ == string(utility.FileTypeOTHER) {
			failures = append(failures, name+": This type of file has not been supported yet!")
			continue
		}
		blob, err := readFileHeaderBytes(fh)
		if err != nil {
			failures = append(failures, name+": unable to read file or file too large")
			continue
		}
		merged := entity.JSONMap{}
		for k, v := range kb.ParserConfig {
			merged[k] = v
		}
		for k, v := range parserConfigOverride {
			if k == "table_column_mode" || k == "table_column_roles" {
				merged[k] = v
			}
		}
		doc := s.newDatasetDocument(kb, userID, name, parent, typ, merged, "local", int64(len(blob)), blob)
		if err = s.InsertDocument(ctx, kb, doc, blob); err != nil {
			failures = append(failures, name+": "+err.Error())
			continue
		}
		results = append(results, docToRawMap(doc))
	}
	return results, failures
}

func (s *DocumentService) UploadEmptyDocument(ctx context.Context, kb *entity.Knowledgebase, userID, name string) (map[string]interface{}, common.ErrorCode, error) {
	doc := s.newDatasetDocument(kb, userID, name, "", "virtual", kb.ParserConfig, "local", 0, nil)
	if err := s.InsertDocument(ctx, kb, doc, nil); err != nil {
		if errors.Is(err, errDuplicateDocumentName) {
			return nil, common.CodeDataError, err
		}
		return nil, common.CodeServerError, err
	}
	return docToRawMap(doc), common.CodeSuccess, nil
}

func (s *DocumentService) UploadWebDocument(ctx context.Context, kb *entity.Knowledgebase, userID, name, url string) (map[string]interface{}, common.ErrorCode, error) {
	if hasKBTeamPermission(s.db.WithContext(ctx), kb, userID) != nil {
		return nil, common.CodeAuthenticationError, ErrDatasetAccessDenied
	}
	blob, headers, _, err := fetchRemoteFileSafely(ctx, url, maxUploadDocSize)
	if err != nil {
		return nil, common.CodeDataError, errors.New("Unable to fetch the web document.")
	}
	media := headers.Get("Content-Type")
	filename := normalizeWebDocumentName(name, media, blob)
	filename, _, blob = normalizeUploadInfoContent(filename, media, blob)
	typ := utility.FilenameType(filename)
	if typ == string(utility.FileTypeOTHER) {
		return nil, common.CodeDataError, errors.New("This type of file has not been supported yet!")
	}
	doc := s.newDatasetDocument(kb, userID, filename, "", typ, kb.ParserConfig, "web", int64(len(blob)), blob)
	if err := s.InsertDocument(ctx, kb, doc, blob); err != nil {
		return nil, common.CodeServerError, err
	}
	return docToRawMap(doc), common.CodeSuccess, nil
}

var errDuplicateDocumentName = errors.New("Duplicated document name in the same dataset.")

// InsertDocument locks the dataset during name allocation. Commit the
// counter, document, folders, file and mapping together. Verify each object
// write and compensate even when a failed Put has persisted its bytes.
func (s *DocumentService) InsertDocument(ctx context.Context, kb *entity.Knowledgebase, doc *entity.Document, blob []byte) error {
	return s.insertDocument(ctx, kb, doc, blob, false)
}

func (s *DocumentService) insertDocument(ctx context.Context, kb *entity.Knowledgebase, doc *entity.Document, blob []byte, registration bool) error {
	store := storage.GetStorageFactory().GetStorage()
	var created []linkObject
	err := s.db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var current entity.Knowledgebase
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=? AND tenant_id=?", doc.KbID, kb.TenantID).Take(&current).Error; err != nil {
			return err
		}
		// Serialize first-time folder creation for uploads to different datasets of one tenant.
		var tenant entity.Tenant
		if err := tx.Clauses(clause.Locking{Strength: "NO KEY UPDATE"}).Where("id=?", current.TenantID).Take(&tenant).Error; err != nil {
			return err
		}
		if err := hasKBTeamPermission(tx, &current, doc.CreatedBy); err != nil {
			return err
		}
		names, err := s.documentDAO.ListNamesByKbID(tx, current.ID)
		if err != nil {
			return err
		}
		taken := make(map[string]bool, len(names))
		for _, name := range names {
			taken[name] = true
		}
		name := *doc.Name
		if doc.Type == "virtual" && taken[name] {
			return errDuplicateDocumentName
		}
		name = uniqueUploadName(name, taken)
		if len(name) > 255 || !safeStorageAddress(current.ID, name) || strings.Contains(name, "/") {
			return errors.New("invalid document name")
		}
		doc.Name = &name
		if registration {
			// The dataset may have switched canvases since the visibility check.
			// Snapshot the ID and its node parameters under the same write lock.
			doc.PipelineID = current.PipelineID
			doc.ParserConfig = current.ParserConfig
		}
		if doc.ParserConfig == nil {
			doc.ParserConfig = entity.JSONMap{}
		}
		if !registration && doc.Type != "virtual" {
			key := name
			if *doc.Location != "" {
				key = *doc.Location + "/" + key
			}
			checker, ok := store.(agentUploadObjectChecker)
			if !ok {
				return errors.New("object verification unavailable")
			}
			for {
				if len(key) > 255 || !safeStorageAddress(current.ID, key) {
					return errors.New("invalid document path")
				}
				exists, err := checker.ObjectExistsContext(ctx, current.ID, key)
				if err != nil {
					return err
				}
				if !exists {
					break
				}
				key += "_"
			}
			doc.Location = &key
			if err := copyLinkSource(ctx, store, current.ID, key, blob, &created); err != nil {
				return err
			}
		}
		if err := tx.Create(doc).Error; err != nil {
			return err
		}
		folder, err := s.ensureKBFolder(tx, &current, current.TenantID)
		if err != nil {
			return err
		}
		if err := s.addFileFromKB(tx, doc, folder.ID, current.TenantID); err != nil {
			return err
		}
		updated := tx.Model(&entity.Knowledgebase{}).Where("id=?", current.ID).Update("doc_num", gorm.Expr("doc_num + 1"))
		if updated.Error != nil {
			return updated.Error
		}
		if updated.RowsAffected != 1 {
			return errors.New("dataset counter was not updated")
		}
		return ctx.Err()
	})
	if err == nil || errors.Is(err, errDuplicateDocumentName) {
		return err
	}
	if len(created) > 0 {
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
		defer cancel()
		committed, err := s.reconcileUpload(cleanup, store, doc, created)
		if err != nil {
			return errors.New("document failed and object cleanup could not be confirmed")
		}
		if committed {
			return nil
		}
	}
	return errors.New("document creation failed")
}

// Reacquire the same allocation lock after rollback. The original COMMIT may
// have succeeded, or another writer may now own a previously unoccupied key.
func (s *DocumentService) reconcileUpload(ctx context.Context, store storage.Storage, doc *entity.Document, created []linkObject) (bool, error) {
	var committed bool
	err := s.db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var kb entity.Knowledgebase
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id=?", doc.KbID).Take(&kb).Error; err != nil {
			return err
		}
		var count int64
		if err := tx.Model(&entity.Document{}).Where("id=? AND kb_id=? AND location=?", doc.ID, kb.ID, doc.Location).Count(&count).Error; err != nil {
			return err
		}
		if count == 1 {
			committed = true
			return nil
		}
		for _, o := range created {
			if err := tx.Model(&entity.Document{}).Where("kb_id=? AND (location=? OR thumbnail=?)", kb.ID, o.key, o.key).Count(&count).Error; err != nil {
				return err
			}
			if count > 0 {
				continue
			}
			removeErr := store.(documentContextRemover).RemoveContext(ctx, o.bucket, o.key)
			present, checkErr := store.(agentUploadObjectChecker).ObjectExistsContext(ctx, o.bucket, o.key)
			if removeErr != nil || checkErr != nil || present {
				return errors.New("unconfirmed object removal")
			}
		}
		return nil
	})
	return committed, err
}

const knowledgebaseFolderName = ".knowledgebase"

func (s *DocumentService) ensureKBFolder(tx *gorm.DB, kb *entity.Knowledgebase, tenantID string) (*entity.File, error) {
	var root entity.File
	err := dao.ExcludeSkillFiles(tx).Where("tenant_id=? AND parent_id=id AND type=?", tenantID, FileTypeFolder).First(&root).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		id := utility.GenerateUUID()
		root = entity.File{ID: id, ParentID: id, TenantID: tenantID, CreatedBy: tenantID, Name: "/", Type: FileTypeFolder}
		err = tx.Create(&root).Error
	}
	if err != nil {
		return nil, err
	}
	kbRoot, err := s.newAFileFromKB(tx, tenantID, knowledgebaseFolderName, root.ID)
	if err != nil {
		return nil, err
	}
	return s.newAFileFromKB(tx, tenantID, kb.Name, kbRoot.ID)
}

func (s *DocumentService) newAFileFromKB(tx *gorm.DB, tenantID, name, parentID string) (*entity.File, error) {
	var folder entity.File
	err := tx.Where("tenant_id=? AND parent_id=? AND name=? AND type=? AND source_type=?", tenantID, parentID, name, FileTypeFolder, entity.FileSourceKnowledgebase).First(&folder).Error
	if err == nil {
		return &folder, nil
	}
	if !errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, err
	}
	loc := ""
	folder = entity.File{ID: utility.GenerateToken(), ParentID: parentID, TenantID: tenantID, CreatedBy: tenantID, Name: name, Type: FileTypeFolder, Location: &loc, SourceType: string(entity.FileSourceKnowledgebase)}
	return &folder, tx.Create(&folder).Error
}

func (s *DocumentService) addFileFromKB(tx *gorm.DB, doc *entity.Document, kbFolderID, tenantID string) error {
	file := entity.File{ID: utility.GenerateToken(), ParentID: kbFolderID, TenantID: tenantID, CreatedBy: doc.CreatedBy, Name: *doc.Name, Type: doc.Type, Size: doc.Size, Location: doc.Location, SourceType: string(entity.FileSourceKnowledgebase)}
	if err := tx.Create(&file).Error; err != nil {
		return err
	}
	return dao.NewFile2DocumentDAO().CreateInTransaction(tx, &entity.File2Document{ID: utility.GenerateToken(), FileID: &file.ID, DocumentID: &doc.ID})
}

// GetThumbnails returns SQL-registered thumbnails after fresh active membership checks.
func (s *DocumentService) GetThumbnails(ctx context.Context, userID string, ids []string) (map[string]*string, error) {
	if len(ids) == 0 || len(ids) > 100 {
		return nil, ErrInvalidImage
	}
	for _, id := range ids {
		if !validImageID(id) {
			return nil, ErrInvalidImage
		}
	}
	documents, err := s.documentDAO.GetByIDsAndTenantIDs(ctx, ids, userID, sharedReaderTenant(ctx))
	if err != nil {
		return nil, err
	}
	result := make(map[string]*string, len(documents))
	for _, doc := range documents {
		value := doc.Thumbnail
		if value != nil && *value != "" && !strings.HasPrefix(*value, "data:image/") {
			encoded := "/api/v1/documents/images/" + doc.KbID + "-" + url.PathEscape(*value)
			value = &encoded
		}
		result[doc.ID] = value
	}
	return result, nil
}

// prepareDocumentRerunWithDelete fences only the parsing tasks this run will
// replace. The enclosing transaction owns counter resets and queue publication.
func (s *DocumentService) prepareDocumentRerunWithDelete(ctx context.Context, batch *documentRunBatch, op documentRun, stopper *DocumentStopService, receipts *[]documentCancelReceipt) error {
	kinds := op.replacedTaskTypes()
	tasks := make([]entity.Task, 0, len(batch.previous))
	for _, task := range batch.previous {
		if slices.Contains(kinds, task.TaskType) {
			tasks = append(tasks, task)
		}
	}
	return (&DocumentDeleteService{redis: stopper.redis}).fenceDocumentTasks(ctx, batch.kb, batch.documents, tasks, receipts)
}

type DatasetDocuments struct {
	Filter   map[string]any   `json:"-"`
	Docs     []map[string]any `json:"docs"`
	Total    int64            `json:"total"`
	Page     int              `json:"page"`
	PageSize int              `json:"page_size"`
}

// ListDocumentsByDatasetIDWithOptions authorizes the actor before looking up
// matches. Metadata is resolved before pagination and reused for the response.
func (s *DocumentService) ListDocumentsByDatasetIDWithOptions(ctx context.Context, user string, opts dao.DocumentListOptions, page, pageSize int) (*DatasetDocuments, common.ErrorCode, error) {
	id, err := normalizeDatasetID(strings.TrimSpace(opts.KbID))
	if err != nil {
		return nil, common.CodeBadRequest, err
	}
	if page < 1 || pageSize < 1 || pageSize > 100 || page > (math.MaxInt/pageSize) || len(opts.Keywords) > 1024 {
		return nil, common.CodeBadRequest, fmt.Errorf("invalid document pagination or keywords")
	}
	kb, err := s.kbDAO.GetReadableByID(ctx, id, user)
	if err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, common.CodeForbidden, ErrDatasetAccessDenied
		}
		return nil, common.CodeServerError, fmt.Errorf("dataset read failed")
	}

	opts.KbID, opts.Offset, opts.Limit = id, (page-1)*pageSize, pageSize
	var metadata map[string]map[string]any
	if opts.ForFilter || len(opts.Metadata) > 0 || opts.EmptyMetadata {
		candidates, err := s.documentDAO.ListIDsByKBIDWithOptions(s.db.WithContext(ctx), opts, s.docEngine == nil)
		if err != nil {
			return nil, common.CodeServerError, fmt.Errorf("failed to get documents")
		}
		matches, fields, err := s.applyDocumentMetadataFilter(ctx, kb, opts, candidates)
		if err != nil {
			return nil, common.CodeServerError, err
		}
		if opts.ForFilter {
			return s.GetDocumentFiltersByDatasetID(matches, fields), common.CodeSuccess, nil
		}
		opts.DocIDFilterApplied = true
		opts.DocIDs = make([]string, len(matches))
		for i, doc := range matches {
			opts.DocIDs[i] = doc.ID
		}
		metadata = fields
	}
	rows, total, err := s.documentDAO.ListByKBIDWithOptions(s.db.WithContext(ctx), kb.TenantID, opts)
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("document list failed")
	}
	if metadata == nil {
		documents := make([]entity.Document, len(rows))
		for i := range rows {
			documents[i] = rows[i].Document
		}
		metadata, err = s.datasetDocumentMetadata(ctx, kb, documents)
		if err != nil {
			return nil, common.CodeServerError, err
		}
	}
	result := &DatasetDocuments{Docs: make([]map[string]any, 0, len(rows)), Total: total, Page: page, PageSize: pageSize}
	for _, doc := range rows {
		row := mapDocumentListItem(&doc)
		fields := metadata[doc.ID]
		if fields == nil {
			fields = map[string]any{}
		}
		row["meta_fields"] = fields
		result.Docs = append(result.Docs, row)
	}
	return result, common.CodeSuccess, nil
}

// A key can match any requested value. Different keys must all match the
// same document. Empty metadata is an explicit selection, not a missing filter.
func (s *DocumentService) applyDocumentMetadataFilter(ctx context.Context, kb *entity.Knowledgebase, opts dao.DocumentListOptions, candidates []entity.Document) ([]entity.Document, map[string]map[string]any, error) {
	matches := make([]entity.Document, 0, len(candidates))
	metadata := map[string]map[string]any{}
	for batch := range slices.Chunk(candidates, 256) {
		fields, err := s.datasetDocumentMetadata(ctx, kb, batch)
		if err != nil {
			return nil, nil, err
		}
		for _, doc := range batch {
			current := fields[doc.ID]
			if opts.EmptyMetadata {
				if len(current) > 0 {
					continue
				}
			} else {
				matched := true
				for key, wanted := range opts.Metadata {
					values := documentMetadataLabels(current[key])
					if !slices.ContainsFunc(wanted, func(v string) bool { return values[v] }) {
						matched = false
						break
					}
				}
				if !matched {
					continue
				}
			}
			matches = append(matches, doc)
			metadata[doc.ID] = current
		}
	}
	return matches, metadata, nil
}

func documentMetadataLabels(value any) map[string]bool {
	labels := map[string]bool{}
	switch typed := value.(type) {
	case []any:
		for _, item := range typed {
			if item != nil {
				labels[fmt.Sprint(item)] = true
			}
		}
	case []string:
		for _, item := range typed {
			labels[item] = true
		}
	case nil:
	default:
		labels[fmt.Sprint(typed)] = true
	}
	return labels
}

// GetDocumentFiltersByDatasetID counts each metadata value once per document.
func (s *DocumentService) GetDocumentFiltersByDatasetID(documents []entity.Document, metadata map[string]map[string]any) *DatasetDocuments {
	filter := s.documentDAO.GetFilterByKBID(documents)
	counts := map[string]map[string]int64{"empty_metadata": {"true": 0}}
	for _, doc := range documents {
		fields := metadata[doc.ID]
		if len(fields) == 0 {
			counts["empty_metadata"]["true"]++
			continue
		}
		for key, value := range fields {
			if key == "id" || key == "kb_id" || key == "empty_metadata" {
				continue
			}
			for label := range documentMetadataLabels(value) {
				if counts[key] == nil {
					counts[key] = map[string]int64{}
				}
				counts[key][label]++
			}
		}
	}
	filter["metadata"] = counts
	return &DatasetDocuments{Total: int64(len(documents)), Filter: filter}
}

func (s *DocumentService) datasetDocumentMetadata(ctx context.Context, kb *entity.Knowledgebase, documents []entity.Document) (map[string]map[string]any, error) {
	metadata := make(map[string]map[string]any, len(documents))
	if len(documents) == 0 {
		return metadata, nil
	}
	if s.docEngine == nil {
		if s.engineType != server.EngineType("") {
			return nil, fmt.Errorf("configured document metadata engine is unavailable")
		}
		for _, doc := range documents {
			if doc.MetaFields != nil {
				metadata[doc.ID] = *doc.MetaFields
			}
		}
		return metadata, nil
	}
	ids := make([]string, 0, len(documents))
	allowed := map[string]bool{}
	for _, doc := range documents {
		ids = append(ids, doc.ID)
		allowed[doc.ID] = true
	}
	result, err := s.metadataSvc.SearchMetadataContext(ctx, kb.ID, kb.TenantID, ids, len(ids))
	if err != nil || result == nil {
		return nil, fmt.Errorf("document metadata read failed")
	}
	for _, chunk := range result.Chunks {
		id, ok := chunk["id"].(string)
		if !ok || !allowed[id] || chunk["kb_id"] != kb.ID {
			return nil, fmt.Errorf("metadata document scope mismatch")
		}
		if _, duplicate := metadata[id]; duplicate {
			return nil, fmt.Errorf("duplicate document metadata")
		}
		fields, err := decodeDocumentMetadata(chunk["meta_fields"])
		if err != nil {
			return nil, fmt.Errorf("invalid document metadata")
		}
		metadata[id] = fields
	}
	return metadata, ctx.Err()
}

// ApplyDocumentCounts adds only the change since the last committed run.
// The caller must hold the document and dataset locks for this transaction.
func (s *DocumentService) ApplyDocumentCounts(tx *gorm.DB, doc *entity.Document, chunks, tokens int64, duration float64) error {
	if chunks < 0 || tokens < 0 || doc.ChunkNum < 0 || doc.TokenNum < 0 {
		return fmt.Errorf("invalid document counts")
	}
	if err := s.documentDAO.SetIngestionCounts(tx, doc, chunks, tokens, duration); err != nil {
		return err
	}
	result := tx.Model(&entity.Knowledgebase{}).Where("id=? AND status=?", doc.KbID, "1").Updates(map[string]any{
		"chunk_num": gorm.Expr("GREATEST(COALESCE(chunk_num,0)+?,0)", chunks-doc.ChunkNum),
		"token_num": gorm.Expr("GREATEST(COALESCE(token_num,0)+?,0)", tokens-doc.TokenNum),
	})
	if result.Error != nil {
		return result.Error
	}
	if result.RowsAffected != 1 {
		return gorm.ErrRecordNotFound
	}
	return nil
}

// SQL chat prompts and deletion retain backend-specific semantics. Prefer
// the injected store; legacy adapters can still inherit the server setting.
func documentEngineType(store engine.DocEngine) server.EngineType {
	if kind := engine.Type(store); kind != "unknown" {
		return server.EngineType(kind)
	}
	if cfg := server.GetConfig(); cfg != nil {
		return cfg.DocEngine.Type
	}
	return ""
}
