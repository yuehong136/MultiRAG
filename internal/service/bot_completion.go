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

// bot_completion.go is the SSE envelope writer + ChatbotCompletion
// service path for /api/v1/chatbots/<dialog_id>/completions. The wire
// shape is dictated by the existing python
// `api/db/services/conversation_service.py::async_iframe_completion`
// — JS widgets reading the iframe SDK expect this exact envelope, so
// any change to the frame keys is a wire-contract change.
//
// Frame shape (one JSON object per `data:` line):
//
//	{"code":0,"message":"","data":{"answer":"...","reference":{...},
//	 "audio_binary":null,"id":"...","session_id":"..."}, ...}
//
// The final completion marker is `data: {"code":0,"message":"",
// "data":true}` followed by the OpenAI-style `data: [DONE]` line
// that the existing Go SSE writers emit on the production
// /agents/chat/completions path.

package service

import (
	"context"
	"encoding/json"
	"errors"
	"multirag/internal/agent/runtime"
	"net/http"
	"strings"
	"time"

	"multirag/internal/common"
	"multirag/internal/entity"
	modelModule "multirag/internal/entity/models"
)

// ChatbotSSEFrame is one envelope pushed to the SSE writer by the
// chatbot completion path. Err takes precedence over Data and is
// rendered as a python-style {code:500, message:str(e),
// data:{answer:"**ERROR**..."}} frame.
type ChatbotSSEFrame struct {
	Event     string
	MessageID string
	Data      string         `json:"-"`
	Reference map[string]any `json:"-"`
	SessionID string         `json:"-"`
	Done      bool           `json:"-"`
	Err       error          `json:"-"`
}

// WriteChatbotFrame emits one python-style SSE frame and flushes the
// underlying http.ResponseWriter. The frame is `data: <json>\n\n`
// and is byte-equivalent to the python side so the iframe SDK and
// existing JS widgets keep working.
//
// Error frames sanitize the message — internal errors (gorm stack
// frames, SQL details, storage paths) MUST NOT be echoed to the
// client. The caller is expected to log the real error via
// common.Error / zap before publishing the frame; only a generic
// placeholder is rendered here. Mirrors the python
// `api/db/services/conversation_service.py` error frame shape.
func WriteChatbotFrame(w http.ResponseWriter, f ChatbotSSEFrame) error {
	var payload map[string]any
	if f.Err != nil {
		const clientErrMsg = "an internal error occurred"
		payload = map[string]any{
			"code":    500,
			"message": clientErrMsg,
			"data": map[string]any{
				"answer":    clientErrMsg,
				"reference": map[string]any{},
			},
		}
	} else {
		payload = map[string]any{
			"code":    0,
			"message": "",
			"data": map[string]any{
				"answer":       f.Data,
				"reference":    f.Reference,
				"audio_binary": nil,
				"id":           nil,
				"session_id":   f.SessionID,
			},
		}
	}
	if f.Err == nil && f.Event != "" {
		data := payload["data"].(map[string]any)
		data["event"] = f.Event
		data["message_id"] = f.MessageID
	}
	b, err := runtime.SafeJSONMarshal(payload)
	if err != nil {
		return err
	}
	if _, err := w.Write([]byte("data: ")); err != nil {
		return err
	}
	if _, err := w.Write(b); err != nil {
		return err
	}
	if _, err := w.Write([]byte("\n\n")); err != nil {
		return err
	}
	if flusher, ok := w.(http.Flusher); ok {
		flusher.Flush()
	}
	return nil
}

// WriteDoneFrame emits the python completion marker
// `data: {"code":0,"message":"","data":true}\n\n` followed by the
// OpenAI-style `data: [DONE]\n\n` terminator. Used by both bot
// completion paths.
func WriteDoneFrame(w http.ResponseWriter) error {
	if _, err := w.Write([]byte(`data: {"code":0,"message":"","data":true}` + "\n\n")); err != nil {
		return err
	}
	if _, err := w.Write([]byte("data: [DONE]\n\n")); err != nil {
		return err
	}
	if flusher, ok := w.(http.Flusher); ok {
		flusher.Flush()
	}
	return nil
}

// WriteChatbotRunEvent exposes the event type and visible answer, never raw workflow data.
func WriteChatbotRunEvent(w http.ResponseWriter, ev AgentRunEvent) error {
	switch ev.Event {
	case "message":
		content, _ := ev.Data["content"].(string)
		return WriteAgentbotFrame(w, ChatbotSSEFrame{Event: ev.Event, MessageID: ev.MessageID, Data: content, Reference: map[string]any{}, SessionID: ev.SessionID})
	case "workflow_finished", "done":
		if err := WriteAgentbotFrame(w, ChatbotSSEFrame{Event: "workflow_finished", MessageID: ev.MessageID, SessionID: ev.SessionID, Reference: map[string]any{}}); err != nil {
			return err
		}
		return WriteDoneFrame(w)
	case "error", "cancelled":
		return WriteAgentbotFrame(w, ChatbotSSEFrame{Err: errors.New("Agent request failed.")})
	}
	return nil
}

// AgentbotSSEFrame mirrors ChatbotSSEFrame for the agentbot
// completion path. The envelope shape is the same; the only
// difference is that the LLM call goes through the canvas runner
// (AgentService.RunAgent) instead of the legacy dialog async_chat.
type AgentbotSSEFrame = ChatbotSSEFrame

// WriteAgentbotFrame is an alias for WriteChatbotFrame — both bot
// completion paths emit the same python wire shape.
func WriteAgentbotFrame(w http.ResponseWriter, f ChatbotSSEFrame) error {
	return WriteChatbotFrame(w, f)
}

