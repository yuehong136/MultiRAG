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
	"strings"

	"github.com/lib/pq"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"
	"multirag/internal/common"
	"multirag/internal/entity"
)

// ReadableDocuments applies tenant and membership checks before pagination.
func (dao *DocumentDAO) ReadableDocuments(ctx context.Context, db *gorm.DB, userID string) *gorm.DB {
	datasets := readableKnowledgebases(ctx, db, userID).Select("id")
	actor := db.WithContext(ctx).Model(&entity.User{}).Select("id").Where("id = ? AND status = ? AND is_active = ?", userID, string(entity.StatusValid), true)
	return db.WithContext(ctx).Model(&entity.Document{}).Where("status = ? AND kb_id IN (?) AND EXISTS (?)", string(entity.StatusValid), datasets, actor)
}

// UpdateOwnedDocument uses the same owner restriction as UpdateDatasetDocument.
// Check at mutation time and update only the requested columns. Save would
// insert a stale row if a concurrent deletion completed first.
func (dao *DocumentDAO) UpdateOwnedDocument(ctx context.Context, db *gorm.DB, userID, id string, changes map[string]any) error {
	owned := db.WithContext(ctx).Model(&entity.Knowledgebase{}).Select("id").Where("tenant_id = ?", userID)
	result := dao.ReadableDocuments(ctx, db, userID).Where("id = ? AND kb_id IN (?)", id, owned).Updates(changes)
	if result.Error != nil {
		return result.Error
	}
	if result.RowsAffected != 1 {
		return gorm.ErrRecordNotFound
	}
	return nil
}

