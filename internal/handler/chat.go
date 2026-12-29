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
	"fmt"
	"math"
	"net/http"
	"strconv"
	"strings"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/service"
)

// ChatHandler chat handler
type ChatHandler struct {
	audio       chatAudioModels
	searchSvc   *service.SearchService
	chunkSvc    chunkRetriever
	llm         chatLLM
	chatService *service.ChatService
	userService *service.UserService
}

// NewChatHandler create chat handler
func NewChatHandler(chatService *service.ChatService, userService *service.UserService) *ChatHandler {
	return &ChatHandler{
		chatService: chatService,
		userService: userService,
	}
}

// ListChats list chats
// @Summary List Chats
// @Description Get list of chats (dialogs) for the current user
// @Tags chat
// @Accept json
// @Produce json
// @Param keywords query string false "search keywords"
// @Param owner_ids query []string false "owner IDs"
// @Param page query int false "page number"
// @Param page_size query int false "items per page"
// @Param orderby query string false "order by field (default: create_time)"
// @Param desc query bool false "descending order (default: true)"
// @Success 200 {object} service.ListChatsResponse
// @Router /api/v1/chats [get]
func (h *ChatHandler) ListChats(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}
	userID := user.ID

	// Parse query parameters
	keywords := c.Query("keywords")

	page := 0
	if pageStr := c.Query("page"); pageStr != "" {
		if p, err := strconv.Atoi(pageStr); err == nil && p > 0 {
			page = p
		}
	}

	pageSize := 0
	if pageSizeStr := c.Query("page_size"); pageSizeStr != "" {
		if ps, err := strconv.Atoi(pageSizeStr); err == nil && ps > 0 {
			pageSize = ps
		}
	}

	orderby, desc, ok := chatOrder(c)
	if !ok {
		return
	}
	if pageSize > 0 && page > 0 && page-1 > math.MaxInt/pageSize {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid page offset")
		return
	}

	// List chats - default to valid status "1" (same as Python StatusEnum.VALID.value)
	result, err := h.chatService.ListChats(c.Request.Context(), userID, "1", keywords, page, pageSize, orderby, desc, getOwnerIDs(c))
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, result, "success")
}

// DeleteChat soft deletes a chat by ID.
func (h *ChatHandler) DeleteChat(c *gin.Context) {
	user, code, msg := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, msg)
		return
	}
	chatID := strings.TrimSpace(c.Param("chat_id"))
	if chatID == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "chat_id is required")
		return
	}
	if err := h.chatService.DeleteChat(c.Request.Context(), user.ID, chatID); err != nil {
		if err == service.ErrNoChatAuthorization {
			common.ResponseWithCodeData(c, common.CodeAuthenticationError, false, "no authorization")
			return
		}
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "Failed to delete chat")
		return
	}
	common.SuccessWithData(c, true, "success")
}

// BulkDeleteChats requires an explicit, unambiguous selection for delete_all.
func (h *ChatHandler) BulkDeleteChats(c *gin.Context) {
	user, code, msg := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, msg)
		return
	}
	if c.Request.Body == nil || c.Request.ContentLength == 0 {
		common.SuccessWithData(c, gin.H{}, "success")
		return
	}
	// Decode exact field names. "ids":null still counts as an explicit selector.
	var req service.BulkDeleteChatsRequest
	var fields map[string]json.RawMessage
	err := bindObjectJSONNullable(c, &fields, map[string]bool{"ids": true, "chat_id": true})
	for key, raw := range fields {
		if err != nil {
			break
		}
		switch key {
		case "ids":
			var ids []*string
			err = json.Unmarshal(raw, &ids)
			for _, id := range ids {
				if id == nil {
					err = fmt.Errorf("null chat id")
					break
				}
				req.IDs = append(req.IDs, *id)
			}
		case "chat_id":
			err = json.Unmarshal(raw, &req.ChatID)
		case "delete_all":
			err = json.Unmarshal(raw, &req.DeleteAll)
		default:
			err = fmt.Errorf("unknown field")
		}
	}
	if err != nil || (fields["ids"] != nil && fields["chat_id"] != nil) || (req.DeleteAll && len(fields) != 1) {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Invalid request body")
		return
	}
	if id := strings.TrimSpace(req.ChatID); id != "" {
		if err := h.chatService.DeleteChat(c.Request.Context(), user.ID, id); err != nil {
			if err == service.ErrNoChatAuthorization {
				common.ResponseWithCodeData(c, common.CodeAuthenticationError, false, "no authorization")
				return
			}
			common.ResponseWithCodeData(c, common.CodeDataError, nil, "Failed to delete chat")
			return
		}
		common.SuccessWithData(c, true, "success")
		return
	}
	result, err := h.chatService.BulkDeleteChats(c.Request.Context(), user.ID, &req)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, err.Error())
		return
	}
	message := "success"
	if messages, ok := result["errors"].([]string); ok {
		message = fmt.Sprintf("Partially deleted %d chats with %d errors", result["success_count"], len(messages))
	}
	common.SuccessWithData(c, result, message)
}

