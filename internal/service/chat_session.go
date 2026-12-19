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

package service

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"go.uber.org/zap"
	"math"
	"multirag/internal/engine"
	"os"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/google/uuid"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/common"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/storage"
)

// ChatSessionService chat session (conversation) service
type ChatSessionService struct {
	docEngine      engine.DocEngine
	chatSessionDAO *dao.ChatSessionDAO
	chatDAO        *dao.ChatDAO
	userTenantDAO  *dao.UserTenantDAO
	ChatPipelineService
}

// NewChatSessionService create chat session service
func NewChatSessionService() *ChatSessionService {
	provider := NewModelProviderService()
	return NewChatSessionServiceWithModels(provider, NewChunkServiceWithModels(provider))
}

// NewChatSessionServiceWithModels uses one catalog for retrieval and generation.
func NewChatSessionServiceWithModels(provider *ModelProviderService, chunks *ChunkService) *ChatSessionService {
	return &ChatSessionService{
		chatSessionDAO:      dao.NewChatSessionDAO(),
		chatDAO:             dao.NewChatDAO(),
		userTenantDAO:       dao.NewUserTenantDAO(),
		ChatPipelineService: ChatPipelineService{modelProviderService: provider, chunks: chunks},
	}
}

// SetChatSessionRequest set chat session request
type SetChatSessionRequest struct {
	SessionID string `json:"conversation_id,omitempty"`
	DialogID  string `json:"dialog_id,omitempty"`
	Name      string `json:"name,omitempty"`
	IsNew     bool   `json:"is_new"`
}

// SetChatSessionResponse set chat session response
type SetChatSessionResponse struct {
	*entity.ChatSession
}

// SetChatSession create or update a chat session
func (s *ChatSessionService) SetChatSession(userID string, req *SetChatSessionRequest) (*SetChatSessionResponse, error) {
	name := req.Name
	if name == "" {
		name = "New chat session"
	}
	// Limit name length to 255 characters
	name = truncateSessionName(name)

	if !req.IsNew {
		// The legacy caller may omit dialog_id. Resolve it server-side but
		// never let a rename transfer the session to the requesting user.
		session, err := s.chatSessionDAO.GetByID(req.SessionID)
		if err != nil || req.DialogID != "" && req.DialogID != session.DialogID {
			return nil, errors.New("Chat session not found")
		}
		payload, _, err := s.UpdateSession(context.Background(), userID, session.DialogID, session.ID, map[string]any{"name": name})
		if err != nil {
			return nil, err
		}
		session.Name, session.UpdateTime, session.UpdateDate = payload.Name, payload.UpdateTime, payload.UpdateDate
		return &SetChatSessionResponse{ChatSession: session}, nil
	}

	// Create new chat session
	// Check if dialog exists
	dialog, err := s.ensureOwnedChat(dao.DB, userID, req.DialogID)
	if err != nil {
		return nil, errors.New("Dialog not found")
	}

	// Generate UUID for new chat session
	newID := uuid.New().String()
	newID = strings.ReplaceAll(newID, "-", "")
	if len(newID) > 32 {
		newID = newID[:32]
	}

	// Get prologue from dialog's prompt_config
	prologue := "Hi! I'm your assistant. What can I do for you?"
	if dialog.PromptConfig != nil {
		if p, ok := dialog.PromptConfig["prologue"].(string); ok && p != "" {
			prologue = p
		}
	}

	messagesJSON, err := json.Marshal([]map[string]any{{"role": "assistant", "content": prologue}})
	if err != nil {
		return nil, err
	}
	// Create reference - store as JSON array
	referenceJSON, _ := json.Marshal([]interface{}{})

	// Create chat session
	session := &entity.ChatSession{
		ID:        newID,
		DialogID:  req.DialogID,
		Name:      &name,
		Message:   messagesJSON,
		UserID:    &userID,
		Reference: referenceJSON,
	}

	if err := s.chatSessionDAO.Create(session); err != nil {
		return nil, errors.New("Fail to create a chat session")
	}

	return &SetChatSessionResponse{ChatSession: session}, nil
}

// RemoveChatSessionRequest remove chat sessions request
type RemoveChatSessionRequest struct {
	ChatSessions []string `json:"conversation_ids" binding:"required"`
}

// RemoveChatSessions removes chat sessions (hard delete)
func (s *ChatSessionService) RemoveChatSessions(userID string, chatSessions []string) error {
	// Get user's tenants
	tenantIDs, err := s.userTenantDAO.GetTenantIDsByUserID(userID)
	if err != nil {
		return err
	}

	// Build a set of user's tenant IDs for quick lookup
	tenantIDSet := make(map[string]bool)
	for _, tid := range tenantIDs {
		tenantIDSet[tid] = true
	}
	tenantIDSet[userID] = true

	// Check each chat session
	for _, convID := range chatSessions {
		// Get the chat session
		session, err := s.chatSessionDAO.GetByID(convID)
		if err != nil {
			return fmt.Errorf("Chat session not found: %s", convID)
		}

		// Check if user is the owner by checking dialog ownership
		isOwner := false
		for tenantID := range tenantIDSet {
			exists, err := s.chatSessionDAO.CheckDialogExists(tenantID, session.DialogID)
			if err != nil {
				return err
			}
			if exists {
				isOwner = true
				break
			}
		}

		if !isOwner {
			return errors.New("Only owner of chat session authorized for this operation")
		}

		// Delete the chat session
		if err := s.chatSessionDAO.DeleteByID(convID); err != nil {
			return err
		}
	}

	return nil
}

// ListChatSessionsRequest list chat sessions request
type ListChatSessionsRequest struct {
	DialogID string `json:"dialog_id" binding:"required"`
}

// ListChatSessionsResponse list chat sessions response
type ListChatSessionsResponse struct {
	Sessions []*entity.ChatSession
}

// ListChatSessions lists chat sessions for a dialog
func (s *ChatSessionService) ListChatSessions(userID string, dialogID string) (*ListChatSessionsResponse, error) {
	// Match Python REST's tenant-owned chat contract. Membership does not
	// grant access to another tenant's private conversations.
	exists, err := s.chatSessionDAO.CheckDialogExists(userID, dialogID)
	if err != nil {
		return nil, err
	}
	if !exists {
		return nil, errors.New("Only owner of dialog authorized for this operation")
	}

	// List chat sessions
	sessions, err := s.chatSessionDAO.ListByDialogID(dialogID)
	if err != nil {
		return nil, err
	}

	return &ListChatSessionsResponse{Sessions: sessions}, nil
}

