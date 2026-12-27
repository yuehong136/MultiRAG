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

// Public chat SSE uses the same retrieval pipeline as ordinary conversations.
// The handshake has no message ID. A turn emits incremental text followed by
// one final reference frame, then the existing completion markers.

package service

import (
	"context"
	"encoding/json"
	"errors"
	"multirag/internal/dao"
	"net/http"
	"strings"
	"time"

	"multirag/internal/agent/runtime"
	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/utility"
)

// ChatbotSSEFrame contains only the public projection of an answer.
type ChatbotSSEFrame struct {
	Data         string
	Reference    map[string]any
	SessionID    string
	MessageID    string
	Final        bool
	StartToThink bool
	EndToThink   bool
	Err          error
}

// Payload keeps streamed and non-streamed responses on the same wire contract.
func (f ChatbotSSEFrame) Payload() map[string]any {
	if f.Reference == nil {
		f.Reference = map[string]any{}
	}
	data := map[string]any{"answer": f.Data, "reference": f.Reference, "audio_binary": nil, "id": nil, "session_id": f.SessionID}
	if f.MessageID != "" {
		data["id"] = f.MessageID
		// An omitted final flag means a legacy snapshot to the Web reader.
		// Explicit deltas preserve repeated tokens such as "go" + "go".
		data["final"] = f.Final
	}
	if f.StartToThink {
		data["start_to_think"] = true
	}
	if f.EndToThink {
		data["end_to_think"] = true
	}
	return data
}

// WriteChatbotFrame flushes each public frame. Never echo private failure details.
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
		payload = map[string]any{"code": 0, "message": "", "data": f.Payload()}
	}
	return writeSSEJSON(w, payload)
}

