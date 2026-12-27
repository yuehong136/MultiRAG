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
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"multirag/internal/common"
	"multirag/internal/entity"
	"os"
	"strings"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
)

// APITokenDAO API token data access object
type APITokenDAO struct{}

// NewAPITokenDAO create API token DAO
func NewAPITokenDAO() *APITokenDAO {
	return &APITokenDAO{}
}

// Create creates a new API token
func (dao *APITokenDAO) Create(ctx context.Context, db *gorm.DB, apiToken *entity.APIToken) error {
	return db.WithContext(ctx).Create(apiToken).Error
}

// GetByTenantID gets API tokens by tenant ID
func (dao *APITokenDAO) GetByTenantID(ctx context.Context, db *gorm.DB, tenantID string) ([]*entity.APIToken, error) {
	var tokens []*entity.APIToken
	err := db.WithContext(ctx).Where("tenant_id = ? AND (source IS NULL OR source <> ?)", tenantID, "search_detail").Find(&tokens).Error
	return tokens, err
}

// DeleteByTenantID deletes all API tokens by tenant ID (hard delete)
func (dao *APITokenDAO) DeleteByTenantID(ctx context.Context, db *gorm.DB, tenantID string) (int64, error) {
	result := db.WithContext(ctx).Unscoped().Where("tenant_id = ?", tenantID).Delete(&entity.APIToken{})
	return result.RowsAffected, result.Error
}

// GetUserByAPIToken preserves the single token-to-tenant binding and
// refuses disabled tenants. A duplicate key must never choose an arbitrary owner.
func (dao *APITokenDAO) GetUserByAPIToken(ctx context.Context, db *gorm.DB, token string) (*entity.APIToken, error) {
	if os.Getenv("DISABLE_SDK") != "" || token == "" {
		return nil, gorm.ErrRecordNotFound
	}
	var tokens []entity.APIToken
	if err := db.WithContext(ctx).Where("token = ? OR beta = ?", token, token).Limit(2).Find(&tokens).Error; err != nil {
		return nil, err
	}
	if len(tokens) != 1 || tokens[0].Token != token || tokens[0].Beta != nil && *tokens[0].Beta == token || tokens[0].TenantID == "" {
		return nil, gorm.ErrRecordNotFound
	}
	var active int64
	if err := db.WithContext(ctx).Model(&entity.Tenant{}).Where("id = ? AND status = ?", tokens[0].TenantID, "1").Count(&active).Error; err != nil {
		return nil, err
	}
	if active != 1 {
		return nil, gorm.ErrRecordNotFound
	}
	return &tokens[0], nil
}

// GetByBeta returns at most two candidates so duplicate or ambiguous credentials
// can never pick an arbitrary tenant. Public detail links are stored as digests.
func (dao *APITokenDAO) GetByBeta(ctx context.Context, db *gorm.DB, beta string) ([]*entity.APIToken, error) {
	var tokens []*entity.APIToken
	query := db.WithContext(ctx).Where("beta = ? OR token = ?", beta, beta)
	if strings.HasPrefix(beta, "sbd_") {
		digest := fmt.Sprintf("%x", sha256.Sum256([]byte(beta)))
		query = query.Or("source = ? AND description = ?", "search_detail", digest)
	}
	if err := query.Limit(2).Find(&tokens).Error; err != nil {
		return nil, err
	}
	if len(tokens) != 1 || tokens[0].Token == beta {
		return nil, gorm.ErrRecordNotFound
	}
	return tokens, nil
}

// DeleteByDialogIDs deletes API tokens by dialog IDs (hard delete)
func (dao *APITokenDAO) DeleteByDialogIDs(ctx context.Context, db *gorm.DB, dialogIDs []string) (int64, error) {
	if len(dialogIDs) == 0 {
		return 0, nil
	}
	result := db.WithContext(ctx).Unscoped().Where("dialog_id IN ?", dialogIDs).Delete(&entity.APIToken{})
	return result.RowsAffected, result.Error
}

// DeleteByTenantIDAndToken deletes a specific API token by tenant ID and token value
func (dao *APITokenDAO) DeleteByTenantIDAndToken(ctx context.Context, db *gorm.DB, tenantID, token string) (int64, error) {
	result := db.WithContext(ctx).Unscoped().Where("tenant_id = ? AND token = ?", tenantID, token).Delete(&entity.APIToken{})
	return result.RowsAffected, result.Error
}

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

// BackfillBeta performs a compare-and-set and returns the persisted winner with its update timestamps.
func (dao *APITokenDAO) BackfillBeta(ctx context.Context, db *gorm.DB, tenantID, token, candidate string) (*entity.APIToken, error) {
	if candidate == "" {
		return nil, fmt.Errorf("empty beta candidate")
	}
	result := db.WithContext(ctx).Model(&entity.APIToken{}).Where("tenant_id = ? AND token = ? AND (beta IS NULL OR beta = '')", tenantID, token).Update("beta", candidate)
	if result.Error != nil {
		return nil, result.Error
	}
	var stored entity.APIToken
	if err := db.WithContext(ctx).Where("tenant_id = ? AND token = ?", tenantID, token).First(&stored).Error; err != nil {
		return nil, err
	}
	if stored.Beta == nil || *stored.Beta == "" {
		return nil, fmt.Errorf("beta readback is empty")
	}
	return &stored, nil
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
