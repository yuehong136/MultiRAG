package dao

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"reflect"
	"time"

	"gorm.io/gorm"
	"multirag/internal/entity"
)

// UserCanvasVersionDAO reads version data without loading DSL for list requests.
type UserCanvasVersionDAO struct{}

func NewUserCanvasVersionDAO() *UserCanvasVersionDAO { return &UserCanvasVersionDAO{} }

// GetLatestReleased reads only the last publication timestamp, without the DSL.
func (d *UserCanvasVersionDAO) GetLatestReleased(ctx context.Context, db *gorm.DB, canvasID string) (*int64, error) {
	var result struct{ LastPublishTime *int64 }
	err := db.WithContext(ctx).Model(&entity.UserCanvasVersion{}).
		Select("MAX(update_time) AS last_publish_time").
		Where("user_canvas_id = ? AND release = ?", canvasID, true).Scan(&result).Error
	return result.LastPublishTime, err
}

// GetLatestReleaseTimes returns the creation time of each canvas's latest
// released version. A draft can be promoted long after it was first saved.
func (d *UserCanvasVersionDAO) GetLatestReleaseTimes(ctx context.Context, db *gorm.DB, canvasIDs []string) (map[string]int64, error) {
	times := make(map[string]int64, len(canvasIDs))
	if len(canvasIDs) == 0 {
		return times, nil
	}
	var rows []struct {
		UserCanvasID string
		ReleaseTime  int64
	}
	if err := db.WithContext(ctx).Model(&entity.UserCanvasVersion{}).
		Select("user_canvas_id, MAX(create_time) AS release_time").
		Where("user_canvas_id IN ? AND release = ? AND create_time IS NOT NULL", canvasIDs, true).
		Group("user_canvas_id").Scan(&rows).Error; err != nil {
		return nil, err
	}
	for _, row := range rows {
		times[row.UserCanvasID] = row.ReleaseTime
	}
	return times, nil
}

// AgentVersionSummary retains the published flag and description used by current consumers.
type AgentVersionSummary struct {
	ID           string  `json:"id"`
	UserCanvasID string  `json:"user_canvas_id"`
	Title        *string `json:"title"`
	Description  *string `json:"description"`
	Release      bool    `json:"release"`
	entity.BaseModel
}

func (d *UserCanvasVersionDAO) ListByCanvasID(ctx context.Context, db *gorm.DB, canvasID string) ([]*AgentVersionSummary, error) {
	rows := []*AgentVersionSummary{}
	err := db.WithContext(ctx).Model(&entity.UserCanvasVersion{}).
		Select("id,user_canvas_id,title,description,release,create_time,update_time,create_date,update_date").
		Where("user_canvas_id = ?", canvasID).Order("create_time DESC").Order("id DESC").Find(&rows).Error
	return rows, err
}

func (d *UserCanvasVersionDAO) GetByCanvasID(ctx context.Context, db *gorm.DB, canvasID, versionID string) (*entity.UserCanvasVersion, error) {
	var row struct {
		entity.UserCanvasVersion
		DSL json.RawMessage `gorm:"column:dsl"`
	}
	if err := db.WithContext(ctx).Model(&entity.UserCanvasVersion{}).Where("id = ? AND user_canvas_id = ?", versionID, canvasID).First(&row).Error; err != nil {
		return nil, err
	}
	if len(row.DSL) > 0 {
		d := json.NewDecoder(bytes.NewReader(row.DSL))
		d.UseNumber()
		if err := d.Decode(&row.UserCanvasVersion.DSL); err != nil {
			return nil, err
		}
	}
	return &row.UserCanvasVersion, nil
}

// AccessibleCanvas excludes disabled owners/tenants and invited or revoked memberships.
func (d *UserCanvasVersionDAO) AccessibleCanvas(ctx context.Context, db *gorm.DB, userID, canvasID string) (*entity.UserCanvas, error) {
	var row entity.UserCanvas
	err := accessibleCanvasQuery(ctx, db, userID, canvasID).
		Select("t_ai_user_canvases.id,t_ai_user_canvases.user_id,t_ai_user_canvases.permission").First(&row).Error
	return &row, err
}

// AgentCanvas preserves numeric model identifiers in stored DSL without float conversion.
type AgentCanvas struct {
	entity.UserCanvas
	DSL json.RawMessage `gorm:"column:dsl" json:"dsl"`
}

func accessibleCanvasQuery(ctx context.Context, db *gorm.DB, userID, canvasID string) *gorm.DB {
	return visibleCanvasQuery(ctx, db, userID).Where("t_ai_user_canvases.id = ?", canvasID)
}

func visibleCanvasQuery(ctx context.Context, db *gorm.DB, userID string) *gorm.DB {
	return db.WithContext(ctx).Model(&entity.UserCanvas{}).
		Joins("JOIN t_ai_users AS owner ON owner.id = t_ai_user_canvases.user_id AND owner.status = ? AND owner.is_active = ?", "1", true).
		Joins("JOIN t_ai_tenants AS tenant ON tenant.id = t_ai_user_canvases.user_id AND tenant.status = ?", "1").
		Where("EXISTS (SELECT 1 FROM t_ai_users AS actor WHERE actor.id = ? AND actor.status = ? AND actor.is_active = ?)", userID, "1", true).
		Where("t_ai_user_canvases.user_id = ? OR (t_ai_user_canvases.permission = ? AND EXISTS (SELECT 1 FROM t_ai_user_tenants AS membership WHERE membership.user_id = ? AND membership.tenant_id = t_ai_user_canvases.user_id AND membership.status = ? AND membership.role IN ?))", userID, "team", userID, "1", []string{"normal", "admin"})
}

