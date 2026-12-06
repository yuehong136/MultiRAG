package service

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"strings"

	"gorm.io/gorm"

	"multirag/internal/dao"
	"multirag/internal/entity"
)

var ErrChatSessionAccessDenied = errors.New("conversation is not accessible")

// A conversation belongs to its actual user or the dialog owner. Active tenant
// membership alone never permits another member's private conversation.
func authorizedChatSessionQuery(ctx context.Context, actor string) *gorm.DB {
	return dao.DB.WithContext(ctx).Model(&entity.ChatSession{}).
		Where("EXISTS (SELECT 1 FROM t_ai_dialogs AS dialog WHERE dialog.id = t_ai_conversations.dialog_id AND dialog.status = ? AND (dialog.tenant_id = ? OR t_ai_conversations.user_id = ?) AND EXISTS (SELECT 1 FROM t_ai_user_tenants AS membership WHERE membership.tenant_id = dialog.tenant_id AND membership.user_id = ? AND membership.status = ? AND membership.role IN ('owner', 'admin', 'normal')) AND EXISTS (SELECT 1 FROM t_ai_tenants AS owner_tenant WHERE owner_tenant.id = dialog.tenant_id AND owner_tenant.status = ?) AND EXISTS (SELECT 1 FROM t_ai_users AS owner_user WHERE owner_user.id = dialog.tenant_id AND owner_user.status = ?))", "1", actor, actor, actor, "1", "1", "1").
		Where("EXISTS (SELECT 1 FROM t_ai_users AS actor WHERE actor.id = ? AND actor.status = ?)", actor, "1")
}

func chatSessionReadError(err error) error {
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return ErrChatSessionAccessDenied
	}
	return err
}

// JSONMap's compatibility scanner uses float64. Completion re-reads its own
// authorized dialog JSON with UseNumber before interpreting filter operands.
func loadExactDialogConfig(ctx context.Context, dialog *entity.Chat) error {
	var prompt, setting, filter []byte
	if err := dao.DB.WithContext(ctx).Model(&entity.Chat{}).Select("prompt_config", "llm_setting", "meta_data_filter").Where("id = ? AND tenant_id = ? AND status = ?", dialog.ID, dialog.TenantID, "1").Row().Scan(&prompt, &setting, &filter); err != nil {
		return err
	}
	for _, item := range []struct {
		raw []byte
		dst *entity.JSONMap
	}{{prompt, &dialog.PromptConfig}, {setting, &dialog.LLMSetting}} {
		if len(item.raw) == 0 || string(item.raw) == "null" {
			*item.dst = nil
			continue
		}
		decoder := json.NewDecoder(bytes.NewReader(item.raw))
		decoder.UseNumber()
		if err := decoder.Decode(item.dst); err != nil {
			return ErrRetrievalArgument
		}
	}
	if len(filter) == 0 || string(filter) == "null" {
		dialog.MetaDataFilter = nil
	} else {
		var parsed entity.JSONMap
		decoder := json.NewDecoder(bytes.NewReader(filter))
		decoder.UseNumber()
		if err := decoder.Decode(&parsed); err != nil {
			return ErrRetrievalArgument
		}
		dialog.MetaDataFilter = &parsed
	}
	return nil
}

func completionMessages(session *entity.ChatSession, incoming []map[string]interface{}) ([]map[string]interface{}, error) {
	if len(incoming) != 1 || len(session.Message) == 0 {
		return incoming, nil
	}
	var stored struct {
		Messages []map[string]interface{} `json:"messages"`
	}
	decoder := json.NewDecoder(bytes.NewReader(session.Message))
	decoder.UseNumber()
	if err := decoder.Decode(&stored); err != nil {
		return nil, errors.New("invalid stored conversation messages")
	}
	if id, ok := incoming[0]["id"].(string); ok && id != "" {
		for i, message := range stored.Messages {
			if message["role"] == "user" && message["id"] == id {
				stored.Messages = stored.Messages[:i]
				break
			}
		}
	}
	return append(stored.Messages, incoming...), nil
}

func completionQuestion(content any) string {
	if text, ok := content.(string); ok {
		return strings.TrimSpace(text)
	}
	parts := []string{}
	add := func(block map[string]interface{}) {
		if block["type"] == "text" {
			if text, ok := block["text"].(string); ok {
				parts = append(parts, text)
			}
		}
	}
	switch blocks := content.(type) {
	case []interface{}:
		for _, value := range blocks {
			if block, ok := value.(map[string]interface{}); ok {
				add(block)
			}
		}
	case []map[string]interface{}:
		for _, block := range blocks {
			add(block)
		}
	}
	return strings.TrimSpace(strings.Join(parts, "\n"))
}

func completionDocIDs(message map[string]interface{}) ([]string, error) {
	value, exists := message["doc_ids"]
	if !exists || value == nil {
		return nil, nil
	}
	data, err := json.Marshal(value)
	if err != nil {
		return nil, ErrRetrievalArgument
	}
	var ids []string
	if err := json.Unmarshal(data, &ids); err != nil {
		return nil, ErrRetrievalArgument
	}
	if ids == nil {
		return nil, nil
	}
	for _, id := range ids {
		if !exactVectorID(id) {
			return nil, ErrRetrievalArgument
		}
	}
	return vectorIDs(ids)
}

// A configured no-answer line describes missing evidence. Its text remains
// visible, but neither model-authored markers nor embedding matches are sources.
func isNoAnswer(answer, noAnswer string) bool {
	clean, _ := cleanAnswerCitations(answer, nil, false)
	return strings.TrimSpace(noAnswer) != "" && strings.TrimSpace(clean) == strings.TrimSpace(noAnswer)
}
func withoutNoAnswerCitations(frame AnswerFrame, noAnswer string) AnswerFrame {
	if isNoAnswer(frame.Answer, noAnswer) {
		frame.Answer, _ = cleanAnswerCitations(frame.Answer, nil, false)
		frame.Reference = answerReference(nil)
	}
	return frame
}