func writeSSEJSON(w http.ResponseWriter, payload any) error {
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

// WriteChatbotRunEvent emits a typed canvas event. Shared bots must project
// public fields before calling this writer, since workflow data is private.
func WriteChatbotRunEvent(w http.ResponseWriter, ev AgentRunEvent) error {
	if ev.Event == "done" {
		if _, err := w.Write([]byte("data:[DONE]\n\n")); err != nil {
			return err
		}
		if flusher, ok := w.(http.Flusher); ok {
			flusher.Flush()
		}
		return nil
	}
	if ev.Event == "error" || ev.Event == "cancelled" {
		message := "an internal error occurred"
		if ev.Event == "cancelled" {
			message = "Task has been canceled"
		}
		// Both chat surfaces recognize cancellation from the public error envelope.
		// Never expose the provider error or the private workflow data.
		frame := map[string]any{"event": "error", "session_id": ev.SessionID, "code": 500, "message": message, "data": false}
		if ev.SessionID != "" {
			frame["task_id"] = ev.SessionID
		}
		if ev.RunID != "" {
			frame["run_id"] = ev.RunID
		}
		return writeSSEJSON(w, frame)
	}
	if ev.Data == nil {
		ev.Data = map[string]any{}
	}
	return writeSSEJSON(w, ev)
}

// chatbotHistory retains only visible conversation text. Citation positions
// in an old answer must not be resolved against a later retrieval result.
func chatbotHistory(raw json.RawMessage) ([]map[string]any, error) {
	turns, err := parseMessages(raw)
	if err != nil {
		return nil, err
	}
	messages := make([]map[string]any, 0, len(turns)+1)
	for _, turn := range turns {
		role, _ := turn["role"].(string)
		content, _ := turn["content"].(string)
		if role == "assistant" {
			if len(messages) == 0 {
				continue
			}
			content, _ = cleanAnswerCitations(content, nil, false)
		} else if role != "user" {
			continue
		}
		if strings.TrimSpace(content) == "" {
			continue
		}
		messages = append(messages, map[string]any{"role": role, "content": content})
	}
	return messages, nil
}

type botTurn struct {
	question string
	askedAt  int64
	result   ChatbotSSEFrame
}

func (turn botTurn) appendTo(current *entity.API4Conversation) error {
	messages, err := parseMessages(current.Message)
	if err != nil {
		return err
	}
	references, err := parseReferenceList(current.Reference)
	if err != nil {
		return err
	}
	result := turn.result
	messages = append(messages,
		map[string]any{"role": "user", "content": turn.question, "id": result.MessageID, "created_at": turn.askedAt},
		map[string]any{"role": "assistant", "content": result.Data, "id": result.MessageID, "created_at": time.Now().Unix()},
	)
	if current.Message, err = json.Marshal(messages); err != nil {
		return err
	}
	reference := result.Reference
	if len(reference) == 0 {
		reference = map[string]any{"chunks": []any{}, "doc_aggs": []any{}}
	}
	current.Reference, err = json.Marshal(append(references, reference))
	return err
}

// botStream converts cumulative pipeline snapshots into deltas. Only the
// boundaries of a thought are public. A decorated final answer must never
// cause an append-only iframe to render its text a second time.
type botStream struct {
	state     ThinkStreamState
	thinking  bool
	sessionID string
	messageID string
	send      func(ChatbotSSEFrame) error
}

func (s *botStream) emit(deltas []ThinkDelta) error {
	for _, delta := range deltas {
		frame := ChatbotSSEFrame{SessionID: s.sessionID, MessageID: s.messageID}
		if delta.Kind == ThinkDeltaMarker {
			s.thinking = delta.Value == thinkOpen
			frame.StartToThink = s.thinking
			frame.EndToThink = !s.thinking
		} else if s.thinking {
			continue
		} else {
			frame.Data = delta.Value
		}
		if err := s.send(frame); err != nil {
			return err
		}
	}
	return nil
}

func (s *botStream) receive(frame AnswerFrame) error {
	return s.emit(NextThinkDelta(&s.state, frame, 0))
}

// ChatbotCompletion opens a session without generating, or runs a single
// turn. Synchronous delivery lets the pipeline stop on a failed HTTP write.
// Only the final reference frame is published after commit.
func (s *BotService) ChatbotCompletion(ctx context.Context, tenantID, dialogID string, req ChatbotCompletionRequest, send func(ChatbotSSEFrame) error) (ChatbotSSEFrame, common.ErrorCode, error) {
	var empty ChatbotSSEFrame
	dialog, err := s.chatDAO.GetBotDialog(ctx, dao.DB, tenantID, dialogID)
	if err != nil || dialog == nil || dialog.TenantID != tenantID || tenantID == "" || dialog.Status == nil || *dialog.Status != common.StatusDialogValid {
		return empty, common.CodeDataError, errors.New("No access to this chatbot.")
	}
	var docIDs []string
	if req.DocIDs != nil {
		ids := strings.Split(*req.DocIDs, ",")
		for i := range ids {
			ids[i] = strings.TrimSpace(ids[i])
		}
		docIDs, err = vectorIDs(ids)
		if err != nil {
			return empty, common.CodeArgumentError, errors.New("Invalid document filter.")
		}
	}
	if req.SessionID == "" {
		source := "dialog"
		prologue := stringFromMap(dialog.PromptConfig, "prologue")
		seed, _ := json.Marshal([]map[string]any{{"role": "assistant", "content": prologue, "created_at": time.Now().Unix()}})
		session := &entity.API4Conversation{ID: utility.GenerateUUID(), DialogID: dialogID, UserID: tenantID, Source: &source, Message: seed, Reference: json.RawMessage("[]")}
		if err = s.api4ConversationDAO.Create(ctx, dao.DB, session); err != nil {
			return empty, common.CodeServerError, errors.New("Unable to start chatbot session.")
		}
		return ChatbotSSEFrame{Data: prologue, SessionID: session.ID}, common.CodeSuccess, nil
	}
	session, err := s.api4ConversationDAO.GetBotSession(ctx, dao.DB, tenantID, dialogID, req.SessionID)
	if err != nil {
		return empty, common.CodeDataError, errors.New("Session not found.")
	}
	if strings.TrimSpace(req.Question) == "" {
		return empty, common.CodeArgumentError, errors.New("Question required.")
	}
	if s.chatSessionService == nil {
		return empty, common.CodeServerError, errors.New("Chat unavailable.")
	}
	history, err := chatbotHistory(session.Message)
	if err != nil {
		return empty, common.CodeDataError, errors.New("Invalid session history.")
	}
	messageID := utility.GenerateUUID()
	question := map[string]any{"role": "user", "content": req.Question, "id": messageID}
	if docIDs != nil {
		question["doc_ids"] = docIDs
	}
	turn := botTurn{question: req.Question, askedAt: time.Now().Unix(), result: ChatbotSSEFrame{
		SessionID: session.ID, MessageID: messageID, Final: true,
	}}
	config := map[string]any{"quote": req.Quote}
	if req.Internet != nil {
		config["internet"] = *req.Internet
	}
	if req.Reasoning != nil {
		config["reasoning"] = req.Reasoning
	}
	var stream func(AnswerFrame) error
	visible := botStream{sessionID: session.ID, messageID: turn.result.MessageID, send: send}
	if req.Stream && send != nil {
		stream = visible.receive
	}
	result, err := s.chatSessionService.AsyncChat(ctx, tenantID, dialog, append(history, question), config, stream)
	if err == nil && stream != nil && ctx.Err() == nil {
		err = visible.emit(FlushRemaining(&visible.state))
	}
	if err != nil || ctx.Err() != nil || strings.TrimSpace(result.Answer) == "" {
		return empty, common.CodeServerError, errors.New("Chatbot request failed.")
	}
	turn.result.Data = result.Answer
	turn.result.Reference = result.Reference
	if visible.state.answer != "" {
		turn.result.Data = visible.state.answer
	}
	if err = s.api4ConversationDAO.AppendBotTurn(ctx, dao.DB, tenantID, dialogID, session.ID, turn.appendTo); err != nil {
		return empty, common.CodeServerError, errors.New("Unable to save chatbot turn.")
	}
	if visible.state.answer != "" {
		turn.result.Data = ""
	}
	return turn.result, common.CodeSuccess, nil
}
