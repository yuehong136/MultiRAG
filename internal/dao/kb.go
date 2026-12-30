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
	"context"
	"errors"
	"strings"
	"unicode/utf8"

	"github.com/go-sql-driver/mysql"
	"github.com/jackc/pgx/v5/pgconn"
	"gorm.io/gorm"

	"multirag/internal/entity"
)

// IsDuplicateKeyErr handles both translated GORM errors and untranslated
// driver errors returned by callers that open their own database sessions.
func IsDuplicateKeyErr(err error) bool {
	var pg *pgconn.PgError
	var my *mysql.MySQLError
	return errors.Is(err, gorm.ErrDuplicatedKey) ||
		(errors.As(err, &pg) && pg.Code == "23505") ||
		(errors.As(err, &my) && my.Number == 1062)
}

// KnowledgebaseDAO knowledge base data access object
type KnowledgebaseDAO struct{}

// NewKnowledgebaseDAO create knowledge base DAO
func NewKnowledgebaseDAO() *KnowledgebaseDAO {
	return &KnowledgebaseDAO{}
}

// Create creates a new knowledge base record
func (dao *KnowledgebaseDAO) Create(ctx context.Context, db *gorm.DB, kb *entity.Knowledgebase) error {
	return db.WithContext(ctx).Create(kb).Error
}

// Update updates a knowledge base record
func (dao *KnowledgebaseDAO) Update(ctx context.Context, db *gorm.DB, kb *entity.Knowledgebase) error {
	return db.WithContext(ctx).Save(kb).Error
}

// UpdateByID updates a knowledge base by ID with the given fields
func (dao *KnowledgebaseDAO) UpdateByID(ctx context.Context, db *gorm.DB, id string, updates map[string]interface{}) error {
	return db.WithContext(ctx).Model(&entity.Knowledgebase{}).Where("id = ?", id).Updates(updates).Error
}

// Delete soft deletes a knowledge base by setting status to invalid
func (dao *KnowledgebaseDAO) Delete(ctx context.Context, db *gorm.DB, id string) error {
	return db.WithContext(ctx).Model(&entity.Knowledgebase{}).Where("id = ?", id).Update("status", string(entity.StatusInvalid)).Error
}

// GetByID retrieves a knowledge base by ID
func (dao *KnowledgebaseDAO) GetByID(ctx context.Context, db *gorm.DB, id string) (*entity.Knowledgebase, error) {
	var kb entity.Knowledgebase
	err := db.WithContext(ctx).Where("id = ? AND status = ?", id, string(entity.StatusValid)).First(&kb).Error
	if err != nil {
		return nil, err
	}
	return &kb, nil
}

// GetByIDAndTenantID retrieves a knowledge base by ID and tenant ID
func (dao *KnowledgebaseDAO) GetByIDAndTenantID(ctx context.Context, db *gorm.DB, id, tenantID string) (*entity.Knowledgebase, error) {
	var kb entity.Knowledgebase
	err := db.WithContext(ctx).Where("id = ? AND tenant_id = ? AND status = ?", id, tenantID, string(entity.StatusValid)).First(&kb).Error
	if err != nil {
		return nil, err
	}
	return &kb, nil
}

// GetByIDs retrieves multiple knowledge bases by IDs
func (dao *KnowledgebaseDAO) GetByIDs(ctx context.Context, db *gorm.DB, ids []string) ([]*entity.Knowledgebase, error) {
	var kbs []*entity.Knowledgebase
	err := db.WithContext(ctx).Where("id IN ? AND status = ?", ids, string(entity.StatusValid)).Find(&kbs).Error
	return kbs, err
}

// GetExistingIDs checks the SQL lifecycle of dataset-owned retrieval summaries.
func (dao *KnowledgebaseDAO) GetExistingIDs(ctx context.Context, db *gorm.DB, ids []string) ([]string, error) {
	if len(ids) == 0 {
		return nil, nil
	}
	var existing []string
	err := db.WithContext(ctx).Model(&entity.Knowledgebase{}).
		Where("id IN ? AND status = ?", ids, string(entity.StatusValid)).Pluck("id", &existing).Error
	return existing, err
}

