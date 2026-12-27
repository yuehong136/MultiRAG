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

// Package handler contains all HTTP request handlers
// This file implements Memory-related API endpoint handlers
// Each method corresponds to an API endpoint in the Python memory_api.py
package handler

import (
	"encoding/json"
	"errors"
	"math"
	"slices"
	"strconv"
	"strings"
	"time"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/service"
)

// MemoryHandler handles Memory-related HTTP requests
// Responsible for processing all Memory-related HTTP requests
// Each method corresponds to an API endpoint, implementing the same logic as Python memory_api.py
type MemoryHandler struct {
	memoryService *service.MemoryService // Reference to Memory business service layer
}

// NewMemoryHandler creates a new MemoryHandler instance
//
// Parameters:
//   - memoryService: Pointer to MemoryService business service layer
//
// Returns:
//   - *MemoryHandler: Initialized handler instance
func NewMemoryHandler(memoryService *service.MemoryService) *MemoryHandler {
	return &MemoryHandler{
		memoryService: memoryService,
	}
}

// CreateMemory handles POST request for creating Memory
// API Path: POST /api/v1/memories
//
// Function:
//   - Creates a new memory record
//   - Supports automatic system_prompt generation
//   - Supports name deduplication (if name exists, adds sequence number)
//
// Request Parameters (JSON Body):
//   - name (required): Memory name, max 128 characters
//   - memory_type (required): Memory type array, supports ["raw", "semantic", "episodic", "procedural"]
//   - embd_id (required): Embedding model ID
//   - llm_id (required): LLM model ID
//   - tenant_embd_id (optional): Tenant embedding model ID
//   - tenant_llm_id (optional): Tenant LLM model ID
//
// Response Format:
//   - code: Status code (0=success, other=error)
//   - message: true on success, error message on failure
//   - data: Memory object on success
func (h *MemoryHandler) CreateMemory(c *gin.Context) {
	// Check if API timing is enabled
	// If MULTIRAG_API_TIMING environment variable is set, request processing time will be logged
	timingEnabled := common.GetEnv(common.EnvMultiRAGAPITiming)
	var tStart time.Time
	if timingEnabled != "" {
		tStart = time.Now()
	}

	// Get current logged-in user information
	// GetUser is a context value set by the authentication middleware
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}
	userID := user.ID

	// Parse JSON request body
	var req service.CreateMemoryRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, err.Error())
		return
	}

	// Validate required field: name
	if strings.TrimSpace(req.Name) == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "name cannot be empty or whitespace")
		return
	}

	// Validate required field: memory_type (must be non-empty array)
	if len(req.MemoryType) == 0 {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "memory_type is required and must be a list")
		return
	}

	// Validate required field: embd_id
	if req.EmbdID == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "embd_id is required")
		return
	}

	// Validate required field: llm_id
	if req.LLMID == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "llm_id is required")
		return
	}

	// Record request parsing completion time (for timing)
	tParsed := time.Now()

	// Call service layer to create memory
	result, err := h.memoryService.CreateMemory(c.Request.Context(), userID, &req)
	if err != nil {
		// Log error if timing is enabled
		if timingEnabled != "" {
			totalMs := float64(time.Since(tStart).Microseconds()) / 1000.0
			parseMs := float64(tParsed.Sub(tStart).Microseconds()) / 1000.0
			_ = parseMs
			_ = totalMs
		}

		errMsg := err.Error()
		// Determine if it's an argument error and return appropriate error code
		if isArgumentError(errMsg) {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, errMsg)
			return
		}

		// Other errors return server error
		common.ResponseWithCodeData(c, common.CodeServerError, nil, errMsg)
		return
	}

	// Log success if timing is enabled
	if timingEnabled != "" {
		totalMs := float64(time.Since(tStart).Microseconds()) / 1000.0
		parseMs := float64(tParsed.Sub(tStart).Microseconds()) / 1000.0
		validateAndDbMs := totalMs - parseMs
		_ = parseMs
		_ = validateAndDbMs
		_ = totalMs
	}

	// Return success response
	common.SuccessWithData(c, result, "success")
}

