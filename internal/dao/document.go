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

package dao

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"
	"multirag/internal/entity"
)

// GetByDocumentIDAndDatasetID locks and reloads the current parser configuration.
// tx must be the caller's context-bearing transaction, retained until commit.
func (dao *DocumentDAO) GetByDocumentIDAndDatasetID(tx *gorm.DB, documentID, datasetID string) (*entity.Document, error) {
	var document entity.Document
	err := tx.Session(&gorm.Session{}).Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ? AND kb_id = ?", documentID, datasetID).Take(&document).Error
	if err != nil {
		return nil, err
	}
	// The legacy JSONMap scanner uses float64. Decode from the locked row with
	// UseNumber before a merge so existing IDs and template defaults stay exact.
	var raw []byte
	if err := tx.Model(&entity.Document{}).Select("parser_config").Where("id = ? AND kb_id = ?", documentID, datasetID).Row().Scan(&raw); err != nil {
		return nil, err
	}
	document.ParserConfig = entity.JSONMap{}
	if len(raw) > 0 && string(raw) != "null" {
		decoder := json.NewDecoder(bytes.NewReader(raw))
		decoder.UseNumber()
		if err := decoder.Decode(&document.ParserConfig); err != nil {
			return nil, err
		}
	}
	return &document, nil
}

// UpdateStatus changes availability only. Keep the original document edit
// timestamps even on a same-state repair, as in the Python status transaction.
func (dao *DocumentDAO) UpdateStatus(tx *gorm.DB, id, datasetID, status string) error {
	result := tx.Model(&entity.Document{}).Where("id = ? AND kb_id = ?", id, datasetID).UpdateColumn("status", status)
	if result.Error != nil {
		return result.Error
	}
	if result.RowsAffected != 1 {
		return fmt.Errorf("document unavailable during status update")
	}
	return nil
}

// DocumentDAO document data access object
type DocumentDAO struct{}

// NewDocumentDAO create document DAO
func NewDocumentDAO() *DocumentDAO {
	return &DocumentDAO{}
}

// Create create document
func (dao *DocumentDAO) Create(document *entity.Document) error {
	return DB.Create(document).Error
}

// GetByID get document by ID
func (dao *DocumentDAO) GetByID(id string) (*entity.Document, error) {
	var document entity.Document
	err := DB.First(&document, "id = ?", id).Error
	if err != nil {
		return nil, err
	}
	return &document, nil
}

// GetByIDs checks SQL parent existence for retrieval, including disabled rows.
// No status predicate: availability is enforced by the existing index filters.
func (dao *DocumentDAO) GetByIDs(ctx context.Context, ids []string) ([]*entity.Document, error) {
	if len(ids) == 0 {
		return nil, nil
	}
	var documents []*entity.Document
	err := DB.WithContext(ctx).Select("id", "kb_id").Where("id IN ?", ids).Find(&documents).Error
	return documents, err
}

// GetByAuthorID get documents by author ID
func (dao *DocumentDAO) GetByAuthorID(authorID string, offset, limit int) ([]*entity.Document, int64, error) {
	var documents []*entity.Document
	var total int64

	query := DB.Model(&entity.Document{}).Where("created_by = ?", authorID)
	if err := query.Count(&total).Error; err != nil {
		return nil, 0, err
	}

	err := query.Preload("Author").Offset(offset).Limit(limit).Find(&documents).Error
	return documents, total, err
}

// Update update document
func (dao *DocumentDAO) Update(document *entity.Document) error {
	return DB.Save(document).Error
}

// UpdateByID updates document by ID with the given fields
func (dao *DocumentDAO) UpdateByID(id string, updates map[string]interface{}) error {
	return DB.Model(&entity.Document{}).Where("id = ?", id).Updates(updates).Error
}

// Delete delete document
func (dao *DocumentDAO) Delete(id string) error {
	return DB.Delete(&entity.Document{}, "id = ?", id).Error
}

// List list documents
func (dao *DocumentDAO) List(offset, limit int) ([]*entity.Document, int64, error) {
	var documents []*entity.Document
	var total int64

	if err := DB.Model(&entity.Document{}).Count(&total).Error; err != nil {
		return nil, 0, err
	}

	err := DB.Preload("Author").Offset(offset).Limit(limit).Find(&documents).Error
	return documents, total, err
}