// ChatbotCompletion streams an SSE response for
// /api/v1/chatbots/<dialog_id>/completions.
//
// Only terminal success may append a turn to the bound session.
func (s *BotService) ChatbotCompletion(ctx context.Context, tenantID, dialogID string, req ChatbotCompletionRequest) (<-chan ChatbotSSEFrame, common.ErrorCode, error) {
	dialog, err := s.chatDAO.GetBotDialog(ctx, tenantID, dialogID)
	if err != nil || dialog == nil || dialog.TenantID != tenantID || tenantID == "" || dialog.Status == nil || *dialog.Status != common.StatusDialogValid {
		return nil, common.CodeDataError, errors.New("No access to this chatbot.")
	}
	var session *entity.API4Conversation
	if req.SessionID != "" {
		session, err = s.api4ConversationDAO.GetBotSession(ctx, tenantID, dialogID, req.SessionID)
		if err != nil {
			return nil, common.CodeDataError, errors.New("Session not found.")
		}
		if strings.TrimSpace(req.Question) == "" {
			return nil, common.CodeArgumentError, errors.New("Question required.")
		}
	} else {
		source := "dialog"
		seed, _ := json.Marshal([]map[string]any{{"role": "assistant", "content": stringFromMap(dialog.PromptConfig, "prologue"), "created_at": time.Now().Unix()}})
		session = &entity.API4Conversation{ID: common.GenerateUUID(), DialogID: dialogID, UserID: tenantID, Source: &source, Message: seed, Reference: json.RawMessage("[]")}
	}
	out := make(chan ChatbotSSEFrame, 4)
	if req.SessionID == "" && strings.TrimSpace(req.Question) == "" {
		if err = s.api4ConversationDAO.Create(ctx, session); err != nil {
			return nil, common.CodeServerError, errors.New("Unable to start chatbot session.")
		}
		out <- ChatbotSSEFrame{Data: stringFromMap(dialog.PromptConfig, "prologue"), Reference: map[string]any{}, SessionID: session.ID}
		out <- ChatbotSSEFrame{Done: true}
		close(out)
		return out, common.CodeSuccess, nil
	}
	if s.chatSessionService == nil {
		return nil, common.CodeServerError, errors.New("Chat unavailable.")
	}
	turns, err := parseMessages(session.Message)
	if err != nil {
		return nil, common.CodeDataError, errors.New("Invalid session history.")
	}
	history := append([]map[string]any(nil), turns...)
	history = append(history, map[string]any{"role": "user", "content": req.Question, "created_at": time.Now().Unix()})
	go func() {
		defer close(out)
		send := func(f ChatbotSSEFrame) error {
			select {
			case out <- f:
				return nil
			case <-ctx.Done():
				return ctx.Err()
			}
		}
		// The pipeline owns model binding, retrieval, citation and private reasoning.
		// Only the visible answer is projected to bot clients.
		config := map[string]any{"quote": req.Quote}
		if req.Internet != nil {
			config["internet"] = *req.Internet
		}
		var stream func(AnswerFrame) error
		lastVisible := ""
		if req.Stream {
			stream = func(frame AnswerFrame) error {
				if frame.Answer == "" || frame.Answer == lastVisible {
					return nil
				}
				lastVisible = frame.Answer
				return send(ChatbotSSEFrame{Data: frame.Answer, Reference: map[string]any{}, SessionID: session.ID})
			}
		}
		result, err := s.chatSessionService.AsyncChat(ctx, tenantID, dialog, history, config, stream)
		if err == nil && ctx.Err() == nil {

			turns = append(turns, history[len(history)-1], map[string]any{"role": "assistant", "content": result.Answer, "created_at": time.Now().Unix()})
			session.Message, err = json.Marshal(turns)
			if err == nil {
				if req.SessionID == "" {
					err = s.api4ConversationDAO.Create(ctx, session)
				} else {
					err = s.api4ConversationDAO.Update(ctx, session)
				}
			}
		}
		if err != nil || ctx.Err() != nil {
			_ = send(ChatbotSSEFrame{Err: errors.New("Chatbot request failed.")})
			return
		}
		if (lastVisible != "" && lastVisible == result.Answer) || send(ChatbotSSEFrame{Data: result.Answer, Reference: map[string]any{}, SessionID: session.ID}) == nil {
			_ = send(ChatbotSSEFrame{Done: true})
		}
	}()
	return out, common.CodeSuccess, nil
}

// historyToMessages reads the session.Message JSON array of
// {role, content, ...} dicts and projects it onto modelModule.Message
// for the LLM driver. Tolerates an empty / malformed Message column
// by returning an empty slice — the caller appends the new user turn
// so the LLM still receives the current prompt.
func historyToMessages(raw json.RawMessage) []modelModule.Message {
	if len(raw) == 0 {
		return nil
	}
	var turns []map[string]any
	if err := json.Unmarshal(raw, &turns); err != nil {
		return nil
	}
	out := make([]modelModule.Message, 0, len(turns))
	for _, t := range turns {
		role, _ := t["role"].(string)
		content, _ := t["content"].(string)
		if role == "" || content == "" {
			continue
		}
		out = append(out, modelModule.Message{Role: role, Content: content})
	}
	return out
}

// historyFromMessages is the inverse projection — used to write the
// updated turn list back to the api_4_conversation.Message column.
func historyFromMessages(msgs []modelModule.Message) []map[string]any {
	out := make([]map[string]any, 0, len(msgs))
	now := time.Now().Unix()
	for i, m := range msgs {
		out = append(out, map[string]any{
			"role":       m.Role,
			"content":    m.Content,
			"created_at": now + int64(i), // preserve order, monotonic
		})
	}
	return out
}
