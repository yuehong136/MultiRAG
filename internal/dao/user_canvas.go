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
	"fmt"
	"strings"

	"multirag/internal/entity"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
)

var userCanvasOrderableColumns = map[string]struct{}{
	"id":              {},
	"user_id":         {},
	"title":           {},
	"permission":      {},
	"canvas_type":     {},
	"canvas_category": {},
	"create_time":     {},
	"create_date":     {},
	"update_time":     {},
	"update_date":     {},
}

func userCanvasOrderClause(orderby string, desc bool) string {
	if _, ok := userCanvasOrderableColumns[orderby]; !ok {
		orderby = "create_time"
	}
	if desc {
		return orderby + " DESC"
	}
	return orderby + " ASC"
}

// UserCanvasDAO user canvas data access object
type UserCanvasDAO struct{}

// NewUserCanvasDAO create user canvas DAO
func NewUserCanvasDAO() *UserCanvasDAO {
	return &UserCanvasDAO{}
}

// Create user canvas
func (dao *UserCanvasDAO) Create(userCanvas *entity.UserCanvas) error {
	return DB.Create(userCanvas).Error
}

// GetByID get user canvas by ID
func (dao *UserCanvasDAO) GetByID(id string) (*entity.UserCanvas, error) {
	var canvas entity.UserCanvas
	err := DB.Where("id = ?", id).First(&canvas).Error
	if err != nil {
		return nil, err
	}
	return &canvas, nil
}

// Update update user canvas
func (dao *UserCanvasDAO) Update(userCanvas *entity.UserCanvas) error {
	return DB.Save(userCanvas).Error
}

// Delete delete user canvas
func (dao *UserCanvasDAO) Delete(id string) error {
	return DB.Delete(&entity.UserCanvas{}, id).Error
}

// GetList get canvases list with pagination and filtering
// Similar to Python UserCanvasService.get_list
func (dao *UserCanvasDAO) GetList(
	tenantID string,
	pageNumber, itemsPerPage int,
	orderby string,
	desc bool,
	id, title string,
	canvasCategory, canvasType string,
) ([]*entity.UserCanvas, error) {

	query := DB.Model(&entity.UserCanvas{}).
		Where("user_id = ?", tenantID)

	if id != "" {
		query = query.Where("id = ?", id)
	}
	if title != "" {
		query = query.Where("title = ?", title)
	}
	if canvasCategory != "" {
		query = query.Where("canvas_category = ?", canvasCategory)
	} else {
		// Default to agent category
		query = query.Where("canvas_category = ?", "agent_canvas")
	}

	if canvasType != "" {
		query = query.Where("canvas_type = ?", canvasType)
	}
	query = query.Order(userCanvasOrderClause(orderby, desc))

	// Pagination
	if pageNumber > 0 && itemsPerPage > 0 {
		offset := (pageNumber - 1) * itemsPerPage
		query = query.Offset(offset).Limit(itemsPerPage)
	}

	var canvases []*entity.UserCanvas
	err := query.Find(&canvases).Error
	return canvases, err
}

// GetAllCanvasesByTenantIDs get all permitted canvases by tenant IDs
// Similar to Python UserCanvasService.get_all_agents_by_tenant_ids
func (dao *UserCanvasDAO) GetAllCanvasesByTenantIDs(tenantIDs []string, userID string) ([]*CanvasBasicInfo, error) {

	query := DB.Model(&entity.UserCanvas{}).
		Select("id, avatar, title, permission, canvas_type, canvas_category").
		Where("user_id IN (?) AND permission = ?", tenantIDs, "team").
		Or("user_id = ?", userID).
		Order("create_time ASC")

	var results []*CanvasBasicInfo
	err := query.Scan(&results).Error
	return results, err
}

// GetByCanvasID get user canvas by canvas ID (alias for GetByID)
func (dao *UserCanvasDAO) GetByCanvasID(canvasID string) (*entity.UserCanvas, error) {
	return dao.GetByID(canvasID)
}

// UpdateTagsOwned holds the authorized row through the owner-scoped write.
// The lock also makes unchanged MySQL writes succeed without an unscoped fallback.
func (dao *UserCanvasDAO) UpdateTagsOwned(ctx context.Context, userID, canvasID, tags string) error {
	return DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var row entity.UserCanvas
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Select("id").
			Where("id = ? AND user_id = ?", canvasID, userID).Take(&row).Error; err != nil {
			return err
		}
		return tx.Model(&entity.UserCanvas{}).Where("id = ? AND user_id = ?", canvasID, userID).Update("tags", tags).Error
	})
}

// CanvasBasicInfo basic canvas information for list responses
type CanvasBasicInfo struct {
	ID             string  `gorm:"column:id" json:"id"`
	Avatar         *string `gorm:"column:avatar" json:"avatar,omitempty"`
	Title          *string `gorm:"column:title" json:"title,omitempty"`
	Permission     string  `gorm:"column:permission" json:"permission"`
	CanvasType     *string `gorm:"column:canvas_type" json:"canvas_type,omitempty"`
	CanvasCategory string  `gorm:"column:canvas_category" json:"canvas_category"`
}