// prepareCompletion binds the actual actor to both the conversation and dialog
// before any model resolution, retrieval, or write. No tenant fallback is used.
func (s *ChatSessionService) prepareCompletion(ctx context.Context, actor, conversationID string, messages []map[string]interface{}, llmID string) (*entity.ChatSession, *entity.Chat, []interface{}, error) {
	if ctx == nil || !exactVectorID(actor) || !exactVectorID(conversationID) {
		return nil, nil, nil, ErrChatSessionAccessDenied
	}
	if err := ctx.Err(); err != nil {
		return nil, nil, nil, err
	}
	if len(messages) == 0 || messages[len(messages)-1]["role"] != "user" {
		return nil, nil, nil, ErrRetrievalArgument
	}
	if dao.DB == nil {
		return nil, nil, nil, errors.New("chat database unavailable")
	}
	var session entity.ChatSession
	if err := authorizedChatSessionQuery(ctx, actor).Where("id = ?", conversationID).First(&session).Error; err != nil {
		return nil, nil, nil, chatSessionReadError(err)
	}
	var dialog entity.Chat
	if err := dao.DB.WithContext(ctx).Where("id = ? AND status = ?", session.DialogID, "1").First(&dialog).Error; err != nil {
		return nil, nil, nil, chatSessionReadError(err)
	}
	if err := loadExactDialogConfig(ctx, &dialog); err != nil {
		return nil, nil, nil, err
	}
	if llmID != "" {
		selector, err := searchbotSelector(llmID)
		if err != nil {
			return nil, nil, nil, err
		}
		if id, err := strconv.ParseInt(selector, 10, 64); err == nil {
			dialog.TenantLLMID = &id
		} else {
			dialog.LLMID = selector
			dialog.TenantLLMID = nil
		}
	}
	reference, err := s.initializeReference(&session)
	return &session, &dialog, reference, err
}

// Completion uses authorized retrieval, complete history and the same visible
// answer/reference projection as streaming before committing a successful turn.
func (s *ChatSessionService) Completion(ctx context.Context, userID string, conversationID string, messages []map[string]interface{}, llmID string, config map[string]interface{}, messageID string) (map[string]interface{}, error) {
	session, dialog, reference, err := s.prepareCompletion(ctx, userID, conversationID, messages, llmID)
	if err != nil {
		return nil, err
	}
	messages, err = completionMessages(session, messages)
	if err != nil {
		return nil, err
	}
	frame, err := s.AsyncChat(ctx, userID, dialog, messages, config, nil)
	if err != nil {
		return nil, err
	}
	answer, reasoning, refs := frame.Answer, frame.ReasoningContent, frame.Reference
	reference[len(reference)-1] = refs
	if llmID == "" {
		if err := s.persistCompletion(ctx, userID, session, messages, answer, messageID, reference); err != nil {
			return nil, err
		}
	}
	data := map[string]interface{}{"answer": answer, "reasoning_content": reasoning, "reference": refs, "final": true, "id": messageID, "session_id": session.ID}
	if frame.Audio != nil {
		data["audio_binary"] = frame.Audio
	}
	return data, nil
}

// CompletionStream keeps all provider and sender calls synchronous. A failed
// data send or cancellation before persistence leaves SQL unchanged. Once SQL
// commits, delivery of the terminal frame cannot be atomic with that commit.
func (s *ChatSessionService) CompletionStream(ctx context.Context, userID string, conversationID string, messages []map[string]interface{}, llmID string, config map[string]interface{}, messageID string, sender func(string) error) error {
	if sender == nil {
		return errors.New("completion sender is required")
	}
	session, dialog, reference, err := s.prepareCompletion(ctx, userID, conversationID, messages, llmID)
	if err != nil {
		return err
	}
	messages, err = completionMessages(session, messages)
	if err != nil {
		return err
	}
	sendData := func(data interface{}) error {
		if err := ctx.Err(); err != nil {
			return err
		}
		raw, err := json.Marshal(map[string]interface{}{"code": 0, "message": "", "data": data})
		if err != nil {
			return err
		}
		if err := sender("data: " + string(raw) + "\n\n"); err != nil {
			return err
		}
		return ctx.Err()
	}
	sendFrame := func(frame AnswerFrame) error {
		data := map[string]interface{}{"answer": frame.Answer, "reasoning_content": frame.ReasoningContent, "reference": frame.Reference, "final": frame.Final, "conversation_id": session.ID, "message_id": messageID}
		if frame.Audio != nil {
			data["audio_binary"] = frame.Audio
		}
		return sendData(data)
	}
	frame, err := s.AsyncChat(ctx, userID, dialog, messages, config, sendFrame)
	if err != nil {
		return err
	}
	answer, refs := frame.Answer, frame.Reference
	if err := sendFrame(frame); err != nil {
		return err
	}
	reference[len(reference)-1] = refs
	if llmID == "" {
		if err := s.persistCompletion(ctx, userID, session, messages, answer, messageID, reference); err != nil {
			return err
		}
	}
	frame.Final = true
	if err := sendFrame(frame); err != nil {
		return err
	}
	return sendData(true)
}

func (s *ChatSessionService) persistCompletion(ctx context.Context, actor string, session *entity.ChatSession, messages []map[string]interface{}, answer, messageID string, reference []interface{}) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	stored, err := s.buildSessionMessages(session, messages)
	if err != nil {
		return err
	}
	stored = append(stored, map[string]interface{}{"role": "assistant", "content": answer, "id": messageID, "created_at": time.Now().Unix()})
	raw, err := json.Marshal(stored)
	if err != nil {
		return err
	}
	refs, err := json.Marshal(reference)
	if err != nil {
		return err
	}
	// Recheck scope at the write and use the original snapshot to reject concurrent
	// completions instead of silently losing an already committed conversation turn.
	query := authorizedChatSessionQuery(ctx, actor).Where("id = ? AND dialog_id = ?", session.ID, session.DialogID)
	if len(session.Message) > 0 {
		query = query.Where("message = ?", session.Message)
	} else {
		query = query.Where("message IS NULL")
	}
	result := query.Updates(map[string]interface{}{"message": raw, "reference": refs})
	if result.Error != nil {
		return result.Error
	}
	if result.RowsAffected != 1 {
		return errors.New("conversation changed or access was revoked")
	}
	return nil
}