// ListByKBID list documents by knowledge base ID
func (dao *DocumentDAO) ListByKBID(kbID string, offset, limit int) ([]*entity.Document, int64, error) {
	var documents []*entity.Document
	var total int64

	if err := DB.Model(&entity.Document{}).Where("kb_id = ?", kbID).Count(&total).Error; err != nil {
		return nil, 0, err
	}

	err := DB.Where("kb_id = ?", kbID).Offset(offset).Limit(limit).Find(&documents).Error
	return documents, total, err
}

// DeleteByTenantID deletes all documents by tenant ID (hard delete)
func (dao *DocumentDAO) DeleteByTenantID(tenantID string) (int64, error) {
	result := DB.Unscoped().Where("tenant_id = ?", tenantID).Delete(&entity.Document{})
	return result.RowsAffected, result.Error
}

// GetAllDocIDsByKBIDs gets all document IDs by knowledge base IDs
func (dao *DocumentDAO) GetAllDocIDsByKBIDs(kbIDs []string) ([]map[string]string, error) {
	var docs []struct {
		ID   string `gorm:"column:id"`
		KbID string `gorm:"column:kb_id"`
	}
	err := DB.Model(&entity.Document{}).Select("id, kb_id").Where("kb_id IN ?", kbIDs).Find(&docs).Error
	if err != nil {
		return nil, err
	}

	result := make([]map[string]string, len(docs))
	for i, doc := range docs {
		result[i] = map[string]string{"id": doc.ID, "kb_id": doc.KbID}
	}
	return result, nil
}

// CountByTenantID counts documents by tenant ID
func (dao *DocumentDAO) CountByTenantID(tenantID string) (int64, error) {
	var count int64
	err := DB.Model(&entity.Document{}).Where("created_by = ?", tenantID).Count(&count).Error
	return count, err
}

// SumSizeByDatasetID returns the total document size, including an empty dataset.
func (dao *DocumentDAO) SumSizeByDatasetID(ctx context.Context, datasetID string) (int64, error) {
	var total int64
	err := DB.WithContext(ctx).Model(&entity.Document{}).
		Select("COALESCE(SUM(size), 0)").Where("kb_id = ?", datasetID).
		Scan(&total).Error
	return total, err
}

// GetParsingStatusByKBID aggregates document parsing status counts for a
// dataset, mirroring DocumentService.get_parsing_status_by_kb_ids in Python.
func (dao *DocumentDAO) GetParsingStatusByKBID(ctx context.Context, kbID string) (map[string]int64, error) {
	result := map[string]int64{
		"unstart_count": 0,
		"running_count": 0,
		"cancel_count":  0,
		"done_count":    0,
		"fail_count":    0,
	}

	var rows []struct {
		Run *string `gorm:"column:run"`
		Cnt int64   `gorm:"column:cnt"`
	}
	err := DB.WithContext(ctx).Model(&entity.Document{}).
		Select("run, COUNT(id) as cnt").
		Where("kb_id = ?", kbID).
		Group("run").
		Scan(&rows).Error
	if err != nil {
		return nil, err
	}

	statusFieldMap := map[string]string{
		string(entity.TaskStatusUnstart): "unstart_count",
		string(entity.TaskStatusRunning): "running_count",
		string(entity.TaskStatusCancel):  "cancel_count",
		string(entity.TaskStatusDone):    "done_count",
		string(entity.TaskStatusFail):    "fail_count",
	}
	for _, row := range rows {
		if row.Run == nil {
			continue
		}
		if field, ok := statusFieldMap[*row.Run]; ok {
			result[field] = row.Cnt
		}
	}
	return result, nil
}

func (dao *DocumentDAO) GetByNameAndKBID(tx *gorm.DB, name, kbID string) ([]*entity.Document, error) {
	var docs []*entity.Document
	err := tx.Where("name = ? AND kb_id = ?", name, kbID).Find(&docs).Error
	return docs, err
}

