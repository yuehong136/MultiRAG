package service

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"unicode/utf8"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
	"multirag/internal/agent/dsl"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	kc "multirag/internal/ingestion/component/knowledge_compiler/common"
	"multirag/internal/utility"
)

// AgentRelease accepts explicit boolean spellings used by the editor and SDK.
// In particular, a non-empty "false" must never publish a draft.
type AgentRelease bool

func (r *AgentRelease) UnmarshalJSON(raw []byte) error {
	var value any
	if err := json.Unmarshal(raw, &value); err != nil {
		return err
	}
	switch v := value.(type) {
	case bool:
		*r = AgentRelease(v)
		return nil
	case string:
		switch strings.ToLower(strings.TrimSpace(v)) {
		case "true", "1":
			*r = true
			return nil
		case "false", "0", "":
			*r = false
			return nil
		}
	}
	return errors.New("release must be a boolean or true/false/1/0 string")
}

// SaveAgentRequest has no caller-controlled owner or primary key.
type SaveAgentRequest struct {
	Title          *string         `json:"title,omitempty"`
	Avatar         *string         `json:"avatar,omitempty"`
	CanvasCategory *string         `json:"canvas_category,omitempty"`
	Description    *string         `json:"description,omitempty"`
	Permission     *string         `json:"permission,omitempty"`
	CanvasType     *string         `json:"canvas_type,omitempty"`
	DSL            json.RawMessage `json:"dsl,omitempty"`
	Release        *AgentRelease   `json:"release,omitempty"`
}

func validateAgentSave(req *SaveAgentRequest, create bool) (entity.JSONMap, error) {
	if req == nil {
		return nil, fmt.Errorf("request is required")
	}
	if create && (req.Title == nil || req.DSL == nil) {
		return nil, fmt.Errorf("title and dsl are required")
	}
	if req.Title != nil && (strings.TrimSpace(*req.Title) == "" || utf8.RuneCountInString(*req.Title) > 255) {
		return nil, fmt.Errorf("title must contain 1 to 255 characters")
	}
	if req.CanvasCategory != nil && *req.CanvasCategory != "agent_canvas" && *req.CanvasCategory != "dataflow_canvas" {
		return nil, fmt.Errorf("invalid canvas_category")
	}
	if req.CanvasType != nil && utf8.RuneCountInString(*req.CanvasType) > 32 {
		return nil, fmt.Errorf("canvas_type is too long")
	}
	if req.Permission != nil {
		permission := strings.ToLower(strings.TrimSpace(*req.Permission))
		if permission != "me" && permission != "team" {
			return nil, fmt.Errorf("permission must be me or team")
		}
		req.Permission = &permission
	}
	if req.DSL != nil {
		value, err := decodeAgentDSL(req.DSL)
		if err != nil {
			return nil, err
		}
		draft := dsl.NormalizeForCanvas(value)
		if err := kc.ValidateCanvasSelectors(draft, req.Release != nil && bool(*req.Release)); err != nil {
			return nil, err
		}
		return draft, nil
	}
	return nil, nil
}

func (s *AgentService) GetAgent(ctx context.Context, actorID, canvasID string) (*dao.AgentCanvas, common.ErrorCode, error) {
	row, code, err := s.loadAgent(ctx, actorID, canvasID)
	if err != nil {
		return nil, code, err
	}
	if len(row.DSL) != 0 && string(row.DSL) != "null" {
		object, err := decodeAgentDSL(row.DSL)
		if err != nil {
			return nil, common.CodeServerError, fmt.Errorf("Unable to read agent DSL.")
		}
		row.DSL, err = json.Marshal(dsl.NormalizeForCanvas(object))
		if err != nil {
			return nil, common.CodeServerError, fmt.Errorf("Unable to read agent DSL.")
		}
	}
	return row, code, nil
}