// DeleteByUserID deletes all canvases by user ID (hard delete)
func (dao *UserCanvasDAO) DeleteByUserID(userID string) (int64, error) {
	result := DB.Unscoped().Where("user_id = ?", userID).Delete(&entity.UserCanvas{})
	return result.RowsAffected, result.Error
}

// GetAllCanvasIDsByUserID gets all canvas IDs by user ID
func (dao *UserCanvasDAO) GetAllCanvasIDsByUserID(userID string) ([]string, error) {
	var canvasIDs []string
	err := DB.Model(&entity.UserCanvas{}).
		Where("user_id = ?", userID).
		Pluck("id", &canvasIDs).Error
	return canvasIDs, err
}

// UserCanvasListItem is the joined row returned by ListByTenantIDs.
type UserCanvasListItem struct {
	ID             string  `gorm:"column:id"`
	Avatar         *string `gorm:"column:avatar"`
	Title          *string `gorm:"column:title"`
	Description    *string `gorm:"column:description"`
	Permission     string  `gorm:"column:permission"`
	UserID         string  `gorm:"column:user_id"`
	TenantID       string  `gorm:"column:tenant_id"`
	Nickname       *string `gorm:"column:nickname"`
	TenantAvatar   *string `gorm:"column:tenant_avatar"`
	CanvasType     *string `gorm:"column:canvas_type"`
	CanvasCategory string  `gorm:"column:canvas_category"`
	Tags           string  `gorm:"column:tags"`
	CreateTime     *int64  `gorm:"column:create_time"`
	UpdateTime     *int64  `gorm:"column:update_time"`
}

// Select only the public catalog fields, omitting DSL and other state.
func (dao *UserCanvasDAO) ListByTenantIDs(ctx context.Context, ownerIDs []string, userID string, page, pageSize int, orderby string, desc bool, keywords, category, canvasType string, tags []string) ([]*UserCanvasListItem, int64, error) {
	rows := []*UserCanvasListItem{}
	if len(ownerIDs) == 0 {
		return rows, 0, nil
	}
	switch orderby {
	case "create_time", "update_time", "title", "id":
	default:
		return nil, 0, fmt.Errorf("invalid orderby")
	}
	base := visibleCanvasQuery(ctx, userID).Where("t_ai_user_canvases.user_id IN ?", ownerIDs).Where("t_ai_user_canvases.canvas_category = ?", category)
	if canvasType != "" {
		base = base.Where("t_ai_user_canvases.canvas_type = ?", canvasType)
	}
	if keywords != "" {
		base = base.Where("LOWER(t_ai_user_canvases.title) LIKE LOWER(?)", "%"+keywords+"%")
	}
	if len(tags) > 0 {
		// CSV tokens may have surrounding whitespace in imported canvases.
		base = base.Where("EXISTS (SELECT 1 FROM unnest(string_to_array(t_ai_user_canvases.tags, ',')) AS token WHERE btrim(token) IN ?)", tags)
	}
	var total int64
	if err := base.Count(&total).Error; err != nil {
		return nil, 0, err
	}
	query := base.Select(`t_ai_user_canvases.id,t_ai_user_canvases.avatar,t_ai_user_canvases.title,t_ai_user_canvases.description,
 t_ai_user_canvases.permission,t_ai_user_canvases.user_id,t_ai_user_canvases.user_id AS tenant_id,
 owner.nickname,owner.avatar AS tenant_avatar,t_ai_user_canvases.canvas_type,t_ai_user_canvases.canvas_category,
 t_ai_user_canvases.tags,t_ai_user_canvases.create_time,t_ai_user_canvases.update_time`).
		Order(clause.OrderByColumn{Column: clause.Column{Table: "t_ai_user_canvases", Name: orderby}, Desc: desc}).
		Order(clause.OrderByColumn{Column: clause.Column{Table: "t_ai_user_canvases", Name: "id"}, Desc: desc})
	if page > 0 && pageSize > 0 {
		query = query.Offset((page - 1) * pageSize).Limit(pageSize)
	}
	if err := query.Scan(&rows).Error; err != nil {
		return nil, 0, err
	}
	return rows, total, nil
}

// ListTags counts each tag at most once per visible canvas.
func (dao *UserCanvasDAO) ListTags(ctx context.Context, userID, category string) (map[string]int, error) {
	base := visibleCanvasQuery(ctx, userID)
	if category != "" {
		base = base.Where("t_ai_user_canvases.canvas_category = ?", category)
	}
	var fields []string
	if err := base.Pluck("t_ai_user_canvases.tags", &fields).Error; err != nil {
		return nil, err
	}
	counts := make(map[string]int)
	for _, raw := range fields {
		seen := make(map[string]bool)
		for tag := range strings.SplitSeq(raw, ",") {
			tag = strings.TrimSpace(tag)
			if tag != "" && !seen[tag] {
				counts[tag]++
				seen[tag] = true
			}
		}
	}
	return counts, nil
}

// UpdateFields applies the validated patch inside the transaction holding the owner and canvas locks.
func (dao *UserCanvasDAO) UpdateFields(tx *gorm.DB, userID, canvasID string, fields map[string]any) (int64, error) {
	result := tx.Model(&entity.UserCanvas{}).Where("id = ? AND user_id = ?", canvasID, userID).Updates(fields)
	return result.RowsAffected, result.Error
}