func (d *UserCanvasVersionDAO) LoadAccessibleCanvas(ctx context.Context, db *gorm.DB, userID, canvasID string) (*AgentCanvas, error) {
	var row AgentCanvas
	err := accessibleCanvasQuery(ctx, db, userID, canvasID).Select("t_ai_user_canvases.*").First(&row).Error
	return &row, err
}

// CountTenantDocuments follows the knowledgebase owner rather than the uploader.
func (d *UserCanvasVersionDAO) CountTenantDocuments(ctx context.Context, db *gorm.DB, tenantID string) (int64, error) {
	var count int64
	err := db.WithContext(ctx).Model(&entity.Document{}).
		Joins("JOIN t_ai_knowledgebases AS kb ON kb.id = t_ai_documents.kb_id").Where("kb.tenant_id = ?", tenantID).Count(&count).Error
	return count, err
}

// SaveOrReplaceLatestVersionOptions describes a normalized draft or release.
type SaveOrReplaceLatestVersionOptions struct {
	NewID, UserCanvasID string
	Title, Description  *string
	DSL                 entity.JSONMap
	Release             bool
	ReusePublished      bool // Identical PUT retries must not create another publication.
	KeepUnpublished     int
	SameDSL             func(entity.JSONMap) (bool, error)
}

// SaveOrReplaceLatestTx runs under the parent lock held by mutateAgent. A
// version error rolls back the canvas patch as well. Released rows are immutable.
func (d *UserCanvasVersionDAO) SaveOrReplaceLatestTx(ctx context.Context, tx *gorm.DB, opts SaveOrReplaceLatestVersionOptions) (*entity.UserCanvasVersion, error) {
	tx = tx.WithContext(ctx)
	var latest struct {
		entity.UserCanvasVersion
		DSL json.RawMessage `gorm:"column:dsl"`
	}
	err := tx.Model(&entity.UserCanvasVersion{}).Where("user_canvas_id = ?", opts.UserCanvasID).
		Order("create_time IS NULL, create_time DESC, id DESC").Take(&latest).Error
	if err != nil && !errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, err
	}
	replace := false
	if err == nil && (!latest.Release || (opts.Release && opts.ReusePublished)) && len(latest.DSL) > 0 {
		dec := json.NewDecoder(bytes.NewReader(latest.DSL))
		dec.UseNumber()
		var stored entity.JSONMap
		if err := dec.Decode(&stored); err != nil {
			return nil, err
		}
		if opts.SameDSL != nil {
			replace, err = opts.SameDSL(stored)
			if err != nil {
				return nil, err
			}
		} else {
			replace = reflect.DeepEqual(stored, opts.DSL)
		}
	}
	if replace && latest.Release {
		latest.UserCanvasVersion.DSL = opts.DSL
		return &latest.UserCanvasVersion, nil
	}
	// PostgreSQL can commit several serialized updates in the same millisecond.
	now := time.Now()
	stamp := now.UnixMilli()
	saved := &entity.UserCanvasVersion{ID: opts.NewID, UserCanvasID: opts.UserCanvasID, Title: opts.Title, Description: opts.Description, DSL: opts.DSL, Release: opts.Release}
	if replace {
		saved.ID = latest.ID
		saved.BaseModel = latest.BaseModel
		if latest.UpdateTime != nil {
			stamp = max(stamp, *latest.UpdateTime)
		}
		saved.UpdateTime, saved.UpdateDate = &stamp, &now
		if opts.Description == nil {
			saved.Description = latest.Description
		}
		updates := map[string]any{"dsl": opts.DSL, "title": opts.Title, "description": saved.Description, "release": opts.Release, "update_time": stamp, "update_date": now}
		result := tx.Model(&entity.UserCanvasVersion{}).Where("id = ? AND user_canvas_id = ? AND release = ?", latest.ID, opts.UserCanvasID, false).Updates(updates)
		if result.Error != nil {
			return nil, result.Error
		}
		if result.RowsAffected != 1 {
			return nil, gorm.ErrRecordNotFound
		}
	} else {
		if latest.CreateTime != nil {
			stamp = max(stamp, *latest.CreateTime+1)
		}
		saved.CreateTime, saved.UpdateTime = &stamp, &stamp
		if err := tx.Create(saved).Error; err != nil {
			return nil, err
		}
	}
	if opts.KeepUnpublished <= 0 {
		opts.KeepUnpublished = 20
	}
	if err := d.deleteAllUnpublishedExcessTx(ctx, tx, opts.UserCanvasID, opts.KeepUnpublished); err != nil {
		return nil, err
	}
	return saved, nil
}

// deleteAllUnpublishedExcessTx keeps releases outside the draft budget.
func (d *UserCanvasVersionDAO) deleteAllUnpublishedExcessTx(ctx context.Context, tx *gorm.DB, canvasID string, keep int) error {
	tx = tx.WithContext(ctx)
	var ids []string
	if err := tx.Model(&entity.UserCanvasVersion{}).Where("user_canvas_id = ? AND release = ?", canvasID, false).
		Order("create_time IS NULL, create_time DESC, id DESC").Pluck("id", &ids).Error; err != nil {
		return err
	}
	if len(ids) <= keep {
		return nil
	}
	return tx.Where("user_canvas_id = ? AND release = ? AND id IN ?", canvasID, false, ids[keep:]).Delete(&entity.UserCanvasVersion{}).Error
}