// Helper methods

func (s *ChatSessionService) buildSessionMessages(session *entity.ChatSession, messages []map[string]any) ([]map[string]any, error) {
	existing, err := parseMessages(session.Message)
	if err != nil {
		return nil, err
	}
	stored := make([]map[string]any, 0, len(messages)+2)
	if len(existing) > 0 && existing[0]["role"] == "assistant" && (len(messages) == 0 || messages[0]["role"] != "assistant") {
		stored = append(stored, existing[0])
	}
	return append(stored, messages...), nil
}

func (s *ChatSessionService) initializeReference(session *entity.ChatSession) ([]interface{}, error) {
	var reference []interface{}
	if len(session.Reference) > 0 {
		dec := json.NewDecoder(bytes.NewReader(session.Reference))
		dec.UseNumber()
		if err := dec.Decode(&reference); err != nil {
			return nil, errors.New("invalid stored references")
		}
	}
	// Preserve placeholder slots so later votes and deletions still address the same answer.
	filtered := append(reference, map[string]interface{}{
		"chunks":   []interface{}{},
		"doc_aggs": []interface{}{},
	})
	return filtered, nil
}

type ChatSessionPayload struct {
	ID         string                   `json:"id"`
	ChatID     string                   `json:"chat_id"`
	Name       *string                  `json:"name,omitempty"`
	Messages   []map[string]interface{} `json:"messages"`
	Reference  []interface{}            `json:"reference"`
	UserID     *string                  `json:"user_id,omitempty"`
	Avatar     *string                  `json:"avatar,omitempty"`
	CreateDate *time.Time               `json:"create_date,omitempty"`
	UpdateDate *time.Time               `json:"update_date,omitempty"`
	CreateTime *int64                   `json:"create_time,omitempty"`
	UpdateTime *int64                   `json:"update_time,omitempty"`
}

func truncateSessionName(name string) string {
	chars := []rune(name)
	if len(chars) > 255 {
		return string(chars[:255])
	}
	return name
}

// Like the production chat API, session management is limited to the owner
// of an active chat. Joining a tenant does not grant its private history.
func (s *ChatSessionService) ensureOwnedChat(tx *gorm.DB, userID, chatID string) (*entity.Chat, error) {
	if userID == "" || chatID == "" {
		return nil, ErrChatSessionAccessDenied
	}
	var chat entity.Chat
	err := tx.Where("id = ? AND tenant_id = ? AND status = ?", chatID, userID, "1").Take(&chat).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, ErrChatSessionAccessDenied
	}
	if err != nil {
		return nil, err
	}
	return &chat, nil
}

func (s *ChatSessionService) GetSession(ctx context.Context, userID, chatID, sessionID string) (*ChatSessionPayload, common.ErrorCode, error) {
	return s.sessionPayload(ctx, userID, chatID, sessionID, nil, false)
}

func (s *ChatSessionService) UpdateSession(ctx context.Context, userID, chatID, sessionID string, req map[string]any) (*ChatSessionPayload, common.ErrorCode, error) {
	return s.sessionPayload(ctx, userID, chatID, sessionID, req, true)
}

func sessionUpdateFields(req map[string]any) (map[string]any, common.ErrorCode, error) {
	if len(req) == 0 {
		return nil, common.CodeArgumentError, errors.New("Request body cannot be empty")
	}
	for _, field := range []string{"message", "messages", "reference"} {
		if _, ok := req[field]; ok {
			if field == "reference" {
				return nil, common.CodeDataError, errors.New("`reference` cannot be changed.")
			}
			return nil, common.CodeDataError, errors.New("`messages` cannot be changed.")
		}
	}
	var unknown []string
	for field := range req {
		switch field {
		case "id", "dialog_id", "chat_id", "user_id", "name":
		default:
			unknown = append(unknown, field)
		}
	}
	if len(unknown) > 0 {
		sort.Strings(unknown)
		return nil, common.CodeExceptionError, fmt.Errorf("Unrecognized field name: %q", unknown[0])
	}
	updates := map[string]any{}
	if value, present := req["name"]; present {
		if value == nil {
			updates["name"] = nil
		} else {
			name, ok := value.(string)
			if !ok || strings.TrimSpace(name) == "" {
				return nil, common.CodeDataError, errors.New("`name` can not be empty.")
			}
			updates["name"] = truncateSessionName(strings.TrimSpace(name))
		}
	}
	return updates, common.CodeSuccess, nil
}

func (s *ChatSessionService) sessionPayload(ctx context.Context, userID, chatID, sessionID string, req map[string]any, update bool) (*ChatSessionPayload, common.ErrorCode, error) {
	var payload *ChatSessionPayload
	code := common.CodeServerError
	err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		// Keep the chat's active owner stable until the payload is read back.
		chat, err := s.ensureOwnedChat(tx.Clauses(clause.Locking{Strength: "SHARE"}), userID, chatID)
		if errors.Is(err, ErrChatSessionAccessDenied) {
			code = common.CodeAuthenticationError
			return errors.New("No authorization.")
		}
		if err != nil {
			return err
		}
		query := tx
		if update {
			query = tx.Clauses(clause.Locking{Strength: "UPDATE"})
		}
		row, err := s.chatSessionDAO.GetBySessionIDAndChatID(query, sessionID, chatID)
		if errors.Is(err, gorm.ErrRecordNotFound) {
			if !update {
				// Differentiate a wrong owned chat from an absent session without
				// exposing whether another principal's session exists.
				var count int64
				if e := tx.Model(&entity.ChatSession{}).Where("id=? AND dialog_id IN (?)", sessionID, tx.Model(&entity.Chat{}).Select("id").Where("tenant_id=? AND status=?", userID, "1")).Count(&count).Error; e != nil {
					return e
				}
				if count > 0 {
					code = common.CodeDataError
					return errors.New("Session does not belong to this chat!")
				}
			}
			code = common.CodeDataError
			return errors.New("Session not found!")
		}
		if err != nil {
			return err
		}
		if update {
			fields, invalid, err := sessionUpdateFields(req)
			if err != nil {
				code = invalid
				return err
			}
			if len(fields) > 0 {
				result := tx.Model(&entity.ChatSession{}).Where("id=? AND dialog_id=?", sessionID, chatID).Updates(fields)
				if result.Error != nil {
					return result.Error
				}
				if result.RowsAffected != 1 {
					code = common.CodeDataError
					return errors.New("Session not found!")
				}
				row, err = s.chatSessionDAO.GetBySessionIDAndChatID(tx, sessionID, chatID)
				if err != nil {
					return err
				}
			}
			chat = nil
		}
		payload, err = buildSessionPayload(row, chat)
		return err
	})
	if err != nil {
		if code == common.CodeServerError {
			err = errors.New("Unable to read or update chat session.")
		}
		return nil, code, err
	}
	return payload, common.CodeSuccess, nil
}

