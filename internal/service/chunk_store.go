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
	"context"
	"errors"
	"fmt"
	"gorm.io/gorm"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/entity"
	"strings"
)

type ChunkStoreService struct {
	kbDAO     *dao.KnowledgebaseDAO
	docEngine engine.DocEngine
}

func NewChunkStoreService(documentEngines ...engine.DocEngine) *ChunkStoreService {
	store := engine.Get()
	if len(documentEngines) > 0 {
		store = documentEngines[0]
	}
	return &ChunkStoreService{kbDAO: dao.NewKnowledgebaseDAO(), docEngine: store}
}

// CreateChunkStoreRequest represents the request for creating a dataset table
type CreateChunkStoreRequest struct {
	KBID       string `json:"kb_id" binding:"required"`
	VectorSize int    `json:"vector_size" binding:"required"`
	ParserID   string `json:"parser_id,omitempty"`
}

// CreateChunkStoreResponse represents the response for creating a dataset table
type CreateChunkStoreResponse struct {
	KBID       string `json:"kb_id"`
	TableName  string `json:"table_name"`
	VectorSize int    `json:"vector_size"`
}

// CreateChunkStore creates a table in the document engine for a knowledge base
func (s *ChunkStoreService) CreateChunkStore(ctx context.Context, req *CreateChunkStoreRequest) (*CreateChunkStoreResponse, common.ErrorCode, error) {
	if req == nil {
		return nil, common.CodeDataError, fmt.Errorf("request is required")
	}
	// Get KB to find tenant_id for building table name
	kb, err := s.kbDAO.GetByID(ctx, dao.DB, req.KBID)
	if err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, common.CodeDataError, fmt.Errorf("knowledge base not found: %s", req.KBID)
		}
		return nil, common.CodeServerError, fmt.Errorf("query knowledge base: %w", err)
	}

	// vector_size is required
	vecSize := req.VectorSize
	if vecSize <= 0 {
		return nil, common.CodeDataError, fmt.Errorf("vector_size must be positive")
	}

	// Build table name prefix: multirag_<tenant_id>
	tableName := fmt.Sprintf("multirag_%s", kb.TenantID)

	// Call document engine to create table
	// Full table name will be built as "{tableName}_{kb_id}"
	err = s.docEngine.CreateChunkStore(ctx, tableName, req.KBID, vecSize, req.ParserID)
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("failed to create dataset: %w", err)
	}

	return &CreateChunkStoreResponse{
		KBID:       req.KBID,
		TableName:  tableName,
		VectorSize: vecSize,
	}, common.CodeSuccess, nil
}

// DeleteChunkStore deletes the table in the document engine for a knowledge base
func (s *ChunkStoreService) DeleteChunkStore(ctx context.Context, kbID string) (common.ErrorCode, error) {
	// Get KB to find tenant_id for building table name
	kb, err := s.kbDAO.GetByID(ctx, dao.DB, kbID)
	if err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return common.CodeDataError, fmt.Errorf("knowledge base not found: %s", kbID)
		}
		return common.CodeServerError, fmt.Errorf("query knowledge base: %w", err)
	}

	// Build table name: multirag_<tenant_id>_<kb_id>
	tableName := fmt.Sprintf("multirag_%s", kb.TenantID)

	// Call document engine to delete table
	err = s.docEngine.DropChunkStore(ctx, tableName, kbID)
	if err != nil {
		return common.CodeServerError, fmt.Errorf("failed to delete table: %w", err)
	}

	return common.CodeSuccess, nil
}

// InsertChunksFromFile validates the entire uploaded batch before writing to the document store.
func (s *ChunkStoreService) InsertChunksFromFile(ctx context.Context, userID string, input common.DatasetImport) (interface{}, common.ErrorCode, error) {
	if len(input.Chunks) == 0 {
		return nil, common.CodeDataError, fmt.Errorf("no chunks found in file")
	}

	kb, err := s.kbDAO.GetReadableByID(ctx, dao.DB, input.KnowledgebaseID, userID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeForbidden, ErrDatasetAccessDenied
	}
	if err != nil {
		return nil, common.CodeServerError, err
	}
	if kb.CreatedBy != userID && kb.TenantID != userID {
		return nil, common.CodeForbidden, ErrDatasetAccessDenied
	}
	expected := "multirag_" + kb.TenantID
	for _, supplied := range []string{input.IndexName, input.TableNamePrefix} {
		if supplied != "" && supplied != expected {
			return nil, common.CodeDataError, fmt.Errorf("chunk namespace must match the authorized tenant")
		}
	}
	for _, chunk := range input.Chunks {
		docID, ok := chunk["doc_id"].(string)
		if !ok || strings.TrimSpace(docID) == "" || chunk["kb_id"] != kb.ID {
			return nil, common.CodeDataError, fmt.Errorf("chunk document and dataset identities are required")
		}
		var count int64
		if err := dao.DB.WithContext(ctx).Model(&entity.Document{}).Where("id = ? AND kb_id = ? AND status = ?", docID, kb.ID, string(entity.StatusValid)).Count(&count).Error; err != nil {
			return nil, common.CodeServerError, err
		}
		if count != 1 {
			return nil, common.CodeDataError, fmt.Errorf("chunk document does not belong to dataset")
		}
	}
	result, err := s.docEngine.InsertChunks(ctx, input.Chunks, expected, input.KnowledgebaseID)
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("failed to insert into dataset: %w", err)
	}

	return result, common.CodeSuccess, nil
}

// Accessible checks if a knowledge base is accessible by a user
func (s *ChunkStoreService) Accessible(ctx context.Context, kbID, userID string) bool {
	return s.kbDAO.Accessible(ctx, dao.DB, kbID, userID)
}
