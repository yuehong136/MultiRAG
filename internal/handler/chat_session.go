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

package handler

import (
	"encoding/json"
	"errors"
	"io"
	"math"
	"multirag/internal/dao"
	"strconv"
	"strings"

	"multirag/internal/common"

	"github.com/gin-gonic/gin"

	"multirag/internal/service"
)

const malformedSessionBody = "Malformed JSON syntax: Missing commas/brackets or invalid encoding"

// ChatSessionHandler chat session (conversation) handler
type ChatSessionHandler struct {
	chatSessionService *service.ChatSessionService
	userService        *service.UserService
}

// NewChatSessionHandler create chat session handler
func NewChatSessionHandler(chatSessionService *service.ChatSessionService, userService *service.UserService) *ChatSessionHandler {
	return &ChatSessionHandler{
		chatSessionService: chatSessionService,
		userService:        userService,
	}
}

// ListChatSessions list chat sessions for a dialog
// @Summary List Chat Sessions
// @Description Get list of chat sessions for a specific dialog
// @Tags chat_session
// @Accept json
// @Produce json
// @Param chat_id path string true "dialog ID"
// @Success 200 {object} service.ListChatSessionsResponse
// @Router /api/v1/chats/{chat_id}/sessions [get]
func (h *ChatSessionHandler) ListChatSessions(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}
	userID := user.ID

	dialogID := c.Param("chat_id")
	order, desc, ok := chatOrder(c)
	if !ok {
		return
	}
	page, err := strconv.Atoi(c.Query("page"))
	if err != nil || page < 1 {
		page = 1
	}
	size, err := strconv.Atoi(c.Query("page_size"))
	if err != nil {
		size = 30
	}
	if size > 0 && page-1 > math.MaxInt/size {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid page offset")
		return
	}
	filter := dao.ChatSessionFilter{ID: c.Query("id"), Name: c.Query("name"), OrderBy: order, Desc: desc, Page: page, PageSize: size}
	result, err := h.chatSessionService.ListChatSessions(c.Request.Context(), userID, dialogID, filter)
	if err != nil {
		if errors.Is(err, service.ErrChatSessionAccessDenied) {
			common.ResponseWithCodeData(c, common.CodeAuthenticationError, false, "No authorization.")
			return
		}
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "Failed to list sessions.")
		return
	}

	payloads, err := result.Payloads()
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "Invalid session history")
		return
	}
	common.SuccessWithData(c, payloads, "success")
}

type ChatCompletionsRequest struct {
	Reasoning         json.RawMessage `json:"reasoning,omitempty"`
	Quote             *bool           `json:"quote,omitempty"`
	AudioOutput       *string         `json:"audio_output,omitempty"`
	FilterCondition   string          `json:"filter_condition,omitempty"`
	Knowledge         *string         `json:"knowledge,omitempty"`
	Thinking          *bool           `json:"thinking,omitempty"`
	Internet          any             `json:"internet,omitempty"`
	MetadataCondition map[string]any  `json:"metadata_condition,omitempty"`

	ChatID                 string                   `json:"chat_id,omitempty"`
	SessionID              string                   `json:"session_id,omitempty"`
	ConversationID         string                   `json:"conversation_id,omitempty"`
	Messages               []map[string]interface{} `json:"messages,omitempty"`
	Question               string                   `json:"question,omitempty"`
	Files                  []interface{}            `json:"files,omitempty"`
	LLMID                  string                   `json:"llm_id,omitempty"`
	StoreHistoryMessages   *bool                    `json:"store_history_messages,omitempty"`
	PassAllHistoryMessages *bool                    `json:"pass_all_history_messages,omitempty"`
	PassAllHistory         *bool                    `json:"pass_all_history,omitempty"`
	Legacy                 bool                     `json:"legacy,omitempty"`
	Stream                 *bool                    `json:"stream"`
	Temperature            *float64                 `json:"temperature,omitempty"`
	TopP                   *float64                 `json:"top_p,omitempty"`
	FrequencyPenalty       *float64                 `json:"frequency_penalty,omitempty"`
	PresencePenalty        *float64                 `json:"presence_penalty,omitempty"`
	MaxTokens              *int                     `json:"max_tokens,omitempty"`
}

// retrievalConfig validates per-turn options before any session can be created.
func (r *ChatCompletionsRequest) retrievalConfig() (map[string]any, error) {
	config := map[string]any{}
	// The Web client sends an empty placeholder. Real filters use metadata_condition.
	if r.FilterCondition != "" {
		return nil, errors.New("use metadata_condition for filters")
	}
	if r.Quote != nil {
		config["quote"] = *r.Quote
	}
	if r.AudioOutput != nil {
		if *r.AudioOutput != "none" && *r.AudioOutput != "configured" {
			return nil, errors.New("invalid audio_output")
		}
		config["audio_output"] = *r.AudioOutput
	}
	switch string(r.Reasoning) {
	case "", "null", "false":
		// Legacy false leaves the chat's own switch in control.
	case "true":
		config["reasoning"] = true
	default:
		var depth int
		if err := json.Unmarshal(r.Reasoning, &depth); err != nil || depth < 0 || depth > 4 {
			return nil, errors.New("reasoning must be a boolean or an integer from 0 to 4")
		}
		config["reasoning"] = depth
	}
	return config, nil
}

