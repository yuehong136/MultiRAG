package service

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/redis/go-redis/v9"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/utility"
)

// A Go execution ID can also be a client-provided, Redis-only conversation
// key. Only append to an existing SQL session owned by this actor and agent.
func ownedAgentSession(db *gorm.DB, actorID, canvasID, sessionID string) *gorm.DB {
	return db.Model(&entity.API4Conversation{}).Where("id = ? AND dialog_id = ? AND user_id = ? AND source = ?", sessionID, canvasID, actorID, "agent")
}

func agentTurnQuestion(req *AgentRunRequest) (string, error) {
	if req.Resume == nil {
		if req.Query != "" || len(req.Inputs) == 0 {
			return req.Query, nil
		}
		raw, err := json.Marshal(req.Inputs)
		return string(raw), err
	}
	if s, ok := req.Resume.(string); ok {
		return s, nil
	}
	raw, err := json.Marshal(req.Resume)
	return string(raw), err
}

func appendAgentTurn(session *entity.API4Conversation, question, messageID string, messages []map[string]any, reference map[string]any) error {
	var history []json.RawMessage
	if len(session.Message) > 0 {
		if err := json.Unmarshal(session.Message, &history); err != nil {
			return err
		}
	}
	var content strings.Builder
	for _, m := range messages {
		text, _ := m["content"].(string)
		content.WriteString(text)
		if m["start_to_think"] == true {
			content.WriteString("<think>")
		} else if m["end_to_think"] == true {
			content.WriteString("</think>")
		}
	}
	now := time.Now().Unix()
	appendMessage := func(role, id, text string) error {
		value, err := json.Marshal(map[string]any{"role": role, "id": id, "content": text, "created_at": now})
		if err == nil {
			history = append(history, value)
		}
		return err
	}
	if question != "" {
		if err := appendMessage("user", utility.GenerateToken(), question); err != nil {
			return err
		}
	}
	if err := appendMessage("assistant", messageID, content.String()); err != nil {
		return err
	}
	previous, err := decodeAgentSessionJSON(session.Reference)
	if err != nil {
		return err
	}
	switch previous.(type) {
	case nil, []any, map[string]any:
	default:
		return fmt.Errorf("invalid session reference data")
	}
	refs, err := agentSessionReferences(previous)
	if err != nil {
		return err
	}
	if reference == nil {
		reference = map[string]any{"chunks": []any{}}
	}
	encoded, err := json.Marshal(append(refs, reference))
	if err != nil {
		return err
	}
	session.Message, err = json.Marshal(history)
	if err == nil {
		session.Reference = encoded
	}
	return err
}

// Keep the SQL row locked until the Redis lease holder has decided whether
// cancellation won. A failed or cancelled run must leave no assistant turn.
func finalizeAgentTurn(ctx context.Context, client *redis.Client, runID, token string, record *agentExecutionRecord, req *AgentRunRequest, messageID string, messages []map[string]any, ref map[string]any) (string, error) {
	finalize := func() (string, error) { return finalizeAgentExecution(ctx, client, runID, token, record) }
	if record.SessionID == "" || len(messages) == 0 || (record.Status != "succeeded" && record.Status != "waiting") {
		return finalize()
	}
	var status string
	cancelled := errors.New("agent turn cancelled")
	err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		scoped := func() *gorm.DB { return ownedAgentSession(tx, record.ActorID, record.CanvasID, record.SessionID) }
		var session entity.API4Conversation
		err := scoped().Select("message", "reference").Clauses(clause.Locking{Strength: "UPDATE"}).Take(&session).Error
		if err != nil && !errors.Is(err, gorm.ErrRecordNotFound) {
			return err
		}
		if err == nil {
			question, err := agentTurnQuestion(req)
			if err != nil {
				return err
			}
			if err = appendAgentTurn(&session, question, messageID, messages, ref); err != nil {
				return err
			}
			result := scoped().Updates(map[string]any{"message": session.Message, "reference": session.Reference})
			if result.Error != nil {
				return result.Error
			}
			if result.RowsAffected != 1 {
				return errors.New("agent session update lost")
			}
		}
		status, err = finalize()
		if err == nil && status == "cancelled" {
			return cancelled
		}
		return err
	})
	if errors.Is(err, cancelled) {
		return status, nil
	}
	if err != nil && status == "" {
		record.Status = "failed"
		record.InterruptIDs = nil
		status, finalErr := finalize()
		if finalErr == nil && status == "cancelled" {
			return status, nil
		}
		return status, errors.Join(err, finalErr)
	}
	return status, err
}
