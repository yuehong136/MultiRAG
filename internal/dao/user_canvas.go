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
	"fmt"
	"slices"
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
func (dao *UserCanvasDAO) Create(ctx context.Context, db *gorm.DB, userCanvas *entity.UserCanvas) error {
	return db.WithContext(ctx).Create(userCanvas).Error
}

// GetByID get user canvas by ID
func (dao *UserCanvasDAO) GetByID(ctx context.Context, db *gorm.DB, id string) (*entity.UserCanvas, error) {
	var canvas entity.UserCanvas
	err := db.WithContext(ctx).Where("id = ?", id).First(&canvas).Error
	if err != nil {
		return nil, err
	}
	return &canvas, nil
}

// Update update user canvas
func (dao *UserCanvasDAO) Update(ctx context.Context, db *gorm.DB, userCanvas *entity.UserCanvas) error {
	return db.WithContext(ctx).Save(userCanvas).Error
}

// Delete delete user canvas
func (dao *UserCanvasDAO) Delete(ctx context.Context, db *gorm.DB, id string) error {
	return db.WithContext(ctx).Delete(&entity.UserCanvas{}, id).Error
}

// GetList get canvases list with pagination and filtering
// Similar to Python UserCanvasService.get_list
func (dao *UserCanvasDAO) GetList(ctx context.Context, db *gorm.DB,
	tenantID string,
	pageNumber, itemsPerPage int,
	orderby string,
	desc bool,
	id, title string,
	canvasCategory, canvasType string,
) ([]*entity.UserCanvas, error) {

	query := db.WithContext(ctx).Model(&entity.UserCanvas{}).
		Where("user_id = ?", tenantID)

	if id != "" {
		query = query.Where("id = ?", id)
	}
	if title != "" {
		query = query.Where("title = ?", title)
	}
	if canvasCategory != "" {
		query = query.Where("canvas_category = ?", canvasCategory)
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
func (dao *UserCanvasDAO) GetAllCanvasesByTenantIDs(ctx context.Context, db *gorm.DB, tenantIDs []string, userID string) ([]*CanvasBasicInfo, error) {

	query := db.WithContext(ctx).Model(&entity.UserCanvas{}).
		Select("id, avatar, title, permission, canvas_type, canvas_category").
		Where("user_id IN (?) AND permission = ?", tenantIDs, "team").
		Or("user_id = ?", userID).
		Order("create_time ASC")

	var results []*CanvasBasicInfo
	err := query.Scan(&results).Error
	return results, err
}

// GetByCanvasID get user canvas by canvas ID (alias for GetByID)
func (dao *UserCanvasDAO) GetByCanvasID(ctx context.Context, db *gorm.DB, canvasID string) (*entity.UserCanvas, error) {
	return dao.GetByID(ctx, db, canvasID)
}

// UpdateTagsOwned holds the authorized row through the owner-scoped write.
// The lock also makes unchanged MySQL writes succeed without an unscoped fallback.
func (dao *UserCanvasDAO) UpdateTagsOwned(ctx context.Context, db *gorm.DB, userID, canvasID, tags string) error {
	return db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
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
func (dao *UserCanvasDAO) DeleteByUserID(ctx context.Context, db *gorm.DB, userID string) (int64, error) {
	result := db.WithContext(ctx).Unscoped().Where("user_id = ?", userID).Delete(&entity.UserCanvas{})
	return result.RowsAffected, result.Error
}

// GetAllCanvasIDsByUserID gets all canvas IDs by user ID
func (dao *UserCanvasDAO) GetAllCanvasIDsByUserID(ctx context.Context, db *gorm.DB, userID string) ([]string, error) {
	var canvasIDs []string
	err := db.WithContext(ctx).Model(&entity.UserCanvas{}).
		Where("user_id = ?", userID).
		Pluck("id", &canvasIDs).Error
	return canvasIDs, err
}

const CompilationGroupCategory = "compilation_template_group"

var ErrCompilationGroupsUnavailable = errors.New("compilation template storage unavailable")

// UserCanvasListItem is the joined row returned by ListByTenantIDs.
type UserCanvasListItem struct {
	Type           string  `gorm:"column:type"`
	Name           *string `gorm:"column:name"`
	Scope          *string `gorm:"column:scope"`
	TemplateCount  *int    `gorm:"column:template_count"`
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
func (dao *UserCanvasDAO) ListByTenantIDs(ctx context.Context, db *gorm.DB, ownerIDs []string, userID string, page, pageSize int, orderby string, desc bool, keywords string, categories []string, canvasType string, tags []string) ([]*UserCanvasListItem, int64, error) {
	rows := []*UserCanvasListItem{}
	if len(ownerIDs) == 0 {
		return rows, 0, nil
	}
	switch orderby {
	case "create_time", "update_time", "title", "id":
	default:
		return nil, 0, fmt.Errorf("invalid orderby")
	}
	db = db.WithContext(ctx)
	includeGroups := (len(categories) == 0 || slices.Contains(categories, CompilationGroupCategory)) && slices.Contains(ownerIDs, userID) && canvasType == "" && len(tags) == 0
	// Escape user input before a case-insensitive literal substring search.
	needle := "%" + strings.NewReplacer("!", "!!", "%", "!%", "_", "!_").Replace(keywords) + "%"
	var query *gorm.DB
	if len(categories) != 1 || categories[0] != CompilationGroupCategory {
		canvases := visibleCanvasQuery(ctx, db, userID).Where("t_ai_user_canvases.user_id IN ?", ownerIDs)
		if len(categories) > 0 {
			canvases = canvases.Where("t_ai_user_canvases.canvas_category IN ?", categories)
		}
		if canvasType != "" {
			canvases = canvases.Where("t_ai_user_canvases.canvas_type = ?", canvasType)
		}
		if keywords != "" {
			canvases = canvases.Where("LOWER(t_ai_user_canvases.title) LIKE LOWER(?) ESCAPE '!'", needle)
		}
		if len(tags) > 0 {
			canvases = canvases.Where("EXISTS (SELECT 1 FROM unnest(string_to_array(t_ai_user_canvases.tags, ',')) AS token WHERE btrim(token) IN ?)", tags)
		}
		canvases = canvases.Select(`t_ai_user_canvases.id,t_ai_user_canvases.avatar,t_ai_user_canvases.title,t_ai_user_canvases.description,
 t_ai_user_canvases.permission,t_ai_user_canvases.user_id,t_ai_user_canvases.user_id AS tenant_id,
 owner.nickname,owner.avatar AS tenant_avatar,t_ai_user_canvases.canvas_type,t_ai_user_canvases.canvas_category,
 t_ai_user_canvases.tags,t_ai_user_canvases.create_time,t_ai_user_canvases.update_time,
 'agent' AS type, NULL::text AS name, NULL::text AS scope, NULL::integer AS template_count`)
		query = canvases
	}
	if includeGroups {
		// Go-only databases do not have Python's compilation schema. Do not
		// mistake an actual SQL error (or a broken table) for an empty list.
		var installed bool
		if err := db.Raw("SELECT to_regclass('t_ai_compilation_template_groups') IS NOT NULL").Scan(&installed).Error; err != nil {
			return nil, 0, err
		}
		if !installed && len(categories) != 0 {
			return nil, 0, ErrCompilationGroupsUnavailable
		}
		includeGroups = installed
	}
	if includeGroups {
		groups := db.Table("t_ai_compilation_template_groups AS g").
			Joins("JOIN t_ai_users AS owner ON owner.id=g.tenant_id AND owner.status=? AND owner.is_active=?", "1", true).
			Joins("JOIN t_ai_tenants AS tenant ON tenant.id=g.tenant_id AND tenant.status=?", "1").
			Where("g.tenant_id = ?", userID).
			Select(`g.id,NULL::text AS avatar,g.name AS title,g.description,'me' AS permission,g.tenant_id AS user_id,g.tenant_id,
 owner.nickname,owner.avatar AS tenant_avatar,NULL::text AS canvas_type,'compilation_template_group' AS canvas_category,
 '' AS tags,g.create_time,g.update_time,'compilation_template_group' AS type,g.name,g.scope,jsonb_array_length(g.templates) AS template_count`)
		if keywords != "" {
			groups = groups.Where("LOWER(g.name) LIKE LOWER(?) ESCAPE '!'", needle)
		}
		if query == nil {
			query = db.Table("(?) AS catalog", groups)
		} else {
			query = db.Table("(? UNION ALL ?) AS catalog", query, groups)
		}
	} else if query != nil {
		query = db.Table("(?) AS catalog", query)
	} else {
		return rows, 0, nil
	}
	var total int64
	if err := query.Count(&total).Error; err != nil {
		return nil, 0, err
	}
	// orderby is the allowlisted identifier above. Type breaks ties even when
	// a canvas and a template group happen to have identical IDs.
	order := " ASC NULLS LAST"
	if desc {
		order = " DESC NULLS LAST"
	}
	query = query.Order("catalog." + orderby + order).Order("catalog.id" + order).Order("catalog.type ASC")
	if page > 0 && pageSize > 0 {
		query = query.Offset((page - 1) * pageSize).Limit(pageSize)
	}
	if err := query.Scan(&rows).Error; err != nil {
		return nil, 0, err
	}
	return rows, total, nil
}

// ListTags counts each tag at most once per visible canvas.
func (dao *UserCanvasDAO) ListTags(ctx context.Context, db *gorm.DB, userID, category string) (map[string]int, error) {
	base := visibleCanvasQuery(ctx, db, userID)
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

// UpdateFields returns this write's timestamp before the owner lock is
// released. A subsequent lookup could observe another editor's save.
func (dao *UserCanvasDAO) UpdateFields(ctx context.Context, tx *gorm.DB, userID, canvasID string, fields map[string]any) (*int64, error) {
	var saved entity.UserCanvas
	result := tx.WithContext(ctx).Model(&saved).
		Clauses(clause.Returning{Columns: []clause.Column{{Name: "update_time"}}}).
		Where("id = ? AND user_id = ?", canvasID, userID).Updates(fields)
	if result.Error != nil {
		return nil, result.Error
	}
	if result.RowsAffected != 1 {
		return nil, gorm.ErrRecordNotFound
	}
	return saved.UpdateTime, nil
}
