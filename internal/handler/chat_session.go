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
	"net/http"
	"strings"

	"multirag/internal/common"

	"github.com/gin-gonic/gin"

	"multirag/internal/service"
)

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

// SetChatSession create or update a chat session
// @Summary Set chat session
// @Description Create or update a chat session. If is_new is true, creates new chat session; otherwise updates existing one.
// @Tags chat_session
// @Accept json
// @Produce json
// @Param request body service.SetChatSessionRequest true "chat session configuration"
// @Success 200 {object} service.SetChatSessionResponse
// @Router /v1/conversation/set [post]
func (h *ChatSessionHandler) SetChatSession(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		jsonError(c, errorCode, errorMessage)
		return
	}
	userID := user.ID

	// Parse request body
	var req service.SetChatSessionRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": err.Error(),
		})
		return
	}

	// Call service to set chat session
	result, err := h.chatSessionService.SetChatSession(userID, &req)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{
			"code":    500,
			"message": err.Error(),
		})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"code":    0,
		"data":    result,
		"message": "success",
	})
}

// RemoveChatSessionsRequest remove chat sessions request
type RemoveChatSessionsRequest struct {
	ConversationIDs []string `json:"conversation_ids" binding:"required"`
}

// RemoveChatSessions remove/delete chat sessions
// @Summary Remove Chat Sessions
// @Description Remove chat sessions by their IDs. Only the owner of the chat session can perform this operation.
// @Tags chat_session
// @Accept json
// @Produce json
// @Param request body RemoveChatSessionsRequest true "chat session IDs to remove"
// @Success 200 {object} map[string]interface{}
// @Router /v1/conversation/rm [post]
func (h *ChatSessionHandler) RemoveChatSessions(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		jsonError(c, errorCode, errorMessage)
		return
	}
	userID := user.ID

	// Parse request body
	var req RemoveChatSessionsRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": err.Error(),
		})
		return
	}

	// Call service to remove chat sessions
	if err := h.chatSessionService.RemoveChatSessions(userID, req.ConversationIDs); err != nil {
		// Check if it's an authorization error
		if err.Error() == "Only owner of chat session authorized for this operation" {
			c.JSON(http.StatusForbidden, gin.H{
				"code":    403,
				"data":    false,
				"message": err.Error(),
			})
			return
		}
		c.JSON(http.StatusInternalServerError, gin.H{
			"code":    500,
			"message": err.Error(),
		})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"code":    0,
		"data":    true,
		"message": "success",
	})
}

// ListChatSessions list chat sessions for a dialog
// @Summary List Chat Sessions
// @Description Get list of chat sessions for a specific dialog
// @Tags chat_session
// @Accept json
// @Produce json
// @Param dialog_id query string true "dialog ID"
// @Success 200 {object} service.ListChatSessionsResponse
// @Router /v1/conversation/list [get]
func (h *ChatSessionHandler) ListChatSessions(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		jsonError(c, errorCode, errorMessage)
		return
	}
	userID := user.ID

	// Get dialog_id from query parameter
	dialogID := c.Param("chat_id")
	if dialogID == "" {
		dialogID = c.Query("dialog_id")
	}
	if dialogID == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": "dialog_id is required",
		})
		return
	}

	// Call service to list chat sessions
	result, err := h.chatSessionService.ListChatSessions(userID, dialogID)
	if err != nil {
		// Check if it's an authorization error
		if err.Error() == "Only owner of dialog authorized for this operation" {
			c.JSON(http.StatusForbidden, gin.H{
				"code":    403,
				"data":    false,
				"message": err.Error(),
			})
			return
		}
		c.JSON(http.StatusInternalServerError, gin.H{
			"code":    500,
			"message": err.Error(),
		})
		return
	}

	if c.Param("chat_id") != "" {
		payloads, err := result.Payloads()
		if err != nil {
			jsonError(c, common.CodeServerError, "Invalid session history")
			return
		}
		jsonResponse(c, common.CodeSuccess, payloads, "success")
		return
	}
	c.JSON(http.StatusOK, gin.H{
		"code":    0,
		"data":    result.Sessions,
		"message": "success",
	})
}

// CompletionRequest completion request
type CompletionRequest struct {
	Knowledge        *string                  `json:"knowledge"`
	Internet         any                      `json:"internet"`
	ConversationID   string                   `json:"conversation_id" binding:"required"`
	Messages         []map[string]interface{} `json:"messages" binding:"required"`
	LLMID            string                   `json:"llm_id,omitempty"`
	Stream           *bool                    `json:"stream,omitempty"`
	Thinking         *bool                    `json:"thinking,omitempty"`
	Temperature      *float64                 `json:"temperature,omitempty"`
	TopP             *float64                 `json:"top_p,omitempty"`
	FrequencyPenalty *float64                 `json:"frequency_penalty,omitempty"`
	PresencePenalty  *float64                 `json:"presence_penalty,omitempty"`
	MaxTokens        *int                     `json:"max_tokens,omitempty"`
}