// GetChat get chat detail
// @Summary Get Chat Detail
// @Description Get detail of a chat by ID
// @Tags chat
// @Accept json
// @Produce json
// @Param chat_id path string true "chat ID"
// @Success 200 {object} service.GetChatResponse
// @Router /api/v1/chats/{chat_id} [get]
// Reference: api/apps/restful_apis/chat_api.py::get_chat
// Python implementation details:
// - Route: @manager.route("/chats/<chat_id>", methods=["GET"])
func (h *ChatHandler) GetChat(c *gin.Context) {
	// Get current user from context (same as Python current_user)
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}
	userID := user.ID

	// Get chat_id from path parameter (same as Python <chat_id>)
	chatID := c.Param("chat_id")
	if chatID == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "chat_id is required")
		return
	}

	// Get chat detail with permission check
	chat, err := h.chatService.GetChat(c.Request.Context(), userID, chatID)
	if err != nil {
		if errors.Is(err, service.ErrNoChatAuthorization) {
			common.ResponseWithCodeData(c, common.CodeAuthenticationError, false, "no authorization")
			return
		}
		// Not found error
		common.ResponseWithCodeData(c, common.CodeDataError, nil, err.Error())
		return
	}

	// Build response (same as Python _build_chat_response)
	// The service already returns GetChatResponse with DatasetIDs and KBNames
	result := map[string]interface{}{
		"id":                       chat.ID,
		"tenant_id":                chat.TenantID,
		"name":                     chat.Name,
		"description":              chat.Description,
		"icon":                     chat.Icon,
		"language":                 chat.Language,
		"llm_id":                   chat.LLMID,
		"llm_setting":              chat.LLMSetting,
		"prompt_type":              chat.PromptType,
		"prompt_config":            chat.PromptConfig,
		"meta_data_filter":         chat.MetaDataFilter,
		"similarity_threshold":     chat.SimilarityThreshold,
		"vector_similarity_weight": chat.VectorSimilarityWeight,
		"top_n":                    chat.TopN,
		"top_k":                    chat.TopK,
		"do_refer":                 chat.DoRefer,
		"rerank_id":                chat.RerankID,
		"dataset_ids":              chat.DatasetIDs,
		"kb_names":                 chat.KBNames,
		"status":                   chat.Status,
		"create_time":              chat.CreateTime,
		"create_date":              chat.CreateDate,
		"update_time":              chat.UpdateTime,
		"update_date":              chat.UpdateDate,
		"tenant_llm_id":            chat.TenantLLMID,
		"tenant_rerank_id":         chat.TenantRerankID,
	}

	// Return success response
	common.SuccessWithData(c, result, "success")
}

var chatNullableFields = map[string]bool{"name": true, "meta_data_filter": true, "dataset_ids": true, "kb_ids": true, "llm_id": true, "llm_setting": true, "prompt_config": true, "rerank_id": true, "icon": true, "language": true, "description": true}

// Create creates a chat.
// @Summary Create Chat
// @Description Create a chat, aligned with Python POST /api/v1/chats.
// @Tags chat
// @Accept json
// @Produce json
// @Param request body service.CreateChatRequest true "chat configuration"
// @Success 200 {object} map[string]interface{}
// @Router /api/v1/chats [post]
func (h *ChatHandler) Create(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	var req map[string]interface{}
	if err := bindObjectJSONNullable(c, &req, chatNullableFields); err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
		return
	}
	if req == nil {
		req = map[string]interface{}{}
	}

	result, code, err := h.chatService.Create(c.Request.Context(), user.ID, req)
	if err != nil {
		common.ErrorWithCode(c, code, err.Error())
		return
	}

	common.SuccessWithData(c, result, "success")
}

// UpdateChat updates a chat by ID using REST PUT semantics.
func (h *ChatHandler) UpdateChat(c *gin.Context) {
	h.updateChatByMethod(c, false)
}

// PatchChat updates a chat by ID using REST PATCH semantics.
func (h *ChatHandler) PatchChat(c *gin.Context) {
	h.updateChatByMethod(c, true)
}

func (h *ChatHandler) updateChatByMethod(c *gin.Context, patch bool) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	chatID := c.Param("chat_id")
	if chatID == "" {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "chat_id is required")
		return
	}

	var req map[string]interface{}
	if err := bindObjectJSONNullable(c, &req, chatNullableFields); err != nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, err.Error())
		return
	}

	var (
		result map[string]interface{}
		err    error
	)
	if patch {
		result, err = h.chatService.PatchChat(c.Request.Context(), user.ID, chatID, req)
	} else {
		result, err = h.chatService.UpdateChat(c.Request.Context(), user.ID, chatID, req)
	}
	if err != nil {
		if errors.Is(err, service.ErrNoChatAuthorization) {
			common.ResponseWithCodeData(c, common.CodeAuthenticationError, false, "no authorization")
			return
		}
		common.ResponseWithCodeData(c, common.CodeDataError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, result, "success")
}

func (h *ChatHandler) SetMindMapDependencies(search *service.SearchService, chunks chunkRetriever, llm chatLLM) {
	h.searchSvc, h.chunkSvc, h.llm = search, chunks, llm
}

func (h *ChatHandler) MindMap(c *gin.Context) {
	runMindMap(c, h.searchSvc, h.chunkSvc, h.llm, true)
}

func chatOrder(c *gin.Context) (string, bool, bool) {
	field := c.DefaultQuery("orderby", "create_time")
	switch field {
	case "create_time", "update_time", "name":
		return field, !strings.EqualFold(c.Query("desc"), "false"), true
	default:
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "invalid orderby field: "+field)
		return "", false, false
	}
}