// NameSuffixes finds active suffixes using the database's case folding.
func (dao *KnowledgebaseDAO) NameSuffixes(ctx context.Context, db *gorm.DB, name, tenantID string) (map[string]bool, error) {
	n := utf8.RuneCountInString(name)
	var suffixes []string
	err := db.WithContext(ctx).Model(&entity.Knowledgebase{}).
		Select("substr(name, ?)", n+1).
		Where("tenant_id = ? AND status = ? AND lower(substr(name, 1, ?)) = lower(?)", tenantID, string(entity.StatusValid), n, name).
		Scan(&suffixes).Error
	if err != nil {
		return nil, err
	}
	used := make(map[string]bool, len(suffixes))
	for _, suffix := range suffixes {
		used[suffix] = true
	}
	return used, nil
}

// GetByName retrieves a knowledge base by name and tenant ID
func (dao *KnowledgebaseDAO) GetByName(ctx context.Context, db *gorm.DB, name, tenantID string) (*entity.Knowledgebase, error) {
	var kb entity.Knowledgebase
	err := db.WithContext(ctx).Where("LOWER(name) = LOWER(?) AND tenant_id = ? AND status = ?", name, tenantID, string(entity.StatusValid)).First(&kb).Error
	if err != nil {
		return nil, err
	}
	return &kb, nil
}

// GetByCreatedBy retrieves knowledge bases created by a specific user
func (dao *KnowledgebaseDAO) GetByCreatedBy(ctx context.Context, db *gorm.DB, createdBy string) ([]*entity.Knowledgebase, error) {
	var kbs []*entity.Knowledgebase
	err := db.WithContext(ctx).Where("created_by = ? AND status = ?", createdBy, string(entity.StatusValid)).Find(&kbs).Error
	return kbs, err
}

// Query retrieves knowledge bases with filters
func (dao *KnowledgebaseDAO) Query(ctx context.Context, db *gorm.DB, filters map[string]interface{}) ([]*entity.Knowledgebase, error) {
	var kbs []*entity.Knowledgebase
	query := db.WithContext(ctx).Where("status = ?", string(entity.StatusValid))

	for key, value := range filters {
		if value != nil && value != "" {
			query = query.Where(key+" = ?", value)
		}
	}

	err := query.Find(&kbs).Error
	return kbs, err
}

// QueryOne retrieves a single knowledge base with filters
func (dao *KnowledgebaseDAO) QueryOne(ctx context.Context, db *gorm.DB, filters map[string]interface{}) (*entity.Knowledgebase, error) {
	var kb entity.Knowledgebase
	query := db.WithContext(ctx).Where("status = ?", string(entity.StatusValid))

	for key, value := range filters {
		if value != nil && value != "" {
			query = query.Where(key+" = ?", value)
		}
	}

	err := query.First(&kb).Error
	if err != nil {
		return nil, err
	}
	return &kb, nil
}

// Count returns the count of knowledge bases matching the filters
func (dao *KnowledgebaseDAO) Count(ctx context.Context, db *gorm.DB, filters map[string]interface{}) (int64, error) {
	var count int64
	query := db.WithContext(ctx).Model(&entity.Knowledgebase{}).Where("status = ?", string(entity.StatusValid))

	for key, value := range filters {
		if value != nil && value != "" {
			query = query.Where(key+" = ?", value)
		}
	}

	err := query.Count(&count).Error
	return count, err
}

// datasetsWithOwner shares the authorization predicate between results and facets.
// An owner filter can narrow this scope but cannot grant membership.
func datasetsWithOwner(ctx context.Context, db *gorm.DB, userID string) *gorm.DB {
	return db.WithContext(ctx).Model(&entity.Knowledgebase{}).
		Joins("LEFT JOIN t_ai_users ON t_ai_knowledgebases.tenant_id = t_ai_users.id").
		Where("t_ai_knowledgebases.id IN (?)", readableKnowledgebases(ctx, db, userID).Select("id"))
}