func (result *ListChatSessionsResponse) Payloads() ([]*ChatSessionPayload, error) {
	rows := make([]*ChatSessionPayload, 0, len(result.Sessions))
	for _, session := range result.Sessions {
		row, err := buildSessionPayload(session, nil)
		if err != nil {
			return nil, err
		}
		rows = append(rows, row)
	}
	return rows, nil
}

func parseMessages(raw json.RawMessage) ([]map[string]any, error) {
	raw = bytes.TrimSpace(raw)
	if len(raw) == 0 || bytes.Equal(raw, []byte("null")) {
		return []map[string]any{}, nil
	}
	if raw[0] == '{' {
		var wrapped struct {
			Messages json.RawMessage `json:"messages"`
		}
		if err := json.Unmarshal(raw, &wrapped); err != nil || len(wrapped.Messages) == 0 {
			return nil, errors.New("invalid stored conversation messages")
		}
		raw = bytes.TrimSpace(wrapped.Messages)
		if bytes.Equal(raw, []byte("null")) {
			return []map[string]any{}, nil
		}
	}
	if !json.Valid(raw) {
		return nil, errors.New("invalid stored conversation messages")
	}
	var messages []map[string]any
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	if err := dec.Decode(&messages); err != nil || messages == nil {
		return nil, errors.New("invalid stored conversation messages")
	}
	return messages, nil
}

func buildSessionPayload(session *entity.ChatSession, chat *entity.Chat) (*ChatSessionPayload, error) {
	messages, err := parseMessages(session.Message)
	if err != nil {
		return nil, err
	}
	refs, err := parseReferenceList(session.Reference)
	if err != nil {
		return nil, err
	}
	for _, item := range refs {
		if ref, ok := item.(map[string]any); ok {
			ref["chunks"] = formatReferenceChunks(ref)
		}
	}
	payload := &ChatSessionPayload{ID: session.ID, ChatID: session.DialogID, Name: session.Name, Messages: messages, Reference: refs, UserID: session.UserID, CreateDate: session.CreateDate, UpdateDate: session.UpdateDate, CreateTime: session.CreateTime, UpdateTime: session.UpdateTime}
	if chat != nil {
		avatar := ""
		if chat.Icon != nil {
			avatar = *chat.Icon
		}
		payload.Avatar = &avatar
	}
	return payload, nil
}

// Historical rows may contain raw retriever names or the public response
// spelling. Expose only the public citation fields and never stored vectors.
func formatReferenceChunks(ref map[string]any) []map[string]any {
	rows, _ := ref["chunks"].([]any)
	chunks := make([]SourcedChunk, 0, len(rows))
	for _, raw := range rows {
		row, ok := raw.(map[string]any)
		if !ok {
			continue
		}
		chunk := SourcedChunk{ID: answerString(row, "chunk_id", "id"), Content: answerString(row, "content", "text", "content_with_weight"), DocID: answerString(row, "doc_id", "document_id"), DocName: answerString(row, "docnm_kwd", "document_name"), DatasetID: referenceKBID(row["kb_id"]), ImageID: answerString(row, "image_id", "img_id"), Positions: row["positions"], URL: answerString(row, "url"), Similarity: row["similarity"], VectorSimilarity: row["vector_similarity"], TermSimilarity: row["term_similarity"], RowID: row["row_id"], DocType: row["doc_type_kwd"], DocumentMetadata: row["document_metadata"]}
		if chunk.DatasetID == "" {
			chunk.DatasetID = answerString(row, "dataset_id")
		}
		if chunk.DocType == nil {
			chunk.DocType = row["doc_type"]
		}
		if chunk.Positions == nil {
			chunk.Positions = row["position_int"]
		}
		chunks = append(chunks, chunk)
	}
	return ChunksFormat(chunks)
}

func (s *ChatSessionService) CreateSession(ctx context.Context, userID, chatID string, req map[string]interface{}) (*ChatSessionPayload, common.ErrorCode, error) {
	name := "New session"
	if rawName, exists := req["name"]; exists {
		nameStr, ok := rawName.(string)
		if !ok || strings.TrimSpace(nameStr) == "" {
			return nil, common.CodeDataError, errors.New("`name` can not be empty.")
		}
		name = strings.TrimSpace(nameStr)
	}
	nameRunes := []rune(name)
	if len(nameRunes) > 255 {
		name = string(nameRunes[:255])
	}

	var payload *ChatSessionPayload
	code := common.CodeServerError
	err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		dialog, err := s.ensureOwnedChat(tx.Clauses(clause.Locking{Strength: "SHARE"}), userID, chatID)
		if errors.Is(err, ErrChatSessionAccessDenied) {
			code = common.CodeAuthenticationError
			return errors.New("No authorization.")
		}
		if err != nil {
			return err
		}
		prologue := ""
		if dialog.PromptConfig != nil {
			if value, ok := dialog.PromptConfig["prologue"].(string); ok {
				prologue = value
			}
		}
		messagesJSON, _ := json.Marshal([]map[string]interface{}{
			{
				"role":    "assistant",
				"content": prologue,
			},
		})

		referenceJSON, _ := json.Marshal([]interface{}{})

		conv := &entity.ChatSession{
			ID:        common.GenerateUUID(),
			DialogID:  chatID,
			Name:      &name,
			Message:   messagesJSON,
			UserID:    &userID,
			Reference: referenceJSON,
		}

		if err := tx.Create(conv).Error; err != nil {
			return err
		}
		row, err := s.chatSessionDAO.GetBySessionIDAndChatID(tx, conv.ID, chatID)
		if err != nil {
			return err
		}
		payload, err = buildSessionPayload(row, nil)
		return err
	})
	if err != nil {
		return nil, code, err
	}
	return payload, common.CodeSuccess, nil
}