// Completion chat completion
// @Summary Chat Completion
// @Description Send messages to the chat model and get a response. Supports streaming and non-streaming modes.
// @Tags chat_session
// @Accept json
// @Produce json
// @Param request body CompletionRequest true "completion request"
// @Success 200 {object} map[string]interface{}
// @Router /v1/conversation/completion [post]
func (h *ChatSessionHandler) Completion(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		jsonError(c, errorCode, errorMessage)
		return
	}
	userID := user.ID

	// Parse request body
	var req CompletionRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": err.Error(),
		})
		return
	}

	// Build chat model config
	chatModelConfig := make(map[string]interface{})
	if req.Knowledge != nil {
		chatModelConfig["knowledge"] = *req.Knowledge
	}
	if req.Internet != nil {
		chatModelConfig["internet"] = req.Internet
	}
	if req.Temperature != nil {
		chatModelConfig["temperature"] = *req.Temperature
	}
	if req.TopP != nil {
		chatModelConfig["top_p"] = *req.TopP
	}
	if req.FrequencyPenalty != nil {
		chatModelConfig["frequency_penalty"] = *req.FrequencyPenalty
	}
	if req.PresencePenalty != nil {
		chatModelConfig["presence_penalty"] = *req.PresencePenalty
	}
	if req.MaxTokens != nil {
		chatModelConfig["max_tokens"] = *req.MaxTokens
	}

	if req.Stream != nil {
		chatModelConfig["stream"] = *req.Stream
	}
	if req.Thinking != nil {
		chatModelConfig["thinking"] = *req.Thinking
	}

	// The configured system prompt is authoritative; preserve all conversation turns.
	var processedMessages []map[string]interface{}
	for _, m := range req.Messages {
		role, _ := m["role"].(string)
		if role == "system" {
			continue
		}
		processedMessages = append(processedMessages, m)
	}

	// Get last message ID if present
	var messageID string
	if len(processedMessages) > 0 {
		if id, ok := processedMessages[len(processedMessages)-1]["id"].(string); ok {
			messageID = id
		}
	}

	// Call service
	if req.Stream != nil && *req.Stream {
		// Streaming response
		disableWriteDeadlineForSSE(c)
		sender := func(data string) error {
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
		err := h.chatSessionService.CompletionStream(c.Request.Context(), userID, req.ConversationID, processedMessages, req.LLMID, chatModelConfig, messageID, sender)
		if err != nil && c.Request.Context().Err() == nil {
			if !c.Writer.Written() && (errors.Is(err, service.ErrChatSessionAccessDenied) || errors.Is(err, service.ErrDatasetAccessDenied)) {
				jsonError(c, common.CodeForbidden, "No authorization for the selected resources")
				return
			}
			data, _ := json.Marshal(gin.H{"code": common.CodeServerError, "message": "Model stream failed", "data": gin.H{"answer": "**ERROR**: Model stream failed", "reference": []interface{}{}}})
			_ = sender("data: " + string(data) + "\n\n")
		}

	} else {
		// Non-streaming response
		result, err := h.chatSessionService.Completion(c.Request.Context(), userID, req.ConversationID, processedMessages, req.LLMID, chatModelConfig, messageID)
		if err != nil {
			if errors.Is(err, service.ErrChatSessionAccessDenied) || errors.Is(err, service.ErrDatasetAccessDenied) {
				jsonError(c, common.CodeForbidden, "No authorization for the selected resources")
				return
			}
			c.JSON(http.StatusInternalServerError, gin.H{
				"code":    500,
				"message": "Model request failed",
			})
			return
		}

		c.JSON(http.StatusOK, gin.H{
			"code":    0,
			"data":    result,
			"message": "",
		})
	}
}

func (h *ChatSessionHandler) GetSession(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		jsonError(c, errorCode, errorMessage)
		return
	}

	userID := user.ID
	chatID, sessionID := c.Param("chat_id"), c.Param("session_id")

	result, code, err := h.chatSessionService.GetSession(c.Request.Context(), userID, chatID, sessionID)
	if err != nil {
		jsonError(c, code, err.Error())
		return
	}
	jsonResponse(c, common.CodeSuccess, result, "success")
}