func (dao *KnowledgebaseDAO) GetOwnerFilter(ctx context.Context, db *gorm.DB, userID string) ([]entity.DatasetOwnerFilter, error) {
	owners := []entity.DatasetOwnerFilter{}
	err := datasetsWithOwner(ctx, db, userID).
		Select("t_ai_knowledgebases.tenant_id AS id, COALESCE(t_ai_users.nickname, '') AS label, COUNT(*) AS count").
		Group("t_ai_knowledgebases.tenant_id, t_ai_users.nickname").
		Order("COUNT(*) DESC, t_ai_knowledgebases.tenant_id ASC").
		Scan(&owners).Error
	return owners, err
}

// CanListAll checks the requested IDs before display filters and pagination.
func (dao *KnowledgebaseDAO) CanListAll(ctx context.Context, db *gorm.DB, userID string, ids []string) (bool, error) {
	var count int64
	err := readableKnowledgebases(ctx, db, userID).Where("id IN ?", ids).Count(&count).Error
	return len(ids) > 0 && count == int64(len(ids)), err
}

// GetByTenantIDs limits readable datasets to any explicit owners before pagination.
func (dao *KnowledgebaseDAO) GetByTenantIDs(ctx context.Context, db *gorm.DB, tenantIDs []string, userID string, pageNumber, itemsPerPage int, orderby string, desc bool, ids []string, name, keywords, parserID string) ([]*entity.KnowledgebaseListItem, int64, error) {
	var kbs []*entity.KnowledgebaseListItem
	var total int64

	query := datasetsWithOwner(ctx, db, userID).
		Select(`t_ai_knowledgebases.id, t_ai_knowledgebases.avatar, t_ai_knowledgebases.name,
			t_ai_knowledgebases.language, t_ai_knowledgebases.description, t_ai_knowledgebases.tenant_id,
			t_ai_knowledgebases.permission, t_ai_knowledgebases.doc_num, t_ai_knowledgebases.token_num,
			t_ai_knowledgebases.chunk_num, t_ai_knowledgebases.parser_id, t_ai_knowledgebases.parser_config, t_ai_knowledgebases.pagerank,
            t_ai_knowledgebases.embd_id, t_ai_knowledgebases.tenant_embd_id,
			t_ai_users.nickname, t_ai_users.avatar as tenant_avatar, t_ai_knowledgebases.update_time`)
	if len(tenantIDs) > 0 {
		query = query.Where("t_ai_knowledgebases.tenant_id IN ?", tenantIDs)
	}

	if ids != nil {
		query = query.Where("t_ai_knowledgebases.id IN ?", ids)
	}
	if name != "" {
		query = query.Where("t_ai_knowledgebases.name = ?", name)
	}
	if keywords != "" {
		query = query.Where("LOWER(t_ai_knowledgebases.name) LIKE ?", "%"+strings.ToLower(keywords)+"%")
	}

	if parserID != "" {
		query = query.Where("t_ai_knowledgebases.parser_id = ?", parserID)
	}

	if desc {
		query = query.Order("t_ai_knowledgebases." + orderby + " DESC, t_ai_knowledgebases.id DESC")
	} else {
		query = query.Order("t_ai_knowledgebases." + orderby + " ASC, t_ai_knowledgebases.id ASC")
	}

	if err := query.Count(&total).Error; err != nil {
		return nil, 0, err
	}

	offset := (pageNumber - 1) * itemsPerPage
	if err := query.Offset(offset).Limit(itemsPerPage).Scan(&kbs).Error; err != nil {
		return nil, 0, err
	}
	return kbs, total, nil
}