// loadAgent reads the draft as stored. Resume uses its immutable run snapshot.
func (s *AgentService) loadAgent(ctx context.Context, actorID, canvasID string) (*dao.AgentCanvas, common.ErrorCode, error) {
	if _, code, err := s.requireCanvasAccess(ctx, actorID, canvasID); err != nil {
		return nil, code, err
	}
	row, err := s.versionDAO.LoadAccessibleCanvas(ctx, dao.DB, actorID, canvasID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeOperatingError, fmt.Errorf("Agent not found or no permission.")
	}
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("Unable to read agent.")
	}
	return row, common.CodeSuccess, nil
}

func (s *AgentService) CreateAgent(ctx context.Context, actorID string, req *SaveAgentRequest) (*entity.UserCanvas, common.ErrorCode, error) {
	if actorID == "" {
		return nil, common.CodeAuthenticationError, fmt.Errorf("No authorization.")
	}
	dsl, err := validateAgentSave(req, true)
	if err != nil {
		return nil, common.CodeArgumentError, err
	}
	row := &entity.UserCanvas{ID: utility.GenerateUUID(), UserID: actorID, Title: req.Title, Description: req.Description, CanvasType: req.CanvasType, Permission: "me", CanvasCategory: "agent_canvas", Avatar: req.Avatar, DSL: dsl}
	if req.CanvasCategory != nil {
		row.CanvasCategory = *req.CanvasCategory
	}
	if req.Permission != nil {
		row.Permission = *req.Permission
	}
	trimmed := strings.TrimSpace(*row.Title)
	row.Title = &trimmed
	err = dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var owner entity.User
		if err := tx.Model(&entity.User{}).Select("t_ai_users.id").Clauses(clause.Locking{Strength: "UPDATE", Table: clause.Table{Name: "t_ai_users"}}).Joins("JOIN t_ai_tenants ON t_ai_tenants.id = t_ai_users.id AND t_ai_tenants.status = ?", "1").Where("t_ai_users.id = ? AND t_ai_users.status = ? AND t_ai_users.is_active = ?", actorID, "1", true).First(&owner).Error; err != nil {
			return err
		}
		var duplicates int64
		if err := tx.Model(&entity.UserCanvas{}).Where("user_id = ? AND title = ? AND canvas_category = ?", actorID, *row.Title, row.CanvasCategory).Count(&duplicates).Error; err != nil {
			return err
		}
		if duplicates > 0 {
			return errAgentTitleExists
		}
		err := tx.Create(row).Error
		if isAgentTitleConflict(err) {
			return errAgentTitleExists
		}
		return err
	})
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeOperatingError, fmt.Errorf("Active agent owner is required.")
	}
	if errors.Is(err, errAgentTitleExists) {
		return nil, common.CodeDataError, fmt.Errorf("An agent with this title already exists.")
	}
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("Unable to create agent.")
	}
	return row, common.CodeSuccess, nil
}

var errAgentTitleExists = errors.New("agent title already exists")

var errCompilerSelection = errors.New("compiler selection has changed; select one group, template, or built-in compiler")

func validateStoredCompiler(draft entity.JSONMap, release bool) error {
	if err := kc.ValidateCanvasSelectors(draft, release); err != nil {
		return errCompilerSelection
	}
	return nil
}

// GORM may translate a duplicate to its generic sentinel. Only check
// the canvas write, never version inserts or unrelated transaction errors.
func isAgentTitleConflict(err error) bool {
	return errors.Is(err, gorm.ErrDuplicatedKey) || (dao.IsDuplicateKeyErr(err) && strings.Contains(err.Error(), "idx_user_canvas_user_category_title"))
}

// Mutations are owner-only, even when TEAM permission grants read/run access.
func (s *AgentService) mutateAgent(ctx context.Context, actorID, canvasID string, f func(*gorm.DB, *dao.AgentCanvas) error) (common.ErrorCode, error) {
	row, code, err := s.requireCanvasAccess(ctx, actorID, canvasID)
	if err != nil {
		return code, err
	}
	if row.UserID != actorID {
		return common.CodeOperatingError, fmt.Errorf("Only owner of canvas authorized for this operation.")
	}
	err = dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var owner entity.User
		if err := tx.Select("id").Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ? AND status = ? AND is_active = ?", actorID, "1", true).First(&owner).Error; err != nil {
			return err
		}
		var locked dao.AgentCanvas
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Model(&entity.UserCanvas{}).Where("id = ? AND user_id = ?", canvasID, actorID).First(&locked).Error; err != nil {
			return err
		}
		return f(tx, &locked)
	})
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return common.CodeOperatingError, fmt.Errorf("Agent not found or no permission.")
	}
	if errors.Is(err, errAgentTitleExists) {
		return common.CodeDataError, fmt.Errorf("An agent with this title already exists.")
	}
	if errors.Is(err, errCompilerSelection) {
		return common.CodeArgumentError, err
	}
	if err != nil {
		return common.CodeServerError, fmt.Errorf("Unable to save agent.")
	}
	return common.CodeSuccess, nil
}