// UpdateMemory handles PUT request for updating Memory
// API Path: PUT /api/v1/memories/:memory_id
//
// Function:
//   - Updates configuration information for the specified memory
//   - Supports partial updates: only update passed fields
//
// Business Rules:
//   - name length <= 128 characters
//   - Cannot update tenant_embd_id, embd_id, memory_type when the message index contains data
//   - When updating memory_type, system_prompt is automatically regenerated if it's the default
func (h *MemoryHandler) UpdateMemory(c *gin.Context) {
	// Get memory_id from URL path
	memoryID := c.Param("memory_id")
	if memoryID == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "memory_id is required")
		return
	}

	// Get current logged-in user information
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}
	userID := user.ID

	// Parse JSON request body
	var req service.UpdateMemoryRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, err.Error())
		return
	}

	// Call service layer to update memory
	result, err := h.memoryService.UpdateMemory(c.Request.Context(), userID, memoryID, &req)
	if err != nil {
		if errors.Is(err, service.ErrMemoryAccessDenied) {
			common.ResponseWithCodeData(c, common.CodeForbidden, nil, err.Error())
			return
		}
		errMsg := err.Error()
		// Check if it's a "not found" error
		if strings.Contains(errMsg, "not found") {
			common.ResponseWithCodeData(c, common.CodeNotFound, nil, errMsg)
			return
		}

		// Check if it's an argument error
		if isArgumentError(errMsg) {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, errMsg)
			return
		}

		// Other errors return server error
		common.ResponseWithCodeData(c, common.CodeServerError, nil, errMsg)
		return
	}

	// Return success response
	common.SuccessWithData(c, result, "success")
}

// DeleteMemory handles DELETE request for deleting Memory
// API Path: DELETE /api/v1/memories/:memory_id
//
// Function:
//   - Deletes the specified memory record
//   - Also deletes associated message data
func (h *MemoryHandler) DeleteMemory(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	if err := h.memoryService.DeleteMemory(c.Request.Context(), user.ID, c.Param("memory_id")); err != nil {
		if errors.Is(err, service.ErrMemoryUnavailable) {
			common.ResponseWithCodeData(c, common.CodeNotFound, nil, "memory unavailable")
		} else {
			common.ResponseWithCodeData(c, common.CodeServerError, nil, "failed to delete memory")
		}
		return
	}
	common.SuccessWithData(c, true, "success")
}

// ListMemories handles GET request for listing Memories
// API Path: GET /api/v1/memories
//
// Function:
//   - Lists memories accessible to the current user
//   - Supports multiple filter conditions
//   - Supports pagination and keyword search
//
// Query Parameters:
//   - memory_type (optional): Memory type filter, supports comma-separated multiple types
//   - tenant_id (optional): Tenant ID filter
//   - storage_type (optional): Storage type filter
//   - keywords (optional): Keyword search (fuzzy match on name)
//   - page (optional): Page number, default 1
//   - page_size (optional): Items per page, default 50
func (h *MemoryHandler) ListMemories(c *gin.Context) {
	// Get current logged-in user information
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	// Parse query parameters
	memoryTypesParam := c.Query("memory_type")
	storageType := c.Query("storage_type")
	keywords := c.Query("keywords")
	pageStr := c.DefaultQuery("page", "1")
	pageSizeStr := c.DefaultQuery("page_size", "50")

	// Convert pagination parameters to integers
	page, _ := strconv.Atoi(pageStr)
	pageSize, _ := strconv.Atoi(pageSizeStr)

	// Validate pagination parameters
	if page < 1 {
		page = 1
	}
	if pageSize < 1 {
		pageSize = 50
	}

	// Parse memory_type parameter (supports comma separation)
	var memoryTypes []string
	if memoryTypesParam != "" {
		if strings.Contains(memoryTypesParam, ",") {
			memoryTypes = strings.Split(memoryTypesParam, ",")
		} else {
			memoryTypes = []string{memoryTypesParam}
		}
	}

	// An omitted filter means all authorized tenants. An explicit empty
	// filter or an empty intersection must never default back to that scope.
	var tenantIDs []string
	for _, name := range []string{"tenant_id", "owner_ids"} {
		if raw, ok := c.GetQueryArray(name); ok {
			values := messageFilterValues(raw)
			if tenantIDs == nil {
				tenantIDs = append([]string{}, values...)
			} else {
				tenantIDs = slices.DeleteFunc(tenantIDs, func(id string) bool { return !slices.Contains(values, id) })
			}
		}
	}

	// Call service layer to get memory list
	result, err := h.memoryService.ListMemories(c.Request.Context(), user.ID, tenantIDs, memoryTypes, storageType, keywords, page, pageSize)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "failed to list memories")
		return
	}
	// Return success response
	common.SuccessWithData(c, result, "success")
}