// GetAllByTenantIDs retrieves all permitted knowledge bases by tenant IDs
// This matches the Python get_all_kb_by_tenant_ids method
func (dao *KnowledgebaseDAO) GetAllByTenantIDs(ctx context.Context, db *gorm.DB, tenantIDs []string, userID string) ([]*entity.Knowledgebase, error) {
	var kbs []*entity.Knowledgebase

	err := db.WithContext(ctx).Where(
		"(tenant_id IN ? AND permission = ?) OR tenant_id = ?",
		tenantIDs, string(entity.TenantPermissionTeam), userID,
	).Order("create_time ASC").Find(&kbs).Error

	return kbs, err
}

// GetDetail retrieves detailed knowledge base information with joined pipeline data
// This matches the Python get_detail method
func (dao *KnowledgebaseDAO) GetDetail(ctx context.Context, db *gorm.DB, kbID string) (*entity.KnowledgebaseDetail, error) {
	var detail entity.KnowledgebaseDetail

	err := db.WithContext(ctx).Table("t_ai_knowledgebases").
		Select(`t_ai_knowledgebases.id, t_ai_knowledgebases.embd_id, t_ai_knowledgebases.avatar, t_ai_knowledgebases.name,
			t_ai_knowledgebases.language, t_ai_knowledgebases.description, t_ai_knowledgebases.permission,
			t_ai_knowledgebases.doc_num, t_ai_knowledgebases.token_num, t_ai_knowledgebases.chunk_num,
			t_ai_knowledgebases.parser_id, t_ai_knowledgebases.pipeline_id,
			t_ai_user_canvases.title as pipeline_name, t_ai_user_canvases.avatar as pipeline_avatar,
			t_ai_knowledgebases.parser_config, t_ai_knowledgebases.pagerank,
			t_ai_knowledgebases.graphrag_task_id, t_ai_knowledgebases.graphrag_task_finish_at,
			t_ai_knowledgebases.raptor_task_id, t_ai_knowledgebases.raptor_task_finish_at,
			t_ai_knowledgebases.mindmap_task_id, t_ai_knowledgebases.mindmap_task_finish_at,
			t_ai_knowledgebases.wiki_task_id, t_ai_knowledgebases.wiki_task_finish_at,
			t_ai_knowledgebases.skill_task_id, t_ai_knowledgebases.skill_task_finish_at,
			t_ai_knowledgebases.create_time, t_ai_knowledgebases.update_time`).
		Joins("LEFT JOIN t_ai_user_canvases ON t_ai_knowledgebases.pipeline_id = t_ai_user_canvases.id").
		Where("t_ai_knowledgebases.id = ? AND t_ai_knowledgebases.status = ?", kbID, string(entity.StatusValid)).
		Scan(&detail).Error

	if err != nil {
		return nil, err
	}

	return &detail, nil
}

// Accessible checks if a knowledge base is accessible by a user
// This matches the Python accessible method
func (dao *KnowledgebaseDAO) Accessible(ctx context.Context, db *gorm.DB, kbID, userID string) bool {
	_, err := dao.GetReadableByID(ctx, db, kbID, userID)
	return err == nil
}

// Accessible4Deletion checks if a knowledge base can be deleted by a user
// This matches the Python accessible4deletion method
func (dao *KnowledgebaseDAO) Accessible4Deletion(ctx context.Context, db *gorm.DB, kbID, userID string) bool {
	var count int64
	err := db.WithContext(ctx).Model(&entity.Knowledgebase{}).
		Where("id = ? AND created_by = ? AND status = ?", kbID, userID, string(entity.StatusValid)).
		Count(&count).Error

	if err != nil {
		return false
	}
	return count > 0
}

// AtomicIncreaseDocNumByID atomically increments the document count
// This matches the Python atomic_increase_doc_num_by_id method
func (dao *KnowledgebaseDAO) AtomicIncreaseDocNumByID(ctx context.Context, db *gorm.DB, kbID string) error {
	return db.WithContext(ctx).Model(&entity.Knowledgebase{}).
		Where("id = ?", kbID).
		Updates(map[string]interface{}{
			"doc_num": gorm.Expr("doc_num + 1"),
		}).Error
}

