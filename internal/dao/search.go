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
	"strings"

	"gorm.io/gorm"

	"multirag/internal/entity"
)

// SearchDAO search data access object
type SearchDAO struct{}

// NewSearchDAO create search DAO
func NewSearchDAO() *SearchDAO {
	return &SearchDAO{}
}

// SearchDetailRow represents the joined detail payload used by the
// share-detail endpoint.
type SearchDetailRow struct {
	ID           string         `gorm:"column:id"`
	Avatar       *string        `gorm:"column:avatar"`
	TenantID     string         `gorm:"column:tenant_id"`
	Name         string         `gorm:"column:name"`
	Description  *string        `gorm:"column:description"`
	CreatedBy    string         `gorm:"column:created_by"`
	SearchConfig entity.JSONMap `gorm:"column:search_config;type:jsonb"`
	UpdateTime   *int64         `gorm:"column:update_time"`
	Nickname     *string        `gorm:"column:nickname"`
	TenantAvatar *string        `gorm:"column:tenant_avatar"`
}

// ListByTenantIDs list searches by tenant IDs with pagination and filtering
func (dao *SearchDAO) ListByTenantIDs(ctx context.Context, db *gorm.DB, tenantIDs []string, userID string, page, pageSize int, orderby string, desc bool, keywords string) ([]*entity.SearchListItem, int64, error) {
	var searches []*entity.SearchListItem
	var total int64

	query := db.WithContext(ctx).Model(&entity.Search{}).
		Joins("JOIN t_ai_tenants ON t_ai_tenants.id = t_ai_search.tenant_id AND t_ai_tenants.status = ?", "1").
		Where("t_ai_search.status = ?", string(entity.StatusValid)).
		Where("EXISTS (SELECT 1 FROM t_ai_user_tenants ut WHERE ut.tenant_id=t_ai_search.tenant_id AND ut.user_id=? AND ut.status='1' AND ut.role IN ?)", userID, []string{"owner", "admin", "normal"})
	if tenantIDs != nil {
		query = query.Where("t_ai_search.tenant_id IN ?", tenantIDs)
	}
	if keywords != "" {
		query = query.Where("LOWER(t_ai_search.name) LIKE ?", "%"+strings.ToLower(keywords)+"%")
	}
	switch orderby {
	case "name", "create_time", "update_time", "create_date", "update_date", "id":
	default:
		orderby = "create_time"
	}
	direction := " ASC"
	if desc {
		direction = " DESC"
	}
	query = query.Order("t_ai_search." + orderby + direction).Order("t_ai_search.id" + direction)

	// Count total
	if err := query.Count(&total).Error; err != nil {
		return nil, 0, err
	}

	query = query.Select("t_ai_search.*, owner_profile.nickname, owner_profile.avatar AS tenant_avatar").
		Joins("LEFT JOIN t_ai_users owner_profile ON owner_profile.id = t_ai_search.tenant_id AND owner_profile.status = ?", "1")
	if page > 0 && pageSize > 0 {
		query = query.Offset((page - 1) * pageSize).Limit(pageSize)
	}
	if err := query.Scan(&searches).Error; err != nil {
		return nil, 0, err
	}
	return searches, total, nil
}

// GetByID gets search by ID
func (dao *SearchDAO) GetByID(ctx context.Context, db *gorm.DB, id string) (*entity.Search, error) {
	var search entity.Search
	err := db.WithContext(ctx).Where("id = ?", id).First(&search).Error
	if err != nil {
		return nil, err
	}
	return &search, nil
}

