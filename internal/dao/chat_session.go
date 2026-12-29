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
	"slices"
	"strings"
	"time"
	"unicode/utf16"

	"multirag/internal/common"
	"multirag/internal/entity"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
)

// ChatSessionDAO chat session data access object
type ChatSessionDAO struct{}

// NewChatSessionDAO create chat session DAO
func NewChatSessionDAO() *ChatSessionDAO {
	return &ChatSessionDAO{}
}

// GetByID gets chat session by ID
func (dao *ChatSessionDAO) GetByID(ctx context.Context, db *gorm.DB, id string) (*entity.ChatSession, error) {
	var conv entity.ChatSession
	err := db.WithContext(ctx).Where("id = ?", id).First(&conv).Error
	if err != nil {
		return nil, err
	}
	return &conv, nil
}

// Create creates a new chat session
func (dao *ChatSessionDAO) Create(ctx context.Context, db *gorm.DB, conv *entity.ChatSession) error {
	return db.WithContext(ctx).Create(conv).Error
}

// UpdateByID updates a chat session by ID
func (dao *ChatSessionDAO) UpdateByID(ctx context.Context, db *gorm.DB, id string, updates map[string]interface{}) error {
	if updates == nil {
		updates = make(map[string]interface{})
	}

	now := time.Now().Local()
	updates["update_time"] = now.UnixMilli()
	updates["update_date"] = now.Truncate(time.Second)

	result := db.WithContext(ctx).Session(&gorm.Session{SkipHooks: true}).Model(&entity.ChatSession{}).Where("id = ?", id).Updates(updates)
	if result.Error != nil {
		return result.Error
	}
	if result.RowsAffected == 0 {
		var count int64
		if err := db.WithContext(ctx).Model(&entity.ChatSession{}).Where("id = ?", id).Count(&count).Error; err != nil {
			return err
		}
		if count == 0 {
			return gorm.ErrRecordNotFound
		}
	}
	return nil
}

// DeleteByID deletes a chat session by ID (hard delete)
func (dao *ChatSessionDAO) DeleteByID(ctx context.Context, db *gorm.DB, id string) error {
	return db.WithContext(ctx).Where("id = ?", id).Delete(&entity.ChatSession{}).Error
}

// ChatSessionFilter describes a user's selection within one authorized chat.
type ChatSessionFilter struct {
	ID, Name, OrderBy string
	Desc              bool
	Page, PageSize    int
}

// IDsByDialogID selects only the IDs for an authorized delete-all operation.
func (dao *ChatSessionDAO) IDsByDialogID(ctx context.Context, db *gorm.DB, dialogID string) ([]string, error) {
	var ids []string
	err := db.WithContext(ctx).Model(&entity.ChatSession{}).Where("dialog_id = ?", dialogID).Order("create_time DESC, id DESC").Pluck("id", &ids).Error
	return ids, err
}

func (dao *ChatSessionDAO) ListByDialogID(ctx context.Context, db *gorm.DB, dialogID string, filter ChatSessionFilter) ([]*entity.ChatSession, error) {
	var convs []*entity.ChatSession
	q := db.WithContext(ctx).Where("dialog_id = ?", dialogID)
	if filter.ID != "" {
		q = q.Where("id = ?", filter.ID)
	}
	if filter.Name != "" {
		q = q.Where("name = ?", filter.Name)
	}
	switch filter.OrderBy {
	case "create_time", "update_time", "name":
	default:
		return nil, fmt.Errorf("invalid session order")
	}
	for _, name := range []string{filter.OrderBy, "id"} {
		q = q.Order(clause.OrderByColumn{Column: clause.Column{Name: name}, Desc: filter.Desc})
	}
	if err := common.ValidatePagination(&filter.Page, &filter.PageSize, nil); err != nil {
		return nil, err
	}
	q = q.Limit(filter.PageSize).Offset((filter.Page - 1) * filter.PageSize)
	err := q.Find(&convs).Error
	return convs, err
}

// CheckDialogExists checks if a dialog exists with given tenant_id and dialog_id
func (dao *ChatSessionDAO) CheckDialogExists(ctx context.Context, db *gorm.DB, tenantID, dialogID string) (bool, error) {
	var count int64
	err := db.WithContext(ctx).Model(&entity.Chat{}).
		Where("tenant_id = ? AND id = ? AND status = ?", tenantID, dialogID, common.StatusDialogValid).
		Count(&count).Error
	if err != nil {
		return false, err
	}
	return count > 0, nil
}

// GetDialogByID gets dialog by ID
func (dao *ChatSessionDAO) GetDialogByID(ctx context.Context, db *gorm.DB, dialogID string) (*entity.Chat, error) {
	var dialog entity.Chat
	err := db.WithContext(ctx).Where("id = ? AND status = ?", dialogID, common.StatusDialogValid).First(&dialog).Error
	if err != nil {
		return nil, err
	}
	return &dialog, nil
}

// GetBotDialog verifies tenant status for both JWT and beta requests.
func (dao *ChatSessionDAO) GetBotDialog(ctx context.Context, db *gorm.DB, tenantID, dialogID string) (*entity.Chat, error) {
	var dialog entity.Chat
	active := db.WithContext(ctx).Model(&entity.Tenant{}).Select("id").Where("id=? AND status=?", tenantID, "1")
	err := db.WithContext(ctx).Where("id=? AND tenant_id IN (?) AND status=?", dialogID, active, common.StatusDialogValid).Take(&dialog).Error
	if err != nil {
		return nil, err
	}
	return &dialog, nil
}