func (h *ChatSessionHandler) UpdateSession(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		jsonError(c, errorCode, errorMessage)
		return
	}

	userID := user.ID
	chatID, sessionID := c.Param("chat_id"), c.Param("session_id")

	req := map[string]any{}
	if err := bindObjectJSONNullable(c, &req, map[string]bool{"name": true, "message": true, "messages": true, "reference": true, "id": true, "dialog_id": true, "chat_id": true, "user_id": true}); err != nil {
		if c.Request.ContentLength == 0 {
			jsonError(c, common.CodeArgumentError, "Request body cannot be empty")
			return
		}
		jsonError(c, common.CodeArgumentError, "Invalid request: "+err.Error())
		return
	}
	if len(req) == 0 {
		jsonError(c, common.CodeArgumentError, "Request body cannot be empty")
		return
	}

	result, code, err := h.chatSessionService.UpdateSession(c.Request.Context(), userID, chatID, sessionID, req)
	if err != nil {
		jsonError(c, code, err.Error())
		return
	}
	jsonResponse(c, common.CodeSuccess, result, "success")
}

func (h *ChatSessionHandler) CreateSession(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		jsonError(c, errorCode, errorMessage)
		return
	}

	userID := strings.TrimSpace(user.ID)
	if userID == "" {
		jsonError(c, common.CodeBadRequest, "user_id is required")
		return
	}

	chatID := strings.TrimSpace(c.Param("chat_id"))
	if chatID == "" {
		jsonError(c, common.CodeBadRequest, "chat_id is required")
		return
	}

	req := map[string]interface{}{}
	if c.Request.ContentLength != 0 {
		if err := bindObjectJSON(c, &req); err != nil {
			jsonError(c, common.CodeBadRequest, err.Error())
			return
		}
	}

	result, code, err := h.chatSessionService.CreateSession(c.Request.Context(), userID, chatID, req)
	if err != nil {
		if code == common.CodeAuthenticationError {
			jsonResponse(c, code, false, err.Error())
			return
		}
		if code == common.CodeServerError {
			jsonError(c, code, "Session operation failed.")
			return
		}
		jsonError(c, code, err.Error())
		return
	}

	jsonResponse(c, common.CodeSuccess, result, "success")
}

func (h *ChatSessionHandler) DeleteSessions(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		jsonError(c, errorCode, errorMessage)
		return
	}

	chatID := strings.TrimSpace(c.Param("chat_id"))
	if chatID == "" {
		jsonError(c, common.CodeBadRequest, "chat_id is required")
		return
	}

	userID := strings.TrimSpace(user.ID)
	if userID == "" {
		jsonError(c, common.CodeBadRequest, "user_id is required")
		return
	}

	req := map[string]interface{}{}
	if c.Request.ContentLength != 0 {
		if err := bindObjectJSON(c, &req); err != nil {
			jsonError(c, common.CodeBadRequest, err.Error())
			return
		}
	}

	result, message, code, err := h.chatSessionService.DeleteSessions(c.Request.Context(), userID, chatID, req)
	if err != nil {
		if code == common.CodeAuthenticationError {
			jsonResponse(c, code, false, err.Error())
			return
		}
		if code == common.CodeServerError {
			jsonError(c, code, "Session operation failed.")
			return
		}
		jsonError(c, code, err.Error())
		return
	}

	jsonResponse(c, common.CodeSuccess, result, message)
}

func (h *ChatSessionHandler) DeleteSessionMessage(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		jsonError(c, errorCode, errorMessage)
		return
	}
	userID := user.ID
	chatID, sessionID, msgID := c.Param("chat_id"), c.Param("session_id"), c.Param("msg_id")

	result, code, err := h.chatSessionService.DeleteSessionMessage(c.Request.Context(), userID, chatID, sessionID, msgID)
	if err != nil {
		if code == common.CodeAuthenticationError {
			jsonResponse(c, code, false, err.Error())
			return
		}
		jsonError(c, code, err.Error())
		return
	}
	jsonResponse(c, common.CodeSuccess, result, "success")
}

func (h *ChatSessionHandler) UpdateMessageFeedback(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		jsonError(c, errorCode, errorMessage)
		return
	}

	userID := user.ID
	chatID, sessionID, msgID := c.Param("chat_id"), c.Param("session_id"), c.Param("msg_id")

	req := map[string]interface{}{}
	if err := bindObjectJSONNullable(c, &req, map[string]bool{"feedback": true}); err != nil {
		if errors.Is(err, io.EOF) {
			jsonError(c, common.CodeArgumentError, "Request body cannot be empty")
			return
		}
		jsonError(c, common.CodeArgumentError, "Invalid request: "+err.Error())
		return
	}
	if len(req) == 0 {
		jsonError(c, common.CodeArgumentError, "Request body cannot be empty")
		return
	}

	result, code, err := h.chatSessionService.UpdateMessageFeedback(c.Request.Context(), userID, chatID, sessionID, msgID, req)
	if err != nil {
		if code == common.CodeAuthenticationError {
			jsonResponse(c, code, false, err.Error())
			return
		}
		jsonError(c, code, err.Error())
		return
	}
	jsonResponse(c, common.CodeSuccess, result, "success")
}