// GetMemoryConfig handles GET request for getting Memory configuration
// API Path: GET /api/v1/memories/:memory_id/config
//
// Function:
//   - Gets complete configuration information for the specified memory
//   - Includes owner name (obtained via JOIN with user table)
func (h *MemoryHandler) GetMemoryConfig(c *gin.Context) {
	// Get memory_id from URL path
	memoryID := c.Param("memory_id")
	if memoryID == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "memory_id is required")
		return
	}

	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	result, err := h.memoryService.GetMemoryConfig(c.Request.Context(), user.ID, memoryID)
	if err != nil {
		if errors.Is(err, service.ErrMemoryUnavailable) {
			common.ResponseWithCodeData(c, common.CodeNotFound, nil, "memory unavailable")
		} else {
			common.ResponseWithCodeData(c, common.CodeServerError, nil, "failed to read memory configuration")
		}
		return
	}

	// Return success response
	common.SuccessWithData(c, result, "success")
}

// GetMemoryMessages handles GET request for getting Memory messages
// API Path: GET /api/v1/memories/:memory_id
func (h *MemoryHandler) GetMemoryMessages(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	userID := strings.TrimSpace(user.ID)
	if userID == "" {
		common.ResponseWithCodeData(c, common.CodeAuthenticationError, nil, "user id is required")
		return
	}

	memoryID := strings.TrimSpace(c.Param("memory_id"))
	if memoryID == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "memory_id is required")
		return
	}

	agentIDs := messageFilterValues(c.QueryArray("agent_id"))

	keywords := strings.TrimSpace(c.DefaultQuery("keywords", ""))
	page, err := strconv.Atoi(c.DefaultQuery("page", "1"))
	if err != nil || page <= 0 || page > math.MaxInt32/100 {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "page must be a positive integer")
		return
	}
	pageSize, err := strconv.Atoi(c.DefaultQuery("page_size", "50"))
	if err != nil || pageSize <= 0 {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "page_size must be a positive integer")
		return
	}
	if pageSize > 100 {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "page_size must be less than or equal to 100")
		return
	}

	data, err := h.memoryService.GetMemoryMessages(c.Request.Context(), userID, memoryID, agentIDs, keywords, page, pageSize)
	if err != nil {
		if errors.Is(err, service.ErrMemoryUnavailable) {
			common.ResponseWithCodeData(c, common.CodeNotFound, nil, err.Error())
			return
		}
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "Internal server error")
		return
	}

	common.SuccessWithData(c, data, true)
}

type messageMemoryIDs []string

func (ids *messageMemoryIDs) UnmarshalJSON(data []byte) error {
	var single string
	if err := json.Unmarshal(data, &single); err == nil {
		if strings.TrimSpace(single) != "" {
			*ids = []string{single}
		}
		return nil
	}

	var many []string
	if err := json.Unmarshal(data, &many); err != nil {
		return err
	}
	*ids = many
	return nil
}

type AddMessageRequest struct {
	MemoryIDs     messageMemoryIDs `json:"memory_id" binding:"required"`
	AgentID       string           `json:"agent_id" binding:"required"`
	SessionID     string           `json:"session_id" binding:"required"`
	UserInput     string           `json:"user_input" binding:"required"`
	AgentResponse string           `json:"agent_response" binding:"required"`
	UserID        string           `json:"user_id"`
}

