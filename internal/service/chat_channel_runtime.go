package service

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"strings"
	"time"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"

	"multirag/internal/channels/core"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
)

type ChannelRuntime interface {
	Snapshot(core.Account) core.Snapshot
}

// SetRuntime is called during startup, before the HTTP server accepts traffic.
func (s *ChatChannelService) SetRuntime(runtime ChannelRuntime) {
	s.runtime = runtime
}

func (s *ChatChannelService) ChannelStatus(ctx context.Context, actor, id string, pairGeneration int) (map[string]any, common.ErrorCode, error) {
	if actor == "" || id == "" {
		return nil, common.CodeAuthenticationError, dao.ErrChannelAccess
	}
	rows, err := dao.ChannelAccounts(ctx, dao.DB, id)
	if err != nil {
		return nil, common.CodeServerError, err
	}
	if len(rows) != 1 || rows[0].TenantID != actor {
		return nil, common.CodeAuthenticationError, dao.ErrChannelAccess
	}
	a := rows[0]
	if pairGeneration != 0 && (pairGeneration != a.Generation || a.Provider != "whatsapp") {
		return nil, common.CodeDataError, ErrInvalidChannel
	}
	state := core.Snapshot{Status: "waiting"}
	if s.runtime != nil {
		state = s.runtime.Snapshot(a).Current(time.Now())
	}
	if err := dao.CurrentChannelAccount(ctx, dao.DB, a); err != nil {
		if errors.Is(err, dao.ErrChannelAccess) {
			return nil, common.CodeAuthenticationError, err
		}
		return nil, common.CodeServerError, err
	}
	data := map[string]any{"binding_id": id, "generation": a.Generation, "status": state.Status}
	if pairGeneration != 0 {
		data["qr_data_url"], data["expires_at"] = nil, nil
		if state.Status == "qr" {
			data["qr_data_url"], data["expires_at"] = state.QR, state.ExpiresAt
		}
	}
	return data, common.CodeSuccess, nil
}

func channelID(scope, id string) string {
	sum := sha256.Sum256([]byte(scope + "\x00" + id))
	return hex.EncodeToString(sum[:16])
}

type channelAnswer func(context.Context, *entity.Chat, []map[string]any) (AnswerFrame, error)

// HandleChannelMessage uses the dialog owner's existing model resolution,
// retrieval and memory policy. Peer IDs never become user IDs or model inputs.
func (s *ChatSessionService) HandleChannelMessage(ctx context.Context, a core.Account, msg core.Message) (string, error) {
	return s.answerChannel(ctx, a, msg, func(ctx context.Context, d *entity.Chat, history []map[string]any) (AnswerFrame, error) {
		return s.AsyncChat(ctx, a.TenantID, d, history, nil, nil)
	})
}

func (s *ChatSessionService) answerChannel(ctx context.Context, a core.Account, msg core.Message, answer channelAnswer) (string, error) {
	if !msg.AcceptedBy(a) {
		return "", ErrInvalidChannel
	}
	sessionID := channelID(a.Key(), msg.ChatID)
	eventID := channelID(sessionID, msg.ID)
	// One API replica owns the gateway. Bound in-process lock memory, including
	// when many distinct peers send just one message. Do not hold a DB transaction
	// while the model is running.
	mutex := &s.channelLocks[sha256.Sum256([]byte(sessionID))[0]]
	mutex.Lock()
	defer mutex.Unlock()
	if err := dao.CurrentChannelAccount(ctx, dao.DB, a); err != nil {
		return "", err
	}
	dialog, err := readCompletionDialog(ctx, a.TenantID, a.DialogID)
	if err != nil {
		return "", err
	}
	if dialog.TenantID != a.TenantID {
		return "", dao.ErrChannelAccess
	}
	session := &entity.ChatSession{}
	err = authorizedChatSessionQuery(ctx, a.TenantID).Where("id=? AND dialog_id=? AND user_id=?", sessionID, a.DialogID, a.TenantID).First(session).Error
	create := errors.Is(err, gorm.ErrRecordNotFound)
	if create {
		session, err = s.createSessionForCompletion(ctx, a.DialogID, dialog, a.TenantID, true)
		if err != nil {
			return "", err
		}
		session.ID = sessionID
		title := map[string]string{"whatsapp": "WhatsApp", "telegram": "Telegram", "dingtalk": "DingTalk", "discord": "Discord", "feishu": "Feishu", "qqbot": "QQ Bot", "wecom": "WeCom", "line": "LINE"}[a.Provider]
		session.Name = &title
	} else if err != nil {
		return "", err
	}
	history, err := parseMessages(session.Message)
	if err != nil {
		return "", err
	}
	for _, m := range history {
		if m["id"] == eventID && m["role"] == "assistant" {
			return "", nil
		}
	}
	history = append(history, map[string]any{"role": "user", "content": msg.Text, "id": eventID})
	refs, err := s.initializeReference(session)
	if err != nil {
		return "", err
	}
	frame, err := answer(ctx, dialog, s.filterSystemAndLeadingAssistant(history))
	if err != nil {
		return "", err
	}
	if strings.TrimSpace(frame.Answer) == "" {
		return "", errors.New("empty channel answer")
	}
	refs[len(refs)-1] = frame.Reference
	err = dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var lock entity.ChatChannel
		if e := tx.Clauses(clause.Locking{Strength: "SHARE"}).Select("id").Where("id=? AND tenant_id=?", a.ChannelID, a.TenantID).Take(&lock).Error; e != nil {
			return e
		}
		if e := dao.CurrentChannelAccount(ctx, tx, a); e != nil {
			return e
		}
		return s.persistCompletion(ctx, tx, a.TenantID, session, history, frame.Answer, eventID, time.Now().Unix(), refs, create)
	})
	if err != nil {
		return "", err
	}
	if err = dao.CurrentChannelAccount(ctx, dao.DB, a); err != nil {
		return "", err
	}
	return frame.Answer, nil
}