// DecreaseDocumentNum decreases document, chunk, and token counts
// This matches the Python decrease_document_num_in_delete method
func (dao *KnowledgebaseDAO) DecreaseDocumentNum(ctx context.Context, db *gorm.DB, kbID string, docNum, chunkNum, tokenNum int64) error {
	return db.WithContext(ctx).Model(&entity.Knowledgebase{}).
		Where("id = ?", kbID).
		Updates(map[string]interface{}{
			"doc_num":   gorm.Expr("doc_num - ?", docNum),
			"chunk_num": gorm.Expr("chunk_num - ?", chunkNum),
			"token_num": gorm.Expr("token_num - ?", tokenNum),
		}).Error
}

// GetKBIDsByTenantID retrieves all knowledge base IDs for a tenant
// This matches the Python get_kb_ids method
func (dao *KnowledgebaseDAO) GetKBIDsByTenantID(ctx context.Context, db *gorm.DB, tenantID string) ([]string, error) {
	var kbIDs []string
	err := db.WithContext(ctx).Model(&entity.Knowledgebase{}).
		Where("tenant_id = ? AND status = ?", tenantID, string(entity.StatusValid)).
		Pluck("id", &kbIDs).Error
	return kbIDs, err
}

// GetAllIDs retrieves all knowledge base IDs
// This matches the Python get_all_ids method
func (dao *KnowledgebaseDAO) GetAllIDs(ctx context.Context, db *gorm.DB) ([]string, error) {
	var kbIDs []string
	err := db.WithContext(ctx).Model(&entity.Knowledgebase{}).
		Where("status = ?", string(entity.StatusValid)).
		Pluck("id", &kbIDs).Error
	return kbIDs, err
}

// UpdateParserConfig updates the parser configuration with deep merge
// This matches the Python update_parser_config method
func (dao *KnowledgebaseDAO) UpdateParserConfig(ctx context.Context, db *gorm.DB, id string, config map[string]interface{}) error {
	var kb entity.Knowledgebase
	if err := db.WithContext(ctx).Where("id = ? AND status = ?", id, string(entity.StatusValid)).First(&kb).Error; err != nil {
		return err
	}

	mergedConfig := mergeConfig(kb.ParserConfig, config)
	return db.WithContext(ctx).Model(&entity.Knowledgebase{}).
		Where("id = ?", id).
		Update("parser_config", mergedConfig).Error
}

// DeleteFieldMap removes the field_map from parser_config
// This matches the Python delete_field_map method
func (dao *KnowledgebaseDAO) DeleteFieldMap(ctx context.Context, db *gorm.DB, id string) error {
	var kb entity.Knowledgebase
	if err := db.WithContext(ctx).Where("id = ? AND status = ?", id, string(entity.StatusValid)).First(&kb).Error; err != nil {
		return err
	}

	if kb.ParserConfig != nil {
		delete(kb.ParserConfig, "field_map")
		return db.WithContext(ctx).Model(&entity.Knowledgebase{}).
			Where("id = ?", id).
			Update("parser_config", kb.ParserConfig).Error
	}
	return nil
}

// GetFieldMap retrieves field mappings from multiple knowledge bases
// This matches the Python get_field_map method
func (dao *KnowledgebaseDAO) GetFieldMap(ctx context.Context, db *gorm.DB, ids []string) (map[string]interface{}, error) {
	conf := make(map[string]interface{})
	kbs, err := dao.GetByIDs(ctx, db, ids)
	if err != nil {
		return nil, err
	}

	for _, kb := range kbs {
		if kb.ParserConfig != nil {
			if fieldMap, ok := kb.ParserConfig["field_map"]; ok {
				if fm, ok := fieldMap.(map[string]interface{}); ok {
					for k, v := range fm {
						conf[k] = v
					}
				}
			}
		}
	}
	return conf, nil
}