func (s *ChatSessionService) DeleteSessions(ctx context.Context, userID, chatID string, req map[string]interface{}) (interface{}, string, common.ErrorCode, error) {
	_, err := s.ensureOwnedChat(dao.DB.WithContext(ctx), userID, chatID)
	if err != nil && !errors.Is(err, ErrChatSessionAccessDenied) {
		return nil, "", common.CodeServerError, err
	}
	if err != nil {
		return false, "No authorization.", common.CodeAuthenticationError, errors.New("No authorization.")
	}

	if len(req) == 0 {
		return map[string]interface{}{}, "success", common.CodeSuccess, nil
	}

	for key := range req {
		if key != "ids" && key != "delete_all" {
			return nil, "", common.CodeBadRequest, errors.New("Invalid selector.")
		}
	}
	_, present := req["ids"]
	sessionIDs, hasIDs := stringSliceFromValue(req["ids"])
	deleteAll, isBool := req["delete_all"].(bool)
	if _, ok := req["delete_all"]; ok && !isBool || present && (!hasIDs || deleteAll) {
		return nil, "", common.CodeBadRequest, errors.New("Invalid selector.")
	}
	if !hasIDs || len(sessionIDs) == 0 {

		if deleteAll {
			sessions, err := s.chatSessionDAO.ListByDialogID(chatID)
			if err != nil {
				return nil, "", common.CodeServerError, err
			}
			for _, session := range sessions {
				sessionIDs = append(sessionIDs, session.ID)
			}
			if len(sessionIDs) == 0 {
				return map[string]interface{}{}, "success", common.CodeSuccess, nil
			}
		} else {
			return map[string]interface{}{}, "success", common.CodeSuccess, nil
		}
	}

	uniqueIDs, duplicateMessages := checkDuplicateChatSessionIDs(sessionIDs)

	errorsList := make([]string, 0)
	successCount := 0
	cleanupFailed := false

	for _, sid := range uniqueIDs {
		err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
			if err := tx.Exec("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", "runtime-upload-cleanup:"+userID).Error; err != nil {
				return err
			}
			if _, err := s.ensureOwnedChat(tx.Clauses(clause.Locking{Strength: "SHARE"}), userID, chatID); err != nil {
				return err
			}
			row, err := s.chatSessionDAO.GetBySessionIDAndChatID(tx.Clauses(clause.Locking{Strength: "UPDATE"}), sid, chatID)
			if err != nil {
				return err
			}
			if err = s.removeSessionUploadFiles(tx, userID, row); err != nil {
				return err
			}
			result := tx.Where("id=? AND dialog_id=?", sid, chatID).Delete(&entity.ChatSession{})
			if result.Error != nil {
				return result.Error
			}
			if result.RowsAffected != 1 {
				return gorm.ErrRecordNotFound
			}
			return nil
		})
		if errors.Is(err, gorm.ErrRecordNotFound) {
			errorsList = append(errorsList, fmt.Sprintf("The chat doesn't own the session %s", sid))
			continue
		}
		if err != nil {
			errorsList = append(errorsList, fmt.Sprintf("Session %s deletion could not be confirmed.", sid))
			cleanupFailed = true
			continue
		}
		successCount++
	}

	allErrors := append(errorsList, duplicateMessages...)

	if len(allErrors) > 0 {
		if successCount > 0 {
			return map[string]interface{}{
				"success_count": successCount,
				"errors":        allErrors,
			}, fmt.Sprintf("Partially deleted %d sessions with %d errors", successCount, len(allErrors)), common.CodeSuccess, nil
		}

		if cleanupFailed {
			return nil, "", common.CodeServerError, errors.New(strings.Join(allErrors, "; "))
		}
		return nil, "", common.CodeDataError, errors.New(strings.Join(allErrors, "; "))
	}

	return true, "success", common.CodeSuccess, nil
}

func stringSliceFromValue(value interface{}) ([]string, bool) {
	var raw []interface{}
	switch typed := value.(type) {
	case []interface{}:
		raw = typed
	case []string:
		raw = make([]interface{}, 0, len(typed))
		for _, item := range typed {
			raw = append(raw, item)
		}
	default:
		return nil, false
	}

	ids := make([]string, 0, len(raw))
	for _, item := range raw {
		id, ok := item.(string)
		if !ok || strings.TrimSpace(id) == "" {
			return nil, false
		}
		ids = append(ids, id)
	}
	return ids, true
}

func checkDuplicateChatSessionIDs(ids []string) ([]string, []string) {
	idCount := make(map[string]int, len(ids))
	uniqueIDs := make([]string, 0, len(ids))
	for _, id := range ids {
		id = strings.TrimSpace(id)
		if id == "" {
			continue
		}
		idCount[id]++
		if idCount[id] == 1 {
			uniqueIDs = append(uniqueIDs, id)
		}
	}

	duplicateMessages := make([]string, 0)
	for _, id := range uniqueIDs {
		if idCount[id] > 1 {
			duplicateMessages = append(duplicateMessages, fmt.Sprintf("Duplicate session ids: %s", id))
		}
	}
	return uniqueIDs, duplicateMessages
}

