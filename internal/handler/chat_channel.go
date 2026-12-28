// Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package handler

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"strconv"
	"strings"

	"github.com/gin-gonic/gin"
	"github.com/gin-gonic/gin/binding"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/service"
)

type ChatChannelService interface {
	ChannelStatus(ctx context.Context, actor, id string, pairGeneration int) (map[string]any, common.ErrorCode, error)
	CreateChatChannel(ctx context.Context, tenantID, name, channelType string, config entity.JSONMap, chatID *string) (*entity.ChatChannel, error)
	List(ctx context.Context, tenantID string) ([]*entity.ChatChannelListResponse, error)
	GetChatChannel(ctx context.Context, userID, channelID string) (*entity.ChatChannel, common.ErrorCode, error)
	UpdateChatChannel(ctx context.Context, userID, channelID string, req map[string]interface{}) (*entity.ChatChannel, common.ErrorCode, error)
	DeleteChatChannel(ctx context.Context, userID, channelID string) (bool, common.ErrorCode, error)
}

type ChatChannelHandler struct {
	chatChannelService ChatChannelService
}

func NewChatChannelHandler(chatChannelService ChatChannelService) *ChatChannelHandler {
	return &ChatChannelHandler{chatChannelService: chatChannelService}
}

// NewChatChannel constructs a handler backed by the database service.
func NewChatChannel() *ChatChannelHandler {
	return NewChatChannelHandler(service.NewChatChannelService())
}

type CreateChatChannelRequest struct {
	Name    string         `json:"name" binding:"required"`
	Channel string         `json:"channel" binding:"required"`
	Config  entity.JSONMap `json:"config" binding:"required"`
	ChatID  *string        `json:"chat_id"`
}

// CreateChatChannel handles POST /chat-channels.
func (h *ChatChannelHandler) CreateChatChannel(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}
	if user == nil || strings.TrimSpace(user.ID) == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "user_id is required")
		return
	}

	var req CreateChatChannelRequest
	decoder := json.NewDecoder(c.Request.Body)
	decoder.DisallowUnknownFields()
	if decoder.Decode(&req) != nil || decoder.Decode(new(any)) != io.EOF || binding.Validator.ValidateStruct(&req) != nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "Invalid chat channel request.")
		return
	}

	row, err := h.chatChannelService.CreateChatChannel(c.Request.Context(),
		user.ID,
		req.Name,
		req.Channel,
		req.Config,
		req.ChatID,
	)
	if err != nil {
		code := common.CodeServerError
		switch {
		case errors.Is(err, dao.ErrChannelAccess):
			code = common.CodeAuthenticationError
		case errors.Is(err, dao.ErrChannelConfig), errors.Is(err, service.ErrInvalidChannel):
			code = common.CodeDataError
		}
		writeChatChannelError(c, code, chatChannelErrMsg(code, err))
		return
	}
	common.SuccessWithData(c, row, "success")
}

// ListChatChannel handles GET /chat-channels.
func (h *ChatChannelHandler) ListChatChannel(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}
	if user == nil || strings.TrimSpace(user.ID) == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "user_id is required")
		return
	}

	rows, err := h.chatChannelService.List(c.Request.Context(), user.ID)
	if err != nil {
		if errors.Is(err, dao.ErrChannelAccess) {
			writeChatChannelError(c, common.CodeAuthenticationError, dao.ErrChannelAccess.Error())
			return
		}
		common.ResponseWithCodeData(c, common.CodeServerError, nil, common.CodeServerError.Message())
		return
	}
	common.SuccessWithData(c, rows, "success")
}

// GetChatChannel handles GET /chat-channels/:channel_id.
func (h *ChatChannelHandler) GetChatChannel(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}
	if user == nil || strings.TrimSpace(user.ID) == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "user_id is required")
		return
	}

	userID := user.ID

	channelID := strings.TrimSpace(c.Param("channel_id"))
	if channelID == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "channel_id is required")
		return
	}

	channel, code, err := h.chatChannelService.GetChatChannel(c.Request.Context(), userID, channelID)
	if code != common.CodeSuccess || err != nil {
		writeChatChannelError(c, code, chatChannelErrMsg(code, err))
		return
	}

	common.SuccessWithData(c, channel, "success")
}