// ChatCompletions handles POST /api/v1/chat/completions.
func (h *ChatSessionHandler) ChatCompletions(c *gin.Context) {
	user, code, msg := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, msg)
		return
	}
	if user == nil || !validActor(user.ID) {
		common.ResponseWithCodeData(c, common.CodeUnauthorized, nil, "User not found")
		return
	}
	var req ChatCompletionsRequest
	if err := bindObjectJSONNullable(c, &req, map[string]bool{"reasoning": true, "internet": true, "session_id": true, "conversation_id": true, "chat_id": true, "llm_id": true, "temperature": true, "top_p": true, "max_tokens": true, "frequency_penalty": true, "presence_penalty": true}); err != nil || req.SessionID != "" && req.ConversationID != "" && req.SessionID != req.ConversationID {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid completion request")
		return
	}
	if req.SessionID == "" {
		req.SessionID = req.ConversationID
	}
	config, err := req.retrievalConfig()
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
		return
	}
	if req.Knowledge != nil {
		config["knowledge"] = *req.Knowledge
	}
	if req.Internet != nil {
		config["internet"] = req.Internet
	}
	if req.Thinking != nil {
		config["thinking"] = *req.Thinking
	}
	if req.MetadataCondition != nil {
		config["metadata_condition"] = req.MetadataCondition
	}
	for key, value := range map[string]*float64{"temperature": req.Temperature, "top_p": req.TopP, "frequency_penalty": req.FrequencyPenalty, "presence_penalty": req.PresencePenalty} {
		if value == nil {
			continue
		}
		if *value < -2 || *value > 2 || (key == "temperature" && *value < 0) || (key == "top_p" && (*value < 0 || *value > 1)) {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid generation settings")
			return
		}
		config[key] = *value
	}
	if req.MaxTokens != nil {
		if *req.MaxTokens < 0 {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid token limit")
			return
		}
		config["max_tokens"] = *req.MaxTokens
	}
	passAll := req.PassAllHistory != nil && *req.PassAllHistory
	if req.PassAllHistoryMessages != nil {
		passAll = *req.PassAllHistoryMessages
	}
	storeHistory := req.StoreHistoryMessages == nil || *req.StoreHistoryMessages
	if !storeHistory && (!passAll || req.SessionID != "") {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Temporary chats require full history and no session ID.")
		return
	}
	var sender func(string) error
	config["stream"] = req.Stream == nil || *req.Stream
	if req.Stream == nil || *req.Stream {
		disableWriteDeadlineForSSE(c)
		sender = func(data string) error {
			if err := c.Request.Context().Err(); err != nil {
				return err
			}
			c.Header("Content-Type", "text/event-stream")
			c.Header("Cache-Control", "no-cache")
			c.Header("X-Accel-Buffering", "no")
			if _, err := io.WriteString(c.Writer, data); err != nil {
				return err
			}
			c.Writer.Flush()
			return c.Request.Context().Err()
		}
	}
	result, err := h.chatSessionService.ChatCompletions(c.Request.Context(), user.ID, req.ChatID, req.SessionID, req.Messages, req.Question, req.Files, req.LLMID, config, passAll, storeHistory, req.Legacy, sender)
	if err != nil {
		if c.Request.Context().Err() != nil {
			return
		}
		if !c.Writer.Written() {
			switch {
			case errors.Is(err, service.ErrCompletionChatRequired), errors.Is(err, service.ErrCompletionSessionMissing):
				common.ResponseWithCodeData(c, common.CodeDataError, nil, err.Error())
				return
			case errors.Is(err, service.ErrChatSessionAccessDenied):
				common.ResponseWithCodeData(c, common.CodeAuthenticationError, false, "No authorization.")
				return
			case errors.Is(err, service.ErrDatasetAccessDenied), errors.Is(err, service.ErrAgentFileUnavailable):
				common.ResponseWithCodeData(c, common.CodeForbidden, nil, "No authorization for the selected resources")
				return
			case errors.Is(err, service.ErrRetrievalArgument), errors.Is(err, service.ErrSearchbotArgument):
				common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid completion request")
				return
			}
		}
		if sender != nil {
			_ = sender("data: {\"code\":500,\"message\":\"Model stream failed\",\"data\":{\"answer\":\"**ERROR**: Model stream failed\",\"reference\":[]}}\n\n")
		} else {
			common.ResponseWithCodeData(c, common.CodeServerError, nil, "Model request failed")
		}
		return
	}
	if sender == nil {
		common.SuccessWithData(c, result, "")
	}
}
func (h *ChatSessionHandler) GetSession(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	userID := user.ID
	chatID, sessionID := c.Param("chat_id"), c.Param("session_id")

	result, code, err := h.chatSessionService.GetSession(c.Request.Context(), userID, chatID, sessionID)
	if err != nil {
		common.ErrorWithCode(c, code, err.Error())
		return
	}
	common.SuccessWithData(c, result, "success")
}