// AddMessage inserts a raw message and schedules extraction.
func (h *MemoryHandler) AddMessage(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	currentUserID := strings.TrimSpace(user.ID)
	if currentUserID == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "user_id is required")
		return
	}

	var reqBody AddMessageRequest
	if err := bindObjectJSON(c, &reqBody); err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "body arguments is required")
		return
	}
	if strings.TrimSpace(reqBody.AgentID) == "" || strings.TrimSpace(reqBody.SessionID) == "" || strings.TrimSpace(reqBody.UserInput) == "" || strings.TrimSpace(reqBody.AgentResponse) == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "agent_id, session_id, user_input and agent_response are required")
		return
	}
	if len(reqBody.MemoryIDs) == 0 {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "memory_id is required")
		return
	}

	effectiveUserID := currentUserID
	if v, ok := c.Get("auth_via_api_token"); ok {
		if authViaAPIToken, ok := v.(bool); authViaAPIToken && ok {
			effectiveUserID = strings.TrimSpace(reqBody.UserID)
			if effectiveUserID == "" {
				common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "user_id is required")
				return
			}
		}
	}

	msg := service.MemoryMessage{
		UserID:        effectiveUserID,
		AgentID:       reqBody.AgentID,
		SessionID:     reqBody.SessionID,
		UserInput:     reqBody.UserInput,
		AgentResponse: reqBody.AgentResponse,
	}

	ok, message, err := h.memoryService.AddMessage(c.Request.Context(), currentUserID, []string(reqBody.MemoryIDs), msg)
	if err != nil || !ok {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "Some messages failed to add. Detail:"+message)
		return
	}

	common.SuccessNoData(c, message)
}

// ForgetMessage handles DELETE request for forgetting messages
// API Path: DELETE /api/v1/messages/:memory_message
func (h *MemoryHandler) ForgetMessage(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	memoryID, messageID, err := parseMemoryMessagePath(c.Param("memory_message"))
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
		return
	}
	if err = h.memoryService.ForgetMessage(c.Request.Context(), user.ID, memoryID, messageID); err != nil {
		if errors.Is(err, service.ErrMemoryUnavailable) {
			common.ResponseWithCodeData(c, common.CodeNotFound, false, service.ErrMemoryUnavailable.Error())
		} else {
			common.ResponseWithCodeData(c, common.CodeServerError, false, "Internal server error")
		}
		return
	}
	common.SuccessWithData(c, true, "")
}

func parseMemoryMessagePath(value string) (string, int64, error) {
	parts := strings.Split(value, ":")
	if len(parts) != 2 || parts[0] == "" || parts[1] == "" || strings.TrimSpace(value) != value {
		return "", 0, errors.New("message path must be memory_id:message_id")
	}
	for _, c := range parts[0] {
		if !(c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || c == '_' || c == '-') {
			return "", 0, errors.New("invalid memory id")
		}
	}
	if len(parts[0]) > 128 {
		return "", 0, errors.New("invalid memory id")
	}
	for _, c := range parts[1] {
		if c < '0' || c > '9' {
			return "", 0, errors.New("message_id must be a non-negative integer")
		}
	}
	id, err := strconv.ParseInt(parts[1], 10, 64)
	if err != nil {
		return "", 0, errors.New("message_id must be a non-negative integer")
	}
	return parts[0], id, nil
}

// UpdateMessage handles PUT request for updating message status
// API Path: PUT /api/v1/messages/:memory_message
func (h *MemoryHandler) UpdateMessage(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	userID := strings.TrimSpace(user.ID)
	if userID == "" {
		common.ResponseWithCodeData(c, common.CodeAuthenticationError, nil, "user id is required")
		return
	}

	memoryID, messageID, err := parseMemoryMessagePath(c.Param("memory_message"))
	if err != nil {
		common.ErrorWithCode(c, common.CodeArgumentError, err.Error())
		return
	}

	var req struct {
		Status *bool `json:"status"`
	}
	if bindObjectJSON(c, &req) != nil || req.Status == nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Status must be a boolean.")
		return
	}
	ok, err := h.memoryService.UpdateMessageStatus(c.Request.Context(), userID, memoryID, messageID, *req.Status)
	if err != nil || !ok {
		if errors.Is(err, service.ErrMemoryUnavailable) {
			common.ResponseWithCodeData(c, common.CodeNotFound, nil, err.Error())
			return
		}
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "Internal server error")
		return
	}

	common.SuccessNoData(c, true)
}