// removeSessionUploadFiles follows the same owner lock and namespace as Python.
// Never use client-supplied locations or remove a shared or managed upload.
func (s *ChatSessionService) removeSessionUploadFiles(tx *gorm.DB, owner string, session *entity.ChatSession) error {
	messages, err := parseMessages(session.Message)
	if err != nil {
		return err
	}
	var keys []string
	seen := map[string]bool{}
	for _, msg := range messages {
		for _, field := range []string{"files", "generated_files"} {
			items, _ := msg[field].([]any)
			for _, item := range items {
				file, _ := item.(map[string]any)
				id, _ := file["id"].(string)
				if file["created_by"] != owner || !runtimeUploadID.MatchString(id) || seen[id] {
					continue
				}
				seen[id] = true
				keys = append(keys, id)
			}
		}
	}
	// Linked image batches need the production gallery retirement transaction.
	tables := map[string]bool{}
	var names []string
	if err := tx.Raw("SELECT table_name FROM information_schema.tables WHERE table_schema=current_schema() AND table_name IN ('t_ai_image_batches','t_ai_video_jobs')").Scan(&names).Error; err != nil {
		return err
	}
	for _, name := range names {
		tables[name] = true
	}
	if tables["t_ai_image_batches"] {
		var linked bool
		if err := tx.Raw("SELECT EXISTS(SELECT 1 FROM t_ai_image_batches WHERE session_id=? AND chat_id=?)", session.ID, session.DialogID).Scan(&linked).Error; err != nil {
			return err
		}
		if linked {
			return errors.New("managed image session requires production deletion")
		}
	}
	var remove []string
	for _, id := range keys {
		referenced := false
		// Pass jsonpath as data so GORM does not interpret its predicate as a placeholder.
		path := "$.** ? (@.id == $attachment || @.file_id == $attachment)"
		vars := fmt.Sprintf(`{"attachment":"%s"}`, id)
		if err := tx.Raw(`SELECT EXISTS(SELECT 1 FROM t_ai_conversations WHERE id<>? AND jsonb_path_exists(message,?::jsonpath,?::jsonb))
            OR EXISTS(SELECT 1 FROM t_ai_api4conversations WHERE jsonb_path_exists(message,?::jsonpath,?::jsonb) OR jsonb_path_exists(dsl,?::jsonpath,?::jsonb))`, session.ID, path, vars, path, vars, path, vars).Scan(&referenced).Error; err != nil {
			return err
		}
		if referenced {
			continue
		}
		if tables["t_ai_image_batches"] {
			if err := tx.Raw(`SELECT EXISTS(SELECT 1 FROM t_ai_image_batches WHERE owner_id=? AND state<>'removed' AND (mask_file_id=? OR input_ids@>jsonb_build_array(?::text) OR images@>jsonb_build_array(jsonb_build_object('id',?::text))))`, owner, id, id, id).Scan(&referenced).Error; err != nil {
				return err
			}
			if referenced {
				continue
			}
		}
		if tables["t_ai_video_jobs"] {
			if err := tx.Raw("SELECT EXISTS(SELECT 1 FROM t_ai_video_jobs WHERE owner_id=? AND scope='platform' AND frame_id=?)", owner, id).Scan(&referenced).Error; err != nil {
				return err
			}
			if referenced {
				continue
			}
		}
		remove = append(remove, id, id+".upload.json")
	}
	if len(remove) == 0 {
		return nil
	}
	store := storage.ForRuntimeUploads(storage.GetStorageFactory().GetStorage())
	checker, ok := store.(agentUploadObjectChecker)
	if !ok {
		return ErrAgentUploadCleanup
	}
	return compensateAgentUploads(tx.Statement.Context, store, checker, owner+"-downloads", remove, nil)
}

type chunkPagerankAdjuster interface {
	AdjustChunkPagerank(ctx context.Context, indexName, chunkID, kbID string, delta, minWeight, maxWeight float64) error
}

// DeleteSessionMessage removes only an intact turn and the reference slot for its answer.
func (s *ChatSessionService) DeleteSessionMessage(ctx context.Context, userID, chatID, sessionID, msgID string) (*ChatSessionPayload, common.ErrorCode, error) {
	return s.mutateSessionMessage(ctx, userID, chatID, sessionID, msgID, nil, "")
}

func (s *ChatSessionService) UpdateMessageFeedback(ctx context.Context, userID, chatID, sessionID, msgID string, req map[string]any) (*ChatSessionPayload, common.ErrorCode, error) {
	vote, ok := req["thumbup"].(bool)
	if !ok {
		return nil, common.CodeDataError, errors.New("thumbup must be a boolean")
	}
	feedback, ok := req["feedback"].(string)
	if !ok && req["feedback"] != nil {
		return nil, common.CodeDataError, errors.New("feedback must be a string")
	}
	return s.mutateSessionMessage(ctx, userID, chatID, sessionID, msgID, &vote, feedback)
}

// Lock the same owner and session rows as sessionPayload. The ranking service
// runs after commit, and only when the persisted vote actually changed.
func (s *ChatSessionService) mutateSessionMessage(ctx context.Context, userID, chatID, sessionID, msgID string, vote *bool, feedback string) (*ChatSessionPayload, common.ErrorCode, error) {
	var payload *ChatSessionPayload
	var reference map[string]any
	var undo bool
	code := common.CodeServerError
	err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		_, err := s.ensureOwnedChat(tx.Clauses(clause.Locking{Strength: "SHARE"}), userID, chatID)
		if errors.Is(err, ErrChatSessionAccessDenied) {
			code = common.CodeAuthenticationError
			return errors.New("No authorization.")
		}
		if err != nil {
			return err
		}
		row, err := s.chatSessionDAO.GetBySessionIDAndChatID(tx.Clauses(clause.Locking{Strength: "UPDATE"}), sessionID, chatID)
		if errors.Is(err, gorm.ErrRecordNotFound) {
			code = common.CodeDataError
			return errors.New("Session not found!")
		}
		if err != nil {
			return err
		}
		messages, err := parseMessages(row.Message)
		if err != nil {
			return err
		}
		references, err := parseReferenceList(row.Reference)
		if err != nil {
			return err
		}
		idx, slot := -1, 0
		for i, m := range messages {
			if m["role"] != "assistant" || i == 0 {
				continue
			}
			if m["id"] == msgID {
				if idx >= 0 {
					code = common.CodeDataError
					return errors.New("Ambiguous message ID.")
				}
				idx = i
			} else if idx < 0 {
				slot++
			}
		}
		if idx < 0 {
			code = common.CodeDataError
			return errors.New("Message not found!")
		}
		fields := map[string]any{}
		if vote == nil {
			if messages[idx-1]["role"] != "user" || messages[idx-1]["id"] != msgID {
				code = common.CodeDataError
				return errors.New("Invalid message pair.")
			}
			messages = append(messages[:idx-1], messages[idx+1:]...)
			if slot < len(references) {
				references = append(references[:slot], references[slot+1:]...)
			}
			row.Reference, err = json.Marshal(references)
			if err != nil {
				return err
			}
			fields["reference"] = row.Reference
		} else {
			answer := messages[idx]
			prior, known := answer["thumbup"].(bool)
			if (!known || prior != *vote) && slot < len(references) {
				reference, _ = references[slot].(map[string]any)
				undo = known
			}
			answer["thumbup"] = *vote
			if *vote {
				delete(answer, "feedback")
			} else if feedback != "" {
				answer["feedback"] = feedback
			}
		}
		row.Message, err = json.Marshal(messages)
		if err != nil {
			return err
		}
		fields["message"] = row.Message
		result := tx.Model(&entity.ChatSession{}).Where("id=? AND dialog_id=?", sessionID, chatID).Updates(fields)
		if result.Error != nil {
			return result.Error
		}
		if result.RowsAffected != 1 {
			return gorm.ErrRecordNotFound
		}
		row, err = s.chatSessionDAO.GetBySessionIDAndChatID(tx, sessionID, chatID)
		if err != nil {
			return err
		}
		payload, err = buildSessionPayload(row, nil)
		return err
	})
	if err != nil {
		if code == common.CodeServerError {
			err = errors.New("Unable to update chat session.")
		}
		return nil, code, err
	}
	if vote != nil && len(reference) > 0 {
		if undo {
			s.applyChunkFeedback(ctx, userID, reference, *vote)
		}
		s.applyChunkFeedback(ctx, userID, reference, *vote)
	}
	return payload, common.CodeSuccess, nil
}