func (h *ChatSessionHandler) UpdateSession(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	userID := user.ID
	chatID, sessionID := c.Param("chat_id"), c.Param("session_id")

	req := map[string]any{}
	if err := bindJSONObject(c, &req, map[string]bool{"name": true, "message": true, "messages": true, "reference": true, "id": true, "dialog_id": true, "chat_id": true, "user_id": true}, true); err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, malformedSessionBody)
		return
	}

	result, code, err := h.chatSessionService.UpdateSession(c.Request.Context(), userID, chatID, sessionID, req)
	if err != nil {
		common.ErrorWithCode(c, code, err.Error())
		return
	}
	common.SuccessWithData(c, result, "success")
}

func (h *ChatSessionHandler) CreateSession(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	userID := strings.TrimSpace(user.ID)
	if userID == "" {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "user_id is required")
		return
	}

	chatID := strings.TrimSpace(c.Param("chat_id"))
	if chatID == "" {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "chat_id is required")
		return
	}

	req := map[string]interface{}{}
	if err := bindJSONObject(c, &req, nil, true); err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, malformedSessionBody)
		return
	}

	result, code, err := h.chatSessionService.CreateSession(c.Request.Context(), userID, chatID, req)
	if err != nil {
		if code == common.CodeAuthenticationError {
			common.ResponseWithCodeData(c, code, false, err.Error())
			return
		}
		if code == common.CodeServerError {
			common.ResponseWithCodeData(c, code, nil, "Session operation failed.")
			return
		}
		common.ErrorWithCode(c, code, err.Error())
		return
	}

	common.SuccessWithData(c, result, "success")
}

func (h *ChatSessionHandler) DeleteSessions(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	chatID := strings.TrimSpace(c.Param("chat_id"))
	if chatID == "" {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "chat_id is required")
		return
	}

	userID := strings.TrimSpace(user.ID)
	if userID == "" {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "user_id is required")
		return
	}

	req := map[string]interface{}{}
	if err := bindJSONObject(c, &req, nil, true); err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, malformedSessionBody)
		return
	}

	result, message, code, err := h.chatSessionService.DeleteSessions(c.Request.Context(), userID, chatID, req)
	if err != nil {
		if code == common.CodeAuthenticationError {
			common.ResponseWithCodeData(c, code, false, err.Error())
			return
		}
		if code == common.CodeServerError {
			common.ResponseWithCodeData(c, code, nil, "Session operation failed.")
			return
		}
		common.ErrorWithCode(c, code, err.Error())
		return
	}

	common.SuccessWithData(c, result, message)
}

func (h *ChatSessionHandler) DeleteSessionMessage(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}
	userID := user.ID
	chatID, sessionID, msgID := c.Param("chat_id"), c.Param("session_id"), c.Param("msg_id")

	result, code, err := h.chatSessionService.DeleteSessionMessage(c.Request.Context(), userID, chatID, sessionID, msgID)
	if err != nil {
		if code == common.CodeAuthenticationError {
			common.ResponseWithCodeData(c, code, false, err.Error())
			return
		}
		common.ErrorWithCode(c, code, err.Error())
		return
	}
	common.SuccessWithData(c, result, "success")
}

func (h *ChatSessionHandler) UpdateMessageFeedback(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	userID := user.ID
	chatID, sessionID, msgID := c.Param("chat_id"), c.Param("session_id"), c.Param("msg_id")

	req := map[string]interface{}{}
	if err := bindObjectJSONNullable(c, &req, map[string]bool{"feedback": true}); err != nil {
		if errors.Is(err, io.EOF) {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "request body cannot be empty")
			return
		}
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid request: "+err.Error())
		return
	}
	if len(req) == 0 {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "request body cannot be empty")
		return
	}

	result, code, err := h.chatSessionService.UpdateMessageFeedback(c.Request.Context(), userID, chatID, sessionID, msgID, req)
	if err != nil {
		if code == common.CodeAuthenticationError {
			common.ResponseWithCodeData(c, code, false, err.Error())
			return
		}
		common.ErrorWithCode(c, code, err.Error())
		return
	}
	common.SuccessWithData(c, result, "success")
}
