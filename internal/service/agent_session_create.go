package service

import (
	"context"
	"encoding/json"
	"errors"
	"unicode/utf8"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/agent/dsl"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/utility"
)

type CreateAgentSessionRequest struct {
	Name    string `json:"name"`
	Release bool   `json:"release"`
}

// CreateAgentSession takes the same owner and canvas locks as publication.
// Only the server may select the initial DSL, history and execution identity.
func (s *AgentService) CreateAgentSession(ctx context.Context, actorID, canvasID string, req CreateAgentSessionRequest) (map[string]any, common.ErrorCode, error) {
	if utf8.RuneCountInString(req.Name) > 255 {
		return nil, common.CodeArgumentError, errors.New("Agent session name is too long.")
	}
	var result map[string]any
	var unavailable bool
	code, err := s.mutateAgent(ctx, actorID, canvasID, func(tx *gorm.DB, canvas *dao.AgentCanvas) error {
		var tenant entity.Tenant
		if err := tx.Select("id").Clauses(clause.Locking{Strength: "SHARE"}).Where("id = ? AND status = ?", actorID, "1").Take(&tenant).Error; err != nil {
			return err
		}
		if canvas.CanvasCategory != "agent_canvas" {
			return gorm.ErrRecordNotFound
		}
		raw := canvas.DSL
		var versionTitle *string
		if req.Release {
			var published struct {
				DSL   json.RawMessage
				Title *string
			}
			err := tx.Model(&entity.UserCanvasVersion{}).Select("dsl", "title").
				Where("user_canvas_id = ? AND release = ?", canvasID, true).
				Order("update_time DESC").Order("id DESC").Take(&published).Error
			if errors.Is(err, gorm.ErrRecordNotFound) {
				unavailable = true
				return nil
			}
			if err != nil {
				return err
			}
			raw, versionTitle = published.DSL, published.Title
		}

		clean, err := freshAgentSessionDSL(raw)
		if err != nil {
			return err
		}
		snapshot, err := decodeAgentDSL(clean)
		if err != nil {
			return err
		}
		prologue, err := dsl.ExtractPrologue(snapshot)
		if err != nil {
			return err
		}
		initial, err := json.Marshal([]map[string]string{{"role": "assistant", "content": prologue}})
		if err != nil {
			return err
		}
		source := "agent"
		session := entity.API4Conversation{
			ID: utility.GenerateUUID(), DialogID: canvasID, UserID: actorID, ExpUserID: &actorID,
			Name: &req.Name, Source: &source, VersionTitle: versionTitle, DSL: snapshot,
			Message: initial, Reference: json.RawMessage("[]"),
		}
		if err := tx.Create(&session).Error; err != nil {
			return err
		}
		result, err = normalizeAgentSession(&dao.AgentSession{API4Conversation: session, DSL: clean}, true)
		return err
	})
	if err != nil {
		return nil, code, err
	}
	if unavailable {
		return nil, common.CodeConflict, errors.New("Published agent version not found.")
	}
	return result, common.CodeSuccess, nil
}