// UpdateChatChannel handles PATCH /chat-channels/:channel_id.
func (h *ChatChannelHandler) UpdateChatChannel(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}
	if user == nil || strings.TrimSpace(user.ID) == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "user_id is required")
		return
	}

	userID := user.ID

	channelID := strings.TrimSpace(c.Param("channel_id"))
	if channelID == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "channel_id is required")
		return
	}

	var request map[string]interface{}
	decoder := json.NewDecoder(c.Request.Body)
	if decoder.Decode(&request) != nil || decoder.Decode(new(any)) != io.EOF {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "Invalid chat channel request.")
		return
	}

	result, code, err := h.chatChannelService.UpdateChatChannel(c.Request.Context(), userID, channelID, unwrapChatChannelPayload(request))
	if code != common.CodeSuccess || err != nil {
		writeChatChannelError(c, code, chatChannelErrMsg(code, err))
		return
	}

	common.SuccessWithData(c, result, "success")
}

// DeleteChatChannel handles DELETE /chat-channels/:channel_id.
func (h *ChatChannelHandler) DeleteChatChannel(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}
	if user == nil || strings.TrimSpace(user.ID) == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "user_id is required")
		return
	}

	userID := user.ID

	channelID := strings.TrimSpace(c.Param("channel_id"))
	if channelID == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "channel_id is required")
		return
	}

	result, code, err := h.chatChannelService.DeleteChatChannel(c.Request.Context(), userID, channelID)
	if code != common.CodeSuccess || err != nil {
		writeChatChannelError(c, code, chatChannelErrMsg(code, err))
		return
	}

	common.SuccessWithData(c, result, "success")
}

func unwrapChatChannelPayload(payload map[string]interface{}) map[string]interface{} {
	if data, ok := payload["data"].(map[string]interface{}); ok && len(payload) == 1 {
		return data
	}
	return payload
}

func writeChatChannelError(c *gin.Context, code common.ErrorCode, message string) {
	if code == common.CodeAuthenticationError && message == "no authorization" {
		common.ResponseWithCodeData(c, code, false, message)
		return
	}
	common.ResponseWithCodeData(c, code, nil, message)
}

func chatChannelErrMsg(code common.ErrorCode, err error) string {
	if code == common.CodeAuthenticationError {
		return dao.ErrChannelAccess.Error()
	}
	// Never return a driver error, raw JSON field or provider credential.
	if errors.Is(err, dao.ErrChannelConfig) || errors.Is(err, service.ErrInvalidChannel) {
		return err.Error()
	}
	return code.Message()
}

func (h *ChatChannelHandler) GetChatChannelRuntime(c *gin.Context) {
	h.channelStatus(c, false)
}

func (h *ChatChannelHandler) GetPairing(c *gin.Context) {
	h.channelStatus(c, true)
}

func (h *ChatChannelHandler) channelStatus(c *gin.Context, pair bool) {
	c.Header("Cache-Control", "private, no-store")
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ErrorWithCode(c, code, message)
		return
	}
	if user == nil || user.ID == "" {
		writeChatChannelError(c, common.CodeAuthenticationError, dao.ErrChannelAccess.Error())
		return
	}
	id := strings.TrimSpace(c.Param("channel_id"))
	if id == "" {
		writeChatChannelError(c, common.CodeArgumentError, "channel_id is required")
		return
	}
	generation := 0
	if pair {
		query := c.Request.URL.Query()
		n, err := strconv.Atoi(query.Get("generation"))
		if err != nil || n <= 0 || len(query["generation"]) != 1 || len(query["binding_id"]) != 1 || query.Get("binding_id") != id {
			writeChatChannelError(c, common.CodeDataError, service.ErrInvalidChannel.Error())
			return
		}
		generation = n
	}
	data, code, err := h.chatChannelService.ChannelStatus(c.Request.Context(), user.ID, id, generation)
	if err != nil || code != common.CodeSuccess {
		writeChatChannelError(c, code, chatChannelErrMsg(code, err))
		return
	}
	common.SuccessWithData(c, data, "success")
}