func (s *AgentService) DeleteAgent(ctx context.Context, actorID, canvasID string) (common.ErrorCode, error) {
	return s.mutateAgent(ctx, actorID, canvasID, func(tx *gorm.DB, row *dao.AgentCanvas) error {
		if err := tx.Where("user_canvas_id = ?", row.ID).Delete(&entity.UserCanvasVersion{}).Error; err != nil {
			return err
		}
		return tx.Where("id = ? AND user_id = ?", row.ID, actorID).Delete(&entity.UserCanvas{}).Error
	})
}

func (s *AgentService) PublishAgent(ctx context.Context, actorID, canvasID string) (*entity.UserCanvasVersion, common.ErrorCode, error) {
	var version *entity.UserCanvasVersion
	code, err := s.mutateAgent(ctx, actorID, canvasID, func(tx *gorm.DB, row *dao.AgentCanvas) error {
		stored, err := decodeAgentDSL(row.DSL)
		if err != nil {
			return err
		}
		if err := validateStoredCompiler(stored, true); err != nil {
			return err
		}
		version, err = s.saveOrReplaceVersion(ctx, tx, actorID, row.Title, dao.SaveOrReplaceLatestVersionOptions{
			UserCanvasID: row.ID, DSL: dsl.NormalizeForCanvas(stored), Description: row.Description, Release: true,
		})
		if err != nil {
			return err
		}
		return tx.Model(&entity.UserCanvas{}).Where("id = ? AND user_id = ?", row.ID, actorID).Update("release", true).Error
	})
	if err != nil {
		return nil, code, err
	}
	return version, code, nil
}

func (s *AgentService) DeleteVersion(ctx context.Context, actorID, canvasID, versionID string) (common.ErrorCode, error) {
	if versionID == "" {
		return common.CodeArgumentError, fmt.Errorf("version_id is required")
	}
	return s.mutateAgent(ctx, actorID, canvasID, func(tx *gorm.DB, row *dao.AgentCanvas) error {
		result := tx.Where("id = ? AND user_canvas_id = ?", versionID, row.ID).Delete(&entity.UserCanvasVersion{})
		if result.Error != nil {
			return result.Error
		}
		if result.RowsAffected != 1 {
			return gorm.ErrRecordNotFound
		}
		var remaining int64
		if err := tx.Model(&entity.UserCanvasVersion{}).Where("user_canvas_id = ? AND release = ? AND dsl = ?", row.ID, true, string(row.DSL)).Count(&remaining).Error; err != nil {
			return err
		}
		return tx.Model(&entity.UserCanvas{}).Where("id = ? AND user_id = ?", row.ID, actorID).Update("release", row.Release && remaining > 0).Error
	})
}

// ResetAgent updates the locked draft without appending a published version.
func (s *AgentService) ResetAgent(ctx context.Context, actorID, canvasID string) (entity.JSONMap, common.ErrorCode, error) {
	var result entity.JSONMap
	code, err := s.mutateAgent(ctx, actorID, canvasID, func(tx *gorm.DB, row *dao.AgentCanvas) error {
		draft, err := decodeAgentDSL(row.DSL)
		if err != nil {
			return err
		}
		result = dsl.ResetForCanvas(draft)
		return tx.Model(&entity.UserCanvas{}).Where("id = ? AND user_id = ?", row.ID, actorID).Updates(map[string]any{"dsl": result, "release": false}).Error
	})
	if err != nil {
		return nil, code, err
	}
	return result, code, nil
}