// DeleteByDialogIDs deletes chat sessions by dialog IDs (hard delete)
func (dao *ChatSessionDAO) DeleteByDialogIDs(ctx context.Context, db *gorm.DB, dialogIDs []string) (int64, error) {
	if len(dialogIDs) == 0 {
		return 0, nil
	}
	result := db.WithContext(ctx).Unscoped().Where("dialog_id IN ?", dialogIDs).Delete(&entity.ChatSession{})
	return result.RowsAffected, result.Error
}

type ListAgentSessionsParams struct {
	AgentID                                string
	Page, PageSize                         int
	OrderBy                                string
	Desc                                   bool
	SessionID, UserID, Keywords, ExpUserID string
	IncludeDSL                             bool
	FromDate, ToDate                       *time.Time
}

func ValidateAgentSessionPagination(page, size int) error {
	return common.ValidatePagination(&page, &size, nil)
}

func ValidAgentSessionOrderBy(value string) bool {
	switch value {
	case "id", "name", "create_time", "create_date", "update_time", "update_date", "tokens", "duration", "round", "thumb_up":
		return true
	}
	return false
}

type AgentSessionName struct {
	ID   string  `json:"id"`
	Name *string `json:"name"`
}

func (d *ChatSessionDAO) ListAgentSessionNames(ctx context.Context, db *gorm.DB, agentID, expUserID string) ([]AgentSessionName, error) {
	rows := []AgentSessionName{}
	err := db.WithContext(ctx).Model(&entity.API4Conversation{}).Select("id", "name").
		Where("dialog_id = ? AND source = ? AND exp_user_id = ?", agentID, "agent", expUserID).
		Order("create_date DESC").Order("id DESC").Find(&rows).Error
	return rows, err
}

// A legacy JSON string may contain escaped Unicode, including UTF-16
// surrogate pairs. Casting it back from JSONB also escapes its backslashes.
func agentSessionSearchTerms(keywords string) []string {
	quote := func(value string) string {
		var buf bytes.Buffer
		enc := json.NewEncoder(&buf)
		enc.SetEscapeHTML(false)
		_ = enc.Encode(value)
		raw := buf.String()
		return raw[1 : len(raw)-2]
	}
	term := strings.ToLower(keywords)
	quoted := quote(term)
	var ascii strings.Builder
	for _, r := range quoted {
		if r < 127 {
			ascii.WriteRune(r)
			continue
		}
		for _, v := range utf16.Encode([]rune{r}) {
			fmt.Fprintf(&ascii, "\\u%04x", v)
		}
	}
	terms := []string{term}
	for _, v := range []string{quoted, ascii.String(), quote(ascii.String())} {
		if !slices.Contains(terms, v) {
			terms = append(terms, v)
		}
	}
	return terms
}

func (d *ChatSessionDAO) ListAgentSessions(ctx context.Context, db *gorm.DB, params ListAgentSessionsParams) (int64, []*AgentSession, error) {
	if err := common.ValidatePagination(&params.Page, &params.PageSize, nil); err != nil {
		return 0, nil, err
	}
	if !ValidAgentSessionOrderBy(params.OrderBy) {
		return 0, nil, fmt.Errorf("invalid orderby")
	}
	query := db.WithContext(ctx).Model(&entity.API4Conversation{}).Where("dialog_id = ? AND source = ?", params.AgentID, "agent")
	if params.SessionID != "" {
		query = query.Where("id = ?", params.SessionID)
	}
	if params.UserID != "" {
		query = query.Where("user_id = ?", params.UserID)
	}
	if params.Keywords != "" {
		var conditions []string
		var args []any
		escape := strings.NewReplacer("!", "!!", "%", "!%", "_", "!_")
		for _, term := range agentSessionSearchTerms(params.Keywords) {
			conditions = append(conditions, "LOWER(CAST(message AS TEXT)) LIKE ? ESCAPE '!'")
			args = append(args, "%"+escape.Replace(term)+"%")
		}
		query = query.Where("("+strings.Join(conditions, " OR ")+")", args...)
	}
	dateColumn := "create_date"
	if strings.HasPrefix(params.OrderBy, "update_") {
		dateColumn = "update_date"
	}
	if params.FromDate != nil {
		query = query.Where(dateColumn+" >= ?", *params.FromDate)
	}
	if params.ToDate != nil {
		query = query.Where(dateColumn+" <= ?", *params.ToDate)
	}
	if params.ExpUserID != "" {
		query = query.Where("exp_user_id = ?", params.ExpUserID)
	}
	var total int64
	if err := query.Count(&total).Error; err != nil {
		return 0, nil, err
	}
	if !params.IncludeDSL {
		query = query.Omit("dsl")
	}
	direction := " ASC"
	if params.Desc {
		direction = " DESC"
	}
	query = query.Order(params.OrderBy + direction)
	if params.OrderBy != "id" {
		query = query.Order("id" + direction)
	}
	// page_size=0 is the production consumer's explicit empty page, never unbounded.
	query = query.Offset((params.Page - 1) * params.PageSize).Limit(params.PageSize)
	rows := []*AgentSession{}
	err := query.Find(&rows).Error
	return total, rows, err
}

// GetBySessionIDAndChatID uses the caller's transaction so that ownership,
// scoped lookup and a possible rename are performed under the same locks.
func (d *ChatSessionDAO) GetBySessionIDAndChatID(ctx context.Context, tx *gorm.DB, sessionID, chatID string) (*entity.ChatSession, error) {
	var row entity.ChatSession
	if err := tx.WithContext(ctx).Where("id=? AND dialog_id=?", sessionID, chatID).Take(&row).Error; err != nil {
		return nil, err
	}
	return &row, nil
}