// SearchMessage handles GET request for searching messages
// API Path: GET /api/v1/messages/search
func (h *MemoryHandler) SearchMessage(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	userID := strings.TrimSpace(user.ID)
	if userID == "" {
		common.ResponseWithCodeData(c, common.CodeAuthenticationError, nil, "user id is required")
		return
	}

	memoryIDs := messageFilterValues(c.QueryArray("memory_id"))

	query := c.Query("query")

	similarityThreshold, err1 := strconv.ParseFloat(c.DefaultQuery("similarity_threshold", "0.2"), 64)
	keywordsSimilarityWeight, err2 := strconv.ParseFloat(c.DefaultQuery("keywords_similarity_weight", "0.7"), 64)
	topN, err3 := strconv.Atoi(c.DefaultQuery("top_n", "5"))
	if err1 != nil || err2 != nil || err3 != nil || !(similarityThreshold >= 0 && similarityThreshold <= 1 && keywordsSimilarityWeight >= 0 && keywordsSimilarityWeight <= 1 && topN > 0 && topN <= 100) {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "invalid similarity, weight or top_n")
		return
	}

	agentID := c.DefaultQuery("agent_id", "")
	sessionID := c.DefaultQuery("session_id", "")

	filterDict := map[string]interface{}{
		"memory_id":  memoryIDs,
		"agent_id":   agentID,
		"session_id": sessionID,
		"user_id":    c.DefaultQuery("user_id", ""),
	}

	params := map[string]interface{}{
		"query":                      query,
		"similarity_threshold":       similarityThreshold,
		"keywords_similarity_weight": keywordsSimilarityWeight,
		"top_n":                      topN,
	}

	res, code, err := h.memoryService.SearchMessage(c.Request.Context(), userID, filterDict, params)
	if err != nil && code == common.CodeArgumentError {
		common.ResponseWithCodeData(c, code, nil, "memories use different embedding models")
		return
	}
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, "Internal server error")
		return
	}

	common.SuccessWithData(c, res, true)
}

// GetMessages handles GET request for getting message list
// API Path: GET /api/v1/messages
func (h *MemoryHandler) GetMessages(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	userID := strings.TrimSpace(user.ID)
	if userID == "" {
		common.ResponseWithCodeData(c, common.CodeAuthenticationError, nil, "user id is required")
		return
	}

	memoryIDs := messageFilterValues(c.QueryArray("memory_id"))

	agentID := c.DefaultQuery("agent_id", "")
	sessionID := c.DefaultQuery("session_id", "")
	limit, err := strconv.Atoi(c.DefaultQuery("limit", "10"))
	if err != nil || limit <= 0 || limit > 100 {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "limit must be between 1 and 100")
		return
	}
	if len(memoryIDs) == 0 {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "memory_ids is required.")
		return
	}

	data, code, err := h.memoryService.GetMessages(c.Request.Context(), memoryIDs, userID, agentID, sessionID, limit)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, "Internal server error")
		return
	}

	common.SuccessWithData(c, data, true)
}

// GetMessageContent handles GET request for getting message content
// API Path: GET /api/v1/messages/:memory_message/content
func (h *MemoryHandler) GetMessageContent(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	userID := strings.TrimSpace(user.ID)
	if userID == "" {
		common.ResponseWithCodeData(c, common.CodeAuthenticationError, nil, "user id is required")
		return
	}

	memoryID, messageID, err := parseMemoryMessagePath(c.Param("memory_message"))
	if err != nil {
		common.ErrorWithCode(c, common.CodeArgumentError, err.Error())
		return
	}

	data, err := h.memoryService.GetMessageContent(c.Request.Context(), userID, memoryID, messageID)
	if err != nil {
		if errors.Is(err, service.ErrMemoryUnavailable) {
			common.ResponseWithCodeData(c, common.CodeNotFound, nil, err.Error())
			return
		}
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "Internal server error")
		return
	}

	common.SuccessWithData(c, data, true)
}

// isArgumentError determines if an error message is an argument error
//
// Function:
//   - Checks if the error message contains any argument validation-related prefixes
//   - Used to distinguish argument errors from server errors
func isArgumentError(msg string) bool {
	// Define list of argument error prefixes
	// Matches Python ArgumentException error messages
	argumentErrorPrefixes := []string{
		"name cannot be empty",
		"name length is ",
		"memory name cannot be empty",  // Memory name cannot be empty
		"memory name exceeds limit",    // Memory name exceeds limit
		"memory type must be a list",   // memory_type must be a list
		"memory type is not supported", // Unsupported memory_type
	}
	// Check if error message starts with any prefix
	for _, prefix := range argumentErrorPrefixes {
		if strings.HasPrefix(msg, prefix) {
			return true
		}
	}
	return false
}

func messageFilterValues(values []string) []string {
	var result []string
	for _, v := range values {
		for _, item := range strings.Split(v, ",") {
			if id := strings.TrimSpace(item); id != "" {
				result = append(result, id)
			}
		}
	}
	return result
}