// GetKBByIDAndUserID retrieves a knowledge base by ID and user ID with tenant join
// This matches the Python get_kb_by_id method
func (dao *KnowledgebaseDAO) GetKBByIDAndUserID(ctx context.Context, db *gorm.DB, kbID, userID string) ([]*entity.Knowledgebase, error) {
	var kbs []*entity.Knowledgebase
	err := db.WithContext(ctx).Model(&entity.Knowledgebase{}).
		Joins("JOIN t_ai_user_tenants ON t_ai_user_tenants.tenant_id = t_ai_knowledgebases.tenant_id").
		Where("t_ai_user_tenants.status = ? AND t_ai_user_tenants.role IN ?", "1", []string{"owner", "admin", "normal"}).Where("t_ai_knowledgebases.status = ? AND (t_ai_knowledgebases.created_by = ? OR t_ai_knowledgebases.permission = ?)", "1", userID, "team").Where("t_ai_knowledgebases.id = ? AND t_ai_user_tenants.user_id = ?", kbID, userID).
		Limit(1).
		Find(&kbs).Error
	return kbs, err
}

// GetKBByNameAndUserID retrieves a knowledge base by name and user ID with tenant join
// This matches the Python get_kb_by_name method
func (dao *KnowledgebaseDAO) GetKBByNameAndUserID(ctx context.Context, db *gorm.DB, kbName, userID string) ([]*entity.Knowledgebase, error) {
	var kbs []*entity.Knowledgebase
	err := db.WithContext(ctx).Model(&entity.Knowledgebase{}).
		Joins("JOIN t_ai_user_tenants ON t_ai_user_tenants.tenant_id = t_ai_knowledgebases.tenant_id").
		Where("t_ai_user_tenants.status = ? AND t_ai_user_tenants.role IN ?", "1", []string{"owner", "admin", "normal"}).Where("t_ai_knowledgebases.status = ? AND (t_ai_knowledgebases.created_by = ? OR t_ai_knowledgebases.permission = ?)", "1", userID, "team").Where("t_ai_knowledgebases.name = ? AND t_ai_user_tenants.user_id = ?", kbName, userID).
		Limit(1).
		Find(&kbs).Error
	return kbs, err
}

// GetList retrieves knowledge bases with filtering by ID and name
// This matches the Python get_list method
func (dao *KnowledgebaseDAO) GetList(ctx context.Context, db *gorm.DB, tenantIDs []string, userID string, pageNumber, itemsPerPage int, orderby string, desc bool, id, name string) ([]*entity.Knowledgebase, int64, error) {
	var kbs []*entity.Knowledgebase
	var total int64

	query := db.WithContext(ctx).Model(&entity.Knowledgebase{}).
		Where("((tenant_id IN ? AND permission = ?) OR tenant_id = ?) AND status = ?",
			tenantIDs, string(entity.TenantPermissionTeam), userID, string(entity.StatusValid))

	if id != "" {
		query = query.Where("id = ?", id)
	}
	if name != "" {
		query = query.Where("name = ?", name)
	}

	if desc {
		query = query.Order(orderby + " DESC")
	} else {
		query = query.Order(orderby + " ASC")
	}

	if err := query.Count(&total).Error; err != nil {
		return nil, 0, err
	}

	if pageNumber > 0 && itemsPerPage > 0 {
		offset := (pageNumber - 1) * itemsPerPage
		if err := query.Offset(offset).Limit(itemsPerPage).Find(&kbs).Error; err != nil {
			return nil, 0, err
		}
	} else {
		if err := query.Find(&kbs).Error; err != nil {
			return nil, 0, err
		}
	}

	return kbs, total, nil
}

// mergeConfig performs a deep merge of configuration maps
func mergeConfig(old, new map[string]interface{}) map[string]interface{} {
	result := make(map[string]interface{})
	for k, v := range old {
		result[k] = v
	}

	for k, v := range new {
		if existing, ok := result[k]; ok {
			if existingMap, ok := existing.(map[string]interface{}); ok {
				if newMap, ok := v.(map[string]interface{}); ok {
					result[k] = mergeConfig(existingMap, newMap)
					continue
				}
			}
			if existingSlice, ok := existing.([]interface{}); ok {
				if newSlice, ok := v.([]interface{}); ok {
					merged := append(existingSlice, newSlice...)
					seen := make(map[interface{}]bool)
					unique := make([]interface{}, 0)
					for _, item := range merged {
						if !seen[item] {
							seen[item] = true
							unique = append(unique, item)
						}
					}
					result[k] = unique
					continue
				}
			}
		}
		result[k] = v
	}

	return result
}