// GetByKBID retrieves all documents in a knowledge base ordered by create time.
func (dao *DocumentDAO) GetByKBID(tx *gorm.DB, kbID string) ([]*entity.Document, int64, error) {
	var documents []*entity.Document
	var total int64

	query := tx.Model(&entity.Document{}).Where("kb_id = ?", kbID)
	if err := query.Count(&total).Error; err != nil {
		return nil, 0, err
	}

	err := query.Order("create_time ASC, id ASC").Find(&documents).Error
	return documents, total, err
}

// GetChunkingConfig returns the document, dataset, and tenant fields used to
// build a parsing task digest, mirroring DocumentService.get_chunking_config.
func (dao *DocumentDAO) GetChunkingConfig(tx *gorm.DB, docID string) (map[string]interface{}, error) {
	var row struct {
		ID           string         `gorm:"column:id"`
		KbID         string         `gorm:"column:kb_id"`
		ParserID     string         `gorm:"column:parser_id"`
		ParserConfig entity.JSONMap `gorm:"column:parser_config;type:jsonb"`
		Size         int64          `gorm:"column:size"`
		ContentHash  *string        `gorm:"column:content_hash"`
		Language     *string        `gorm:"column:language"`
		EmbdID       string         `gorm:"column:embd_id"`
		TenantID     string         `gorm:"column:tenant_id"`
		Img2TxtID    string         `gorm:"column:img2txt_id"`
		ASRID        string         `gorm:"column:asr_id"`
		LLMID        string         `gorm:"column:llm_id"`
	}

	err := tx.Table("t_ai_documents AS document").
		Select(`
			document.id,
			document.kb_id,
			document.parser_id,
			document.parser_config,
			document.size,
			document.content_hash,
			knowledgebase.language,
			knowledgebase.embd_id,
			tenant.id AS tenant_id,
			tenant.img2txt_id,
			tenant.asr_id,
			tenant.llm_id
		`).
		Joins("JOIN t_ai_knowledgebases AS knowledgebase ON document.kb_id = knowledgebase.id").
		Joins("JOIN t_ai_tenants AS tenant ON knowledgebase.tenant_id = tenant.id").
		Where("document.id = ?", docID).
		Take(&row).Error
	if err != nil {
		return nil, err
	}

	config := map[string]interface{}{
		"id":            row.ID,
		"kb_id":         row.KbID,
		"parser_id":     row.ParserID,
		"parser_config": row.ParserConfig,
		"size":          row.Size,
		"embd_id":       row.EmbdID,
		"tenant_id":     row.TenantID,
		"img2txt_id":    row.Img2TxtID,
		"asr_id":        row.ASRID,
		"llm_id":        row.LLMID,
	}
	if row.ContentHash != nil {
		config["content_hash"] = *row.ContentHash
	} else {
		config["content_hash"] = nil
	}
	if row.Language != nil {
		config["language"] = *row.Language
	} else {
		config["language"] = nil
	}
	return config, nil
}

// ListNamesByKbID returns every document name in a dataset, used to compute a
// non-colliding upload filename (mirrors Python duplicate_name).
func (dao *DocumentDAO) ListNamesByKbID(tx *gorm.DB, kbID string) ([]string, error) {
	var names []string
	err := tx.Model(&entity.Document{}).Where("kb_id = ? AND name IS NOT NULL", kbID).Pluck("name", &names).Error
	if err != nil {
		return nil, err
	}
	return names, nil
}

// GetByIDsAndTenantIDs restricts thumbnails to active tenant memberships, dataset
// visibility and, for a shared reader, the issuing tenant and enabled documents.
func (dao *DocumentDAO) GetByIDsAndTenantIDs(ctx context.Context, ids []string, userID, sharedTenantID string) ([]entity.Document, error) {
	if len(ids) == 0 || userID == "" {
		return nil, nil
	}
	datasets := readableKnowledgebases(ctx, userID).Select("id")
	query := DB.WithContext(ctx).Select("id", "kb_id", "thumbnail").Where("id IN ?", ids)
	if sharedTenantID != "" {
		datasets = datasets.Where("tenant_id = ?", sharedTenantID)
		query = query.Where("status = ?", string(entity.StatusValid))
	}
	var documents []entity.Document
	err := query.Where("kb_id IN (?)", datasets).Find(&documents).Error
	return documents, err
}