// GetByDocumentIDAndDatasetID locks and reloads the current parser configuration.
// tx must be the caller's context-bearing transaction, retained until commit.
func (dao *DocumentDAO) GetByDocumentIDAndDatasetID(ctx context.Context, tx *gorm.DB, documentID, datasetID string) (*entity.Document, error) {
	var document entity.Document
	err := tx.WithContext(ctx).Session(&gorm.Session{}).Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ? AND kb_id = ?", documentID, datasetID).Take(&document).Error
	if err != nil {
		return nil, err
	}
	// The legacy JSONMap scanner uses float64. Decode from the locked row with
	// UseNumber before a merge so existing IDs and template defaults stay exact.
	var raw []byte
	if err := tx.WithContext(ctx).Model(&entity.Document{}).Select("parser_config").Where("id = ? AND kb_id = ?", documentID, datasetID).Row().Scan(&raw); err != nil {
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
func (dao *DocumentDAO) UpdateStatus(ctx context.Context, tx *gorm.DB, id, datasetID, status string) error {
	result := tx.WithContext(ctx).Model(&entity.Document{}).Where("id = ? AND kb_id = ?", id, datasetID).UpdateColumn("status", status)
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
func (dao *DocumentDAO) Create(ctx context.Context, db *gorm.DB, document *entity.Document) error {
	return db.WithContext(ctx).Create(document).Error
}

// GetByID get document by ID
func (dao *DocumentDAO) GetByID(ctx context.Context, db *gorm.DB, id string) (*entity.Document, error) {
	var document entity.Document
	err := db.WithContext(ctx).First(&document, "id = ?", id).Error
	if err != nil {
		return nil, err
	}
	return &document, nil
}

// GetByIDs checks SQL parent existence for retrieval, including disabled rows.
// No status predicate: availability is enforced by the existing index filters.
func (dao *DocumentDAO) GetByIDs(ctx context.Context, db *gorm.DB, ids []string) ([]*entity.Document, error) {
	if len(ids) == 0 {
		return nil, nil
	}
	var documents []*entity.Document
	err := db.WithContext(ctx).Select("id", "kb_id").Where("id IN ?", ids).Find(&documents).Error
	return documents, err
}

// Update update document
func (dao *DocumentDAO) Update(ctx context.Context, db *gorm.DB, document *entity.Document) error {
	return db.WithContext(ctx).Save(document).Error
}

// UpdateByID updates document by ID with the given fields
func (dao *DocumentDAO) UpdateByID(ctx context.Context, db *gorm.DB, id string, updates map[string]interface{}) error {
	return db.WithContext(ctx).Model(&entity.Document{}).Where("id = ?", id).Updates(updates).Error
}

// Delete delete document
func (dao *DocumentDAO) Delete(ctx context.Context, db *gorm.DB, id string) error {
	return db.WithContext(ctx).Delete(&entity.Document{}, "id = ?", id).Error
}

// List list documents
func (dao *DocumentDAO) List(ctx context.Context, db *gorm.DB, offset, limit int) ([]*entity.Document, int64, error) {
	var documents []*entity.Document
	var total int64

	if err := db.WithContext(ctx).Model(&entity.Document{}).Count(&total).Error; err != nil {
		return nil, 0, err
	}

	err := db.WithContext(ctx).Preload("Author").Offset(offset).Limit(limit).Find(&documents).Error
	return documents, total, err
}

// DocumentListOptions contains filters for listing documents in a dataset.
type DocumentListOptions struct {
	KbID               string
	Keywords           string
	RunStatuses        []string
	Types              []string
	Suffixes           []string
	Name               string
	ExplicitDocID      string
	DocIDs             []string
	DocIDFilterApplied bool
	CreateTimeFrom     int64
	CreateTimeTo       int64
	OrderBy            string
	Desc               bool
	Offset             int
	Limit              int
	Metadata           map[string][]string
	MetadataCondition  *common.MetaFilterInput
	EmptyMetadata      bool
	ForFilter          bool
}

// HasListedDocument checks an explicit ID or name before applying other list filters.
func (dao *DocumentDAO) HasListedDocument(ctx context.Context, db *gorm.DB, datasetID, id, name string) (bool, error) {
	query := db.WithContext(ctx).Model(&entity.Document{}).Where("kb_id = ? AND status = ?", datasetID, string(entity.StatusValid))
	if id != "" {
		query = query.Where("id = ?", id)
	} else {
		query = query.Where("name = ?", name)
	}
	var exists bool
	err := db.WithContext(ctx).Raw("SELECT EXISTS (?)", query.Select("1")).Scan(&exists).Error
	return exists, err
}

// ListByKBIDWithOptions applies the same active-document selection to both
// the count and the page. Direct uploads need not have a file tree link.
func (dao *DocumentDAO) ListByKBIDWithOptions(ctx context.Context, db *gorm.DB, tenantID string, opts DocumentListOptions) ([]entity.DocumentListItem, int64, error) {
	query := applyDocumentListFilters(db.WithContext(ctx), opts)
	var total int64
	if err := query.Count(&total).Error; err != nil {
		return nil, 0, err
	}
	orderBy := documentListOrderColumn(opts.OrderBy)
	if opts.Desc {
		orderBy += " DESC"
	}
	var rows []entity.DocumentListItem
	err := query.Select("document.*, pipeline.title AS pipeline_name, author.nickname AS nickname").
		Joins("LEFT JOIN t_ai_user_canvases AS pipeline ON pipeline.id = document.pipeline_id AND pipeline.user_id = ?", tenantID).
		Joins("LEFT JOIN t_ai_users AS author ON author.id = document.created_by").
		Order(orderBy).Order("document.id ASC").Offset(opts.Offset).Limit(opts.Limit).Scan(&rows).Error
	return rows, total, err
}

// ListIDsByKBIDWithOptions projects the fields needed to resolve metadata
// filters before pagination. The SQL-only engine keeps metadata on this row.
func (dao *DocumentDAO) ListIDsByKBIDWithOptions(ctx context.Context, db *gorm.DB, opts DocumentListOptions, sqlMetadata bool) ([]entity.Document, error) {
	fields := "document.id"
	if sqlMetadata {
		fields += ", document.meta_fields"
	}
	if opts.ForFilter {
		fields += ", document.run, document.suffix"
	}
	var rows []entity.Document
	err := applyDocumentListFilters(db.WithContext(ctx), opts).Select(fields).Order("document.id ASC").Scan(&rows).Error
	return rows, err
}

// GetFilterByKBID summarizes exactly the rows that survived metadata filtering.
func (dao *DocumentDAO) GetFilterByKBID(rows []entity.Document) map[string]any {
	suffixes, statuses := map[string]int64{}, map[string]int64{}
	for _, row := range rows {
		if row.Suffix != "" {
			suffixes[row.Suffix]++
		}
		if row.Run != nil {
			statuses[*row.Run]++
		}
	}
	return map[string]any{"suffix": suffixes, "run_status": statuses}
}

func applyDocumentListFilters(db *gorm.DB, opts DocumentListOptions) *gorm.DB {
	query := db.Table("t_ai_documents AS document").Where("document.kb_id = ? AND document.status = ?", opts.KbID, string(entity.StatusValid))
	if term := strings.TrimSpace(opts.Keywords); term != "" {
		query = query.Where("document.name ILIKE ?", "%"+term+"%")
	}
	if len(opts.RunStatuses) > 0 {
		query = query.Where("document.run IN ?", opts.RunStatuses)
	}
	if len(opts.Types) > 0 {
		query = query.Where("document.type IN ?", opts.Types)
	}
	if len(opts.Suffixes) > 0 {
		query = query.Where("document.suffix IN ?", opts.Suffixes)
	}
	if opts.Name != "" {
		query = query.Where("document.name = ?", opts.Name)
	}
	if opts.DocIDFilterApplied {
		// ANY handles a large candidate list as one parameter. Empty selections match no rows.
		query = query.Where("document.id = ANY(?)", pq.Array(opts.DocIDs))
	}
	if opts.CreateTimeFrom > 0 {
		query = query.Where("document.create_time >= ?", opts.CreateTimeFrom)
	}
	if opts.CreateTimeTo > 0 {
		query = query.Where("document.create_time <= ?", opts.CreateTimeTo)
	}
	return query
}

func documentListOrderColumn(orderBy string) string {
	switch orderBy {
	case "update_time":
		return "document.update_time"
	case "name":
		return "document.name"
	case "size":
		return "document.size"
	case "type":
		return "document.type"
	case "run":
		return "document.run"
	default:
		return "document.create_time"
	}
}

// DeleteByTenantID deletes all documents by tenant ID (hard delete)
func (dao *DocumentDAO) DeleteByTenantID(ctx context.Context, db *gorm.DB, tenantID string) (int64, error) {
	result := db.WithContext(ctx).Unscoped().Where("tenant_id = ?", tenantID).Delete(&entity.Document{})
	return result.RowsAffected, result.Error
}

// GetAllDocIDsByKBIDs gets all document IDs by knowledge base IDs
func (dao *DocumentDAO) GetAllDocIDsByKBIDs(ctx context.Context, db *gorm.DB, kbIDs []string) ([]map[string]string, error) {
	var docs []struct {
		ID   string `gorm:"column:id"`
		KbID string `gorm:"column:kb_id"`
	}
	err := db.WithContext(ctx).Model(&entity.Document{}).Select("id, kb_id").Where("kb_id IN ?", kbIDs).Find(&docs).Error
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
func (dao *DocumentDAO) CountByTenantID(ctx context.Context, db *gorm.DB, tenantID string) (int64, error) {
	var count int64
	err := db.WithContext(ctx).Model(&entity.Document{}).Where("created_by = ?", tenantID).Count(&count).Error
	return count, err
}

// SumSizeByDatasetID returns the total document size, including an empty dataset.
func (dao *DocumentDAO) SumSizeByDatasetID(ctx context.Context, db *gorm.DB, datasetID string) (int64, error) {
	var total int64
	err := db.WithContext(ctx).Model(&entity.Document{}).
		Select("COALESCE(SUM(size), 0)").Where("kb_id = ?", datasetID).
		Scan(&total).Error
	return total, err
}

// GetParsingStatusByKBIDs aggregates one authorized page, including datasets without documents.
func (dao *DocumentDAO) GetParsingStatusByKBIDs(ctx context.Context, db *gorm.DB, kbIDs []string) (map[string]map[string]int64, error) {
	result := make(map[string]map[string]int64, len(kbIDs))
	if len(kbIDs) == 0 {
		return result, nil
	}
	statusFieldMap := map[string]string{
		string(entity.TaskStatusUnstart): "unstart_count",
		string(entity.TaskStatusRunning): "running_count",
		string(entity.TaskStatusCancel):  "cancel_count",
		string(entity.TaskStatusDone):    "done_count",
		string(entity.TaskStatusFail):    "fail_count",
	}
	for _, id := range kbIDs {
		result[id] = make(map[string]int64, len(statusFieldMap))
		for _, field := range statusFieldMap {
			result[id][field] = 0
		}
	}

	var rows []struct {
		KBID string  `gorm:"column:kb_id"`
		Run  *string `gorm:"column:run"`
		Cnt  int64   `gorm:"column:cnt"`
	}
	err := db.WithContext(ctx).Model(&entity.Document{}).
		Select("kb_id, run, COUNT(id) as cnt").
		Where("kb_id IN ?", kbIDs).
		Group("kb_id, run").
		Scan(&rows).Error
	if err != nil {
		return nil, err
	}

	for _, row := range rows {
		if row.Run == nil {
			continue
		}
		if field, ok := statusFieldMap[*row.Run]; ok {
			result[row.KBID][field] = row.Cnt
		}
	}
	return result, nil
}

func (dao *DocumentDAO) GetByNameAndKBID(ctx context.Context, tx *gorm.DB, name, kbID string) ([]*entity.Document, error) {
	var docs []*entity.Document
	err := tx.WithContext(ctx).Where("name = ? AND kb_id = ?", name, kbID).Find(&docs).Error
	return docs, err
}

// GetByKBID retrieves all documents in a knowledge base ordered by create time.
func (dao *DocumentDAO) GetByKBID(ctx context.Context, tx *gorm.DB, kbID string) ([]*entity.Document, int64, error) {
	var documents []*entity.Document
	var total int64

	query := tx.WithContext(ctx).Model(&entity.Document{}).Where("kb_id = ?", kbID)
	if err := query.Count(&total).Error; err != nil {
		return nil, 0, err
	}

	err := query.Order("create_time ASC, id ASC").Find(&documents).Error
	return documents, total, err
}

// GetChunkingConfig returns the document, dataset, and tenant fields used to
// build a parsing task digest, mirroring DocumentService.get_chunking_config.
func (dao *DocumentDAO) GetChunkingConfig(ctx context.Context, tx *gorm.DB, docID string) (map[string]interface{}, error) {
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

	err := tx.WithContext(ctx).Table("t_ai_documents AS document").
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
func (dao *DocumentDAO) ListNamesByKbID(ctx context.Context, tx *gorm.DB, kbID string) ([]string, error) {
	var names []string
	err := tx.WithContext(ctx).Model(&entity.Document{}).Where("kb_id = ? AND name IS NOT NULL", kbID).Pluck("name", &names).Error
	if err != nil {
		return nil, err
	}
	return names, nil
}

// GetByIDsAndTenantIDs restricts thumbnails to active tenant memberships, dataset
// visibility and, for a shared reader, the issuing tenant and enabled documents.
func (dao *DocumentDAO) GetByIDsAndTenantIDs(ctx context.Context, db *gorm.DB, ids []string, userID, sharedTenantID string) ([]entity.Document, error) {
	if len(ids) == 0 || userID == "" {
		return nil, nil
	}
	datasets := readableKnowledgebases(ctx, db, userID).Select("id")
	query := db.WithContext(ctx).Select("id", "kb_id", "thumbnail").Where("id IN ?", ids)
	if sharedTenantID != "" {
		datasets = datasets.Where("tenant_id = ?", sharedTenantID)
		query = query.Where("status = ?", string(entity.StatusValid))
	}
	var documents []entity.Document
	err := query.Where("kb_id IN (?)", datasets).Find(&documents).Error
	return documents, err
}

// SetIngestionCounts stores the current run's absolute totals in the
// transaction holding the document, dataset and ingestion task locks.
func (d *DocumentDAO) SetIngestionCounts(ctx context.Context, tx *gorm.DB, doc *entity.Document, chunks, tokens int64, duration float64) error {
	result := tx.WithContext(ctx).Model(&entity.Document{}).Where("id=? AND kb_id=? AND status=?", doc.ID, doc.KbID, "1").Updates(map[string]any{
		"chunk_num": chunks, "token_num": tokens, "process_duration": duration,
	})
	if result.Error != nil {
		return result.Error
	}
	if result.RowsAffected != 1 {
		return gorm.ErrRecordNotFound
	}
	return nil
}