const (
	upvoteWeightIncrement   = 1
	downvoteWeightDecrement = 1
	minPagerankWeight       = 0.0
	maxPagerankWeight       = 100.0
	chunkFeedbackTimeout    = 30 * time.Second
)

type feedbackChunkRow struct {
	chunkID string
	kbID    string
	chunk   map[string]interface{}
}

// applyChunkFeedback records a thumb vote against the chunks that produced a
// session message. It mirrors Python's ChunkFeedbackService.apply_feedback:
// feature-flagged by CHUNK_FEEDBACK_ENABLED, split by relevance unless
// CHUNK_FEEDBACK_WEIGHTING=uniform, and clamped through the document engine.
func (s *ChatSessionService) applyChunkFeedback(ctx context.Context, tenantID string, reference map[string]interface{}, isPositive bool) (map[string]interface{}, error) {
	if !chunkFeedbackEnabled() {
		common.Debug("Chunk feedback feature is disabled")
		return map[string]interface{}{
			"success_count": 0,
			"fail_count":    0,
			"chunk_ids":     []string{},
			"disabled":      true,
		}, nil
	}
	if ctx == nil {
		ctx = context.Background()
	}
	if _, ok := ctx.Deadline(); !ok {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, chunkFeedbackTimeout)
		defer cancel()
	}

	rows := feedbackRowsFromReference(reference)
	chunkIDs := make([]string, 0, len(rows))
	for _, row := range rows {
		chunkIDs = append(chunkIDs, row.chunkID)
	}
	if len(rows) == 0 {
		common.Debug("No chunk IDs found in reference for feedback")
		return map[string]interface{}{
			"success_count": 0,
			"fail_count":    0,
			"chunk_ids":     chunkIDs,
		}, nil
	}

	signedBudget := float64(upvoteWeightIncrement)
	if !isPositive {
		signedBudget = -float64(downvoteWeightDecrement)
	}
	weighting := chunkFeedbackWeighting()
	deltas := allocateFeedbackDeltas(rows, signedBudget, weighting)
	store := s.feedbackEngine()
	if typed, ok := store.(interface{ Type() string }); ok && typed.Type() == string(engine.EngineInfinity) {
		// Infinity stores pagerank as an integer. As in Python, a single
		// relevance unit goes to the largest remainder (first on ties).
		// Uniform mode instead applies a full unit per referenced chunk.
		best := 0
		for i := range deltas {
			if math.Abs(deltas[i].delta) > math.Abs(deltas[best].delta) {
				best = i
			}
			if weighting == "uniform" {
				deltas[i].delta = signedBudget
			}
		}
		if weighting != "uniform" {
			deltas = deltas[best : best+1]
			deltas[0].delta = signedBudget
		}
	}

	successCount := 0
	failCount := 0
	for _, delta := range deltas {
		if delta.delta == 0 {
			continue
		}
		if s.updateChunkWeight(ctx, tenantID, delta.chunkID, delta.kbID, delta.delta) {
			successCount++
		} else {
			failCount++
		}
	}

	common.Info("Applied chunk feedback",
		zap.Bool("is_positive", isPositive),
		zap.String("weighting", weighting),
		zap.Int("success_count", successCount),
		zap.Int("chunk_count", len(chunkIDs)),
	)
	return map[string]interface{}{
		"success_count": successCount,
		"fail_count":    failCount,
		"chunk_ids":     chunkIDs,
	}, nil
}

type feedbackDelta struct {
	chunkID string
	kbID    string
	delta   float64
}

func chunkFeedbackEnabled() bool {
	return strings.ToLower(os.Getenv("CHUNK_FEEDBACK_ENABLED")) == "true"
}

func chunkFeedbackWeighting() string {
	weighting := strings.ToLower(strings.TrimSpace(os.Getenv("CHUNK_FEEDBACK_WEIGHTING")))
	if weighting == "uniform" || weighting == "relevance" {
		return weighting
	}
	return "relevance"
}

func feedbackRowsFromReference(reference map[string]interface{}) []feedbackChunkRow {
	if len(reference) == 0 {
		return nil
	}
	rawChunks, ok := reference["chunks"].([]interface{})
	if !ok {
		if chunks, ok := reference["chunks"].([]map[string]interface{}); ok {
			rows := make([]feedbackChunkRow, 0, len(chunks))
			for _, chunk := range chunks {
				if row, ok := feedbackRowFromChunk(chunk); ok {
					rows = append(rows, row)
				}
			}
			return rows
		}
		return nil
	}
	rows := make([]feedbackChunkRow, 0, len(rawChunks))
	for _, raw := range rawChunks {
		chunk, ok := raw.(map[string]interface{})
		if !ok {
			continue
		}
		if row, ok := feedbackRowFromChunk(chunk); ok {
			rows = append(rows, row)
		}
	}
	return rows
}

