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
	"encoding/json"

	"multirag/internal/common"
	"multirag/internal/entity"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
)

// API4ConversationDAO API for conversation data access object
type API4ConversationDAO struct{}

// NewAPI4ConversationDAO create API4Conversation DAO
func NewAPI4ConversationDAO() *API4ConversationDAO {
	return &API4ConversationDAO{}
}

// DeleteByDialogIDs deletes API4Conversations by dialog IDs (hard delete)
func (dao *API4ConversationDAO) DeleteByDialogIDs(ctx context.Context, db *gorm.DB, dialogIDs []string) (int64, error) {
	if len(dialogIDs) == 0 {
		return 0, nil
	}
	result := db.WithContext(ctx).Unscoped().Where("dialog_id IN ?", dialogIDs).Delete(&entity.API4Conversation{})
	return result.RowsAffected, result.Error
}

// AgentSession keeps immutable DSL JSON numeric identifiers lossless on read.
// It shadows the legacy JSONMap scanner only for the agent session endpoints.
type AgentSession struct {
	entity.API4Conversation
	DSL json.RawMessage `gorm:"column:dsl" json:"dsl,omitempty"`
}

func (d *API4ConversationDAO) GetBySessionID(ctx context.Context, db *gorm.DB, sessionID, agentID string) (*AgentSession, error) {
	var row AgentSession
	err := db.WithContext(ctx).Model(&entity.API4Conversation{}).
		Where("id = ? AND dialog_id = ? AND source = ?", sessionID, agentID, "agent").First(&row).Error
	if err != nil {
		return nil, err
	}
	return &row, nil
}

// DeleteBySessionIDAndAgentID cannot delete another agent's or ordinary chat session.
func (d *API4ConversationDAO) DeleteBySessionIDAndAgentID(ctx context.Context, db *gorm.DB, sessionID, agentID string) (int64, error) {
	result := db.WithContext(ctx).Where("id = ? AND dialog_id = ? AND source = ?", sessionID, agentID, "agent").Delete(&entity.API4Conversation{})
	return result.RowsAffected, result.Error
}

// ListIDsByAgentID never includes ordinary chat sessions sharing the dialog ID.
func (d *API4ConversationDAO) ListIDsByAgentID(ctx context.Context, db *gorm.DB, agentID string) ([]string, error) {
	ids := []string{}
	err := db.WithContext(ctx).Model(&entity.API4Conversation{}).Where("dialog_id = ? AND source = ?", agentID, "agent").Order("id").Pluck("id", &ids).Error
	return ids, err
}

// DeleteAgentSessionsOwned holds the owner row and commits all SQL deletes together.
// Business-level missing IDs are returned separately from storage failures.
func (d *API4ConversationDAO) DeleteAgentSessionsOwned(ctx context.Context, db *gorm.DB, actorID, agentID string, ids []string, deleteAll bool) (int, []string, error) {
	count := 0
	missing := []string{}
	err := db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var parent entity.UserCanvas
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Select("id").
			Where("id = ? AND user_id = ?", agentID, actorID).
			Where("EXISTS (SELECT 1 FROM t_ai_users u WHERE u.id = ? AND u.status = ? AND u.is_active = ?)", actorID, "1", true).
			Where("EXISTS (SELECT 1 FROM t_ai_tenants t WHERE t.id = ? AND t.status = ?)", actorID, "1").Take(&parent).Error; err != nil {
			return err
		}
		if ids == nil && deleteAll {
			if err := tx.Model(&entity.API4Conversation{}).Where("dialog_id = ? AND source = ?", agentID, "agent").Order("id").Pluck("id", &ids).Error; err != nil {
				return err
			}
		}
		for _, id := range ids {
			result := tx.Where("id = ? AND dialog_id = ? AND source = ?", id, agentID, "agent").Delete(&entity.API4Conversation{})
			if result.Error != nil {
				return result.Error
			}
			if result.RowsAffected == 0 {
				missing = append(missing, "The agent doesn't own the session "+id)
			} else {
				count++
			}
		}
		return nil
	})
	if err != nil {
		return 0, nil, err
	}
	return count, missing, nil
}

// Shared chats must never resume a canvas session with a matching ID.
func botSession(tx *gorm.DB, tenantID, dialogID, sessionID string) *gorm.DB {
	return tx.Where("id=? AND user_id=? AND dialog_id=? AND (source IS NULL OR source IN ?)", sessionID, tenantID, dialogID, []string{"dialog", "", "none"})
}

func (d *API4ConversationDAO) GetBotSession(ctx context.Context, db *gorm.DB, tenantID, dialogID, sessionID string) (*entity.API4Conversation, error) {
	var row entity.API4Conversation
	err := botSession(db.WithContext(ctx), tenantID, dialogID, sessionID).Take(&row).Error
	return &row, err
}

func lockBotDialog(tx *gorm.DB, tenantID, dialogID string) error {
	if err := tx.Clauses(clause.Locking{Strength: "SHARE"}).Where("id=? AND status=?", tenantID, "1").Take(&entity.Tenant{}).Error; err != nil {
		return err
	}
	return tx.Clauses(clause.Locking{Strength: "SHARE"}).
		Where("id=? AND tenant_id=? AND status=?", dialogID, tenantID, common.StatusDialogValid).Take(&entity.Chat{}).Error
}

func (d *API4ConversationDAO) Create(ctx context.Context, db *gorm.DB, conv *entity.API4Conversation) error {
	return db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		if err := lockBotDialog(tx, conv.UserID, conv.DialogID); err != nil {
			return err
		}
		return tx.Create(conv).Error
	})
}

// AppendBotTurn merges only the completed turn into a fresh, authorized row.
// Take both locks after generation so unrelated requests can run in parallel.
func (d *API4ConversationDAO) AppendBotTurn(ctx context.Context, db *gorm.DB, tenantID, dialogID, sessionID string, appendTurn func(*entity.API4Conversation) error) error {
	return db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		if err := lockBotDialog(tx, tenantID, dialogID); err != nil {
			return err
		}
		var current entity.API4Conversation
		if err := botSession(tx, tenantID, dialogID, sessionID).Clauses(clause.Locking{Strength: "UPDATE"}).Take(&current).Error; err != nil {
			return err
		}
		if err := appendTurn(&current); err != nil {
			return err
		}
		result := botSession(tx.Model(&entity.API4Conversation{}), tenantID, dialogID, sessionID).Updates(map[string]any{
			"message": current.Message, "reference": current.Reference, "round": current.Round + 1,
		})
		if result.Error != nil {
			return result.Error
		}
		if result.RowsAffected != 1 {
			return gorm.ErrRecordNotFound
		}
		return nil
	})
}