// DeleteByTenantID deletes all knowledge bases by tenant ID (hard delete)
func (dao *KnowledgebaseDAO) DeleteByTenantID(ctx context.Context, db *gorm.DB, tenantID string) (int64, error) {
	result := db.WithContext(ctx).Unscoped().Where("tenant_id = ?", tenantID).Delete(&entity.Knowledgebase{})
	return result.RowsAffected, result.Error
}

// GetKBIDsByTenantID gets all knowledge base IDs by tenant ID
func (dao *KnowledgebaseDAO) GetKBIDsByTenantIDSimple(ctx context.Context, db *gorm.DB, tenantID string) ([]string, error) {
	var kbIDs []string
	err := db.WithContext(ctx).Model(&entity.Knowledgebase{}).
		Where("tenant_id = ?", tenantID).
		Pluck("id", &kbIDs).Error
	return kbIDs, err
}

// GetReadableByID binds private/team visibility and active membership in the read.
// It avoids using a tenant-only lookup for a user-facing dataset operation.
func (dao *KnowledgebaseDAO) GetReadableByID(ctx context.Context, db *gorm.DB, id, userID string) (*entity.Knowledgebase, error) {
	var kb entity.Knowledgebase
	err := readableKnowledgebases(ctx, db, userID).Where("id = ?", id).First(&kb).Error
	return &kb, err
}

func readableKnowledgebases(ctx context.Context, db *gorm.DB, userID string) *gorm.DB {
	return db.WithContext(ctx).Model(&entity.Knowledgebase{}).
		Where("status = ?", string(entity.StatusValid)).
		Where("created_by = ? OR permission = ?", userID, string(entity.TenantPermissionTeam)).
		Where("EXISTS (SELECT 1 FROM t_ai_user_tenants AS membership WHERE membership.tenant_id = t_ai_knowledgebases.tenant_id AND membership.user_id = ? AND membership.status = ? AND membership.role IN ('owner', 'admin', 'normal'))", userID, "1").
		Where("EXISTS (SELECT 1 FROM t_ai_tenants AS owner_tenant WHERE owner_tenant.id = t_ai_knowledgebases.tenant_id AND owner_tenant.status = ?)", "1")
}

// ReadableIDByName resolves only unambiguous names. A private or inactive
// dataset never participates, even when a shared canvas supplies its name.
func (dao *KnowledgebaseDAO) ReadableIDByName(ctx context.Context, db *gorm.DB, name, userID string) (string, error) {
	var ids []string
	if err := readableKnowledgebases(ctx, db, userID).Where("name = ?", name).Limit(2).Pluck("id", &ids).Error; err != nil {
		return "", err
	}
	if len(ids) != 1 {
		return "", gorm.ErrRecordNotFound
	}
	return ids[0], nil
}

// FirstUnreadableID checks the entire selection once, in the caller's order.
// Missing and inaccessible IDs intentionally have the same result.
func (dao *KnowledgebaseDAO) FirstUnreadableID(ctx context.Context, db *gorm.DB, ids []string, actor string) (string, error) {
	var allowed []string
	if err := readableKnowledgebases(ctx, db, actor).Where("id IN ?", ids).Pluck("id", &allowed).Error; err != nil {
		return "", err
	}
	readable := make(map[string]bool, len(allowed))
	for _, id := range allowed {
		readable[id] = true
	}
	for _, id := range ids {
		if !readable[id] {
			return id, gorm.ErrRecordNotFound
		}
	}
	if len(ids) == 0 {
		return "", gorm.ErrRecordNotFound
	}
	return "", nil
}