func feedbackRowFromChunk(chunk map[string]interface{}) (feedbackChunkRow, bool) {
	chunkID := stringFromValue(chunk["id"])
	if chunkID == "" {
		chunkID = stringFromValue(chunk["chunk_id"])
	}
	kbID := stringFromValue(chunk["dataset_id"])
	if kbID == "" {
		kbID = stringFromValue(chunk["kb_id"])
	}
	if chunkID == "" || kbID == "" {
		return feedbackChunkRow{}, false
	}
	return feedbackChunkRow{chunkID: chunkID, kbID: kbID, chunk: chunk}, true
}

func allocateFeedbackDeltas(rows []feedbackChunkRow, signedBudget float64, weighting string) []feedbackDelta {
	if len(rows) == 0 {
		return nil
	}
	if weighting == "uniform" {
		step := signedBudget / float64(len(rows))
		deltas := make([]feedbackDelta, 0, len(rows))
		for _, row := range rows {
			deltas = append(deltas, feedbackDelta{chunkID: row.chunkID, kbID: row.kbID, delta: step})
		}
		return deltas
	}

	magnitudes := make([]float64, 0, len(rows))
	for _, row := range rows {
		signal := retrievalSignal(row.chunk)
		if signal <= 0 {
			signal = 1
		}
		magnitudes = append(magnitudes, signal)
	}
	parts := splitFloatBudget(magnitudes, math.Abs(signedBudget))
	sign := math.Copysign(1, signedBudget)
	deltas := make([]feedbackDelta, 0, len(rows))
	for i, row := range rows {
		deltas = append(deltas, feedbackDelta{chunkID: row.chunkID, kbID: row.kbID, delta: sign * parts[i]})
	}
	return deltas
}

func retrievalSignal(chunk map[string]interface{}) float64 {
	best := 0.0
	for _, key := range []string{"similarity", "vector_similarity", "term_similarity"} {
		val, ok := floatValue(chunk[key])
		if ok && !math.IsInf(val, 0) && !math.IsNaN(val) && val > best {
			best = val
		}
	}
	return best
}

func splitFloatBudget(magnitudes []float64, budget float64) []float64 {
	n := len(magnitudes)
	out := make([]float64, n)
	if n == 0 || budget == 0 {
		return out
	}
	total := 0.0
	for _, magnitude := range magnitudes {
		total += magnitude
	}
	if total <= 0 {
		base := budget / float64(n)
		for i := range out {
			out[i] = base
		}
		return out
	}

	for i, magnitude := range magnitudes {
		out[i] = budget * magnitude / total
	}
	return out
}

func (s *ChatSessionService) feedbackEngine() engine.DocEngine {
	if s.docEngine != nil {
		return s.docEngine
	}
	return engine.Get()
}

func (s *ChatSessionService) updateChunkWeight(ctx context.Context, tenantID, chunkID, kbID string, delta float64) bool {
	docEngine := s.feedbackEngine()
	if docEngine == nil {
		common.Warn("Document engine is not initialized; chunk feedback skipped",
			zap.String("chunk_id", chunkID),
			zap.String("kb_id", kbID),
		)
		return false
	}

	indexName := fmt.Sprintf("multirag_%s", tenantID)
	if adjuster, ok := docEngine.(chunkPagerankAdjuster); ok {
		if err := adjuster.AdjustChunkPagerank(ctx, indexName, chunkID, kbID, delta, minPagerankWeight, maxPagerankWeight); err != nil {
			common.Warn("Failed atomic pagerank adjust for chunk",
				zap.String("chunk_id", chunkID),
				zap.Error(err),
			)
			return false
		}
		return true
	}

	rawChunk, err := docEngine.GetChunk(ctx, indexName, chunkID, []string{kbID})
	if err != nil {
		common.Warn("Chunk not found for feedback",
			zap.String("chunk_id", chunkID),
			zap.String("index", indexName),
			zap.Error(err),
		)
		return false
	}
	chunk, ok := rawChunk.(map[string]interface{})
	if !ok {
		common.Warn("Unexpected chunk shape for feedback",
			zap.String("chunk_id", chunkID),
			zap.String("kb_id", kbID),
			zap.String("index", indexName),
			zap.String("chunk_type", fmt.Sprintf("%T", rawChunk)),
		)
		return false
	}

	currentWeight, _ := floatValue(chunk[common.PAGERANK_FLD])
	nextWeight := currentWeight + delta
	if nextWeight < minPagerankWeight {
		nextWeight = minPagerankWeight
	}
	if nextWeight > maxPagerankWeight {
		nextWeight = maxPagerankWeight
	}

	newValue := map[string]interface{}{common.PAGERANK_FLD: nextWeight}
	if typed, ok := docEngine.(interface{ Type() string }); nextWeight <= 0 && ok && typed.Type() == string(engine.EngineElasticsearch) {
		newValue = map[string]interface{}{"remove": common.PAGERANK_FLD}
	}
	if err := docEngine.UpdateChunks(ctx, map[string]interface{}{"id": chunkID}, newValue, indexName, kbID); err != nil {
		common.Warn("Failed to update chunk pagerank",
			zap.String("chunk_id", chunkID),
			zap.Error(err),
		)
		return false
	}
	return true
}

func floatValue(value interface{}) (float64, bool) {
	switch v := value.(type) {
	case float64:
		return v, true
	case float32:
		return float64(v), true
	case int:
		return float64(v), true
	case int64:
		return float64(v), true
	case int32:
		return float64(v), true
	case json.Number:
		f, err := v.Float64()
		return f, err == nil
	case string:
		f, err := strconv.ParseFloat(strings.TrimSpace(v), 64)
		return f, err == nil
	default:
		return 0, false
	}
}

func parseReferenceList(raw json.RawMessage) ([]any, error) {
	refs := []any{}
	if len(raw) > 0 {
		if !json.Valid(raw) {
			return nil, errors.New("invalid stored references")
		}
		dec := json.NewDecoder(bytes.NewReader(raw))
		dec.UseNumber()
		if err := dec.Decode(&refs); err != nil {
			return nil, errors.New("invalid stored references")
		}
		if refs == nil {
			refs = []any{}
		}
	}
	return refs, nil
}