// GetDetailByID retrieves the share-detail payload by joining the search app
// with its owner profile, matching Python SearchService.get_detail.
func (dao *SearchDAO) GetDetailByID(ctx context.Context, db *gorm.DB, searchID string) (*SearchDetailRow, error) {
	var detail SearchDetailRow
	err := db.WithContext(ctx).Table("t_ai_search AS search").
		Select(`
			search.id,
			search.avatar,
			search.tenant_id,
			search.name,
			search.description,
			search.created_by,
			search.search_config,
			search.update_time,
			owner.nickname,
			owner.avatar AS tenant_avatar
		`).
		Joins("JOIN t_ai_users AS owner ON owner.id = search.tenant_id AND owner.status = ? AND owner.is_active", "1").
		Joins("JOIN t_ai_tenants AS tenant ON tenant.id = search.tenant_id AND tenant.status = ?", "1").
		Where("search.id = ? AND search.status = ?", searchID, "1").
		Scan(&detail).Error
	if err != nil {
		return nil, err
	}
	if detail.ID == "" {
		return nil, nil
	}
	return &detail, nil
}

// GetByNameAndTenant gets search by name and tenant ID
func (dao *SearchDAO) GetByNameAndTenant(ctx context.Context, db *gorm.DB, name string, tenantID string) ([]*entity.Search, error) {
	var searches []*entity.Search
	err := db.WithContext(ctx).Where("name = ? AND tenant_id = ? AND status = ?", name, tenantID, "1").Find(&searches).Error
	return searches, err
}

// Create creates a new search
func (dao *SearchDAO) Create(ctx context.Context, db *gorm.DB, search *entity.Search) error {
	return db.WithContext(ctx).Create(search).Error
}

// QueryByTenantIDAndID checks if a search exists with given tenant_id and id
// Reference: Python SearchService.query(tenant_id=tenant.tenant_id, id=search_id)
// Used for permission verification in detail API
func (dao *SearchDAO) QueryByTenantIDAndID(ctx context.Context, db *gorm.DB, tenantID string, searchID string) ([]*entity.Search, error) {
	var searches []*entity.Search
	err := db.WithContext(ctx).Where("tenant_id = ? AND id = ? AND status = ?", tenantID, searchID, "1").Find(&searches).Error
	return searches, err
}

// DeleteByID deletes a search by ID (soft delete by setting status to "0")
// Reference: Python common_service.py::delete_by_id
func (dao *SearchDAO) DeleteByID(ctx context.Context, db *gorm.DB, tenantID, id string) error {
	result := db.WithContext(ctx).Model(&entity.Search{}).Where("tenant_id = ? AND created_by = ? AND id = ? AND status = ?", tenantID, tenantID, id, "1").Update("status", "0")
	if result.Error == nil && result.RowsAffected != 1 {
		return gorm.ErrRecordNotFound
	}
	return result.Error
}

// Accessible4Deletion checks if a search can be deleted by a specific user
// Reference: Python search_service.py::accessible4deletion
// Returns true if the search exists, is valid, and was created by the user;
// a missing row means "not authorized" (false, nil), only real DB failures return an error
func (dao *SearchDAO) Accessible4Deletion(ctx context.Context, db *gorm.DB, searchID string, userID string) (bool, error) {
	var count int64
	err := db.WithContext(ctx).Model(&entity.Search{}).Where("id = ? AND tenant_id = ? AND created_by = ? AND status = ?", searchID, userID, userID, "1").Count(&count).Error
	return count > 0, err
}

// GetByTenantIDAndID gets search by tenant ID and search ID
// Reference: Python SearchService.query(tenant_id=tenant_id, id=search_id)
func (dao *SearchDAO) GetByTenantIDAndID(ctx context.Context, db *gorm.DB, tenantID string, searchID string) (*entity.Search, error) {
	var search entity.Search
	err := db.WithContext(ctx).Where("tenant_id = ? AND id = ? AND status = ?", tenantID, searchID, "1").First(&search).Error
	if err != nil {
		return nil, err
	}
	return &search, nil
}

// UpdateByID updates search by ID
// Reference: Python common_service.py::update_by_id
func (dao *SearchDAO) UpdateByID(ctx context.Context, db *gorm.DB, id string, updates map[string]interface{}) error {
	return db.WithContext(ctx).Model(&entity.Search{}).Where("id = ?", id).Updates(updates).Error
}
