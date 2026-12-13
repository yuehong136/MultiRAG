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
	"context"
	"fmt"
	"strconv"

	"errors"
	"multirag/internal/common"
	"net/http"
	"strings"

	"github.com/gin-gonic/gin"

	"multirag/internal/service"
)

type chunkService interface {
	RetrievalTest(context.Context, *service.RetrievalTestRequest, string) (*service.RetrievalTestResponse, error)
	Get(context.Context, *service.GetChunkRequest, string) (*service.GetChunkResponse, error)
	List(context.Context, *service.ListChunksRequest, string) (*service.ListChunksResponse, error)
	SwitchChunks(context.Context, string, string, string, int, []string) error
	UpdateChunk(context.Context, *service.UpdateChunkRequest, string) error
	RemoveChunks(context.Context, *service.RemoveChunksRequest, string) (int64, error)
	StopParsing(context.Context, string, string, service.StopParsingRequest) (*service.StopParsingResponse, common.ErrorCode, error)
	Parse(context.Context, string, string, *service.ParseFileRequest) (map[string]any, common.ErrorCode, error)
}

// ChunkHandler chunk handler
type ChunkHandler struct {
	chunkService chunkService
	userService  *service.UserService
}

// NewChunkHandler create chunk handler
func NewChunkHandler(chunkService chunkService, userService *service.UserService) *ChunkHandler {
	return &ChunkHandler{
		chunkService: chunkService,
		userService:  userService,
	}
}

// SearchDatasets handles POST /api/v1/datasets/search with dataset_ids.
func (h *ChunkHandler) SearchDatasets(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		jsonError(c, errorCode, errorMessage)
		return
	}

	// Bind JSON request
	var req service.RetrievalTestRequest
	if err := bindObjectJSONNullable(c, &req, map[string]bool{"doc_ids": true, "cross_languages": true, "search_id": true, "meta_data_filter": true, "tenant_rerank_id": true, "rerank_id": true, "search_mode": true, "reference_metadata": true, "metadata_condition": true}); err != nil {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": err.Error(),
		})
		return
	}

	if len(req.DatasetIDs) == 0 {
		c.JSON(http.StatusBadRequest, gin.H{"code": common.CodeBadRequest, "message": "dataset_ids must be a non-empty array"})
		return
	}
	for _, id := range req.DatasetIDs {
		if strings.TrimSpace(id) == "" {
			c.JSON(http.StatusBadRequest, gin.H{"code": common.CodeBadRequest, "message": "dataset_ids must contain non-empty strings"})
			return
		}
	}

	// Set default values for optional parameters
	if req.Page == nil {
		defaultPage := 1
		req.Page = &defaultPage
	}
	if req.Size == nil {
		defaultSize := 30
		req.Size = &defaultSize
	}
	if req.TopK == nil {
		defaultTopK := 1024
		req.TopK = &defaultTopK
	}
	if req.UseKG == nil {
		defaultUseKG := false
		req.UseKG = &defaultUseKG
	}

	// Validate required fields
	if req.Question == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": "question is required",
		})
		return
	}
	if err := service.ValidateDatasetSearchRequest(&req); err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"code": common.CodeBadRequest, "message": err.Error()})
		return
	}
	// Call service with user ID for permission checks
	resp, err := h.chunkService.RetrievalTest(c.Request.Context(), &req, user.ID)
	if errors.Is(err, service.ErrRetrievalArgument) {
		c.JSON(http.StatusBadRequest, gin.H{"code": common.CodeBadRequest, "message": err.Error()})
		return
	}
	if errors.Is(err, service.ErrDatasetAccessDenied) || errors.Is(err, service.ErrSearchbotAccessDenied) {
		jsonError(c, common.CodeForbidden, "No authorization for the selected resources")
		return
	}
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{
			"code":    500,
			"data":    nil,
			"message": "Retrieval failed",
		})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"code":    0,
		"data":    resp,
		"message": "success",
	})
}

// Get handles GET /api/v1/datasets/:dataset_id/documents/:document_id/chunks/:chunk_id.
func (h *ChunkHandler) Get(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		jsonError(c, code, message)
		return
	}
	req := &service.GetChunkRequest{DatasetID: c.Param("dataset_id"), DocumentID: c.Param("document_id"), ChunkID: c.Param("chunk_id")}
	response, err := h.chunkService.Get(c.Request.Context(), req, user.ID)
	if errors.Is(err, service.ErrInvalidChunkScope) {
		jsonError(c, common.CodeDataError, err.Error())
		return
	}
	if errors.Is(err, service.ErrDatasetAccessDenied) {
		jsonError(c, common.CodeForbidden, err.Error())
		return
	}
	if errors.Is(err, service.ErrChunkNotFound) {
		jsonError(c, common.CodeNotFound, err.Error())
		return
	}
	if err != nil {
		jsonError(c, common.CodeServerError, err.Error())
		return
	}
	jsonResponse(c, common.CodeSuccess, response.Chunk, "success")
}

// ListChunks retrieves chunks for a document from path/query parameters.
func (h *ChunkHandler) ListChunks(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		jsonError(c, errorCode, errorMessage)
		return
	}

	datasetID := c.Param("dataset_id")
	documentID := c.Param("document_id")
	if datasetID == "" || documentID == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    common.CodeArgumentError,
			"message": "dataset_id and document_id are required",
		})
		return
	}

	page, err := parsePositiveQueryInt(c, "page", 1)
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    common.CodeArgumentError,
			"message": err.Error(),
		})
		return
	}
	size, err := parsePositiveQueryInt(c, "page_size", 30)
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    common.CodeArgumentError,
			"message": err.Error(),
		})
		return
	}

	req := service.ListChunksRequest{
		DatasetID: datasetID,
		DocID:     documentID,
		Page:      &page,
		Size:      &size,
		Keywords:  c.Query("keywords"),
	}
	available, ok, err := parseAvailableQuery(c.Query("available"))
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    common.CodeArgumentError,
			"message": err.Error(),
		})
		return
	}
	if ok {
		req.AvailableInt = &available
	}

	resp, err := h.chunkService.List(c.Request.Context(), &req, user.ID)
	if err != nil {
		chunkManagementError(c, err)
		return
	}
	jsonResponse(c, common.CodeSuccess, resp, "success")
}
func parsePositiveQueryInt(c *gin.Context, name string, defaultValue int) (int, error) {
	raw := strings.TrimSpace(c.Query(name))
	if raw == "" {
		return defaultValue, nil
	}
	value, err := strconv.Atoi(raw)
	if err != nil || value <= 0 {
		return 0, fmt.Errorf("%s must be a positive integer", name)
	}
	return value, nil
}

func parseAvailableQuery(raw string) (int, bool, error) {
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "":
		return 0, false, nil
	case "false", "0":
		return 0, true, nil
	case "true", "1":
		return 1, true, nil
	default:
		return 0, true, fmt.Errorf("available must be one of: true, false, 1, 0")
	}
}

func chunkManagementError(c *gin.Context, err error) {
	switch {
	case errors.Is(err, service.ErrDocumentDisabled):
		jsonError(c, common.CodeDataError, service.ErrDocumentDisabled.Error())
	case errors.Is(err, service.ErrDatasetAccessDenied):
		jsonError(c, common.CodeForbidden, "Dataset unavailable")
	case errors.Is(err, service.ErrChunkNotFound):
		jsonError(c, common.CodeNotFound, "Chunk or document unavailable")
	case errors.Is(err, service.ErrInvalidChunkScope):
		jsonError(c, common.CodeArgumentError, "Invalid chunk request")
	default:
		jsonError(c, common.CodeServerError, "Chunk operation failed")
	}
}

func (h *ChunkHandler) SwitchChunks(c *gin.Context) {
	user, code, msg := GetUser(c)
	if code != common.CodeSuccess {
		jsonError(c, code, msg)
		return
	}
	datasetID, documentID := c.Param("dataset_id"), c.Param("document_id")
	var body struct {
		ChunkIDs     []string `json:"chunk_ids"`
		AvailableInt *int     `json:"available_int"`
		Available    *bool    `json:"available"`
	}
	if bindObjectJSON(c, &body) != nil || strings.TrimSpace(datasetID) == "" || strings.TrimSpace(documentID) == "" || len(body.ChunkIDs) == 0 || (body.Available == nil && body.AvailableInt == nil) {
		c.JSON(http.StatusBadRequest, gin.H{"code": common.CodeArgumentError, "message": "Expected chunk_ids and availability"})
		return
	}
	for _, id := range body.ChunkIDs {
		if strings.TrimSpace(id) == "" {
			c.JSON(http.StatusBadRequest, gin.H{"code": common.CodeArgumentError, "message": "Invalid chunk ID"})
			return
		}
	}
	value := 0
	if body.Available != nil && *body.Available {
		value = 1
	}
	if body.AvailableInt != nil {
		if *body.AvailableInt < 0 || *body.AvailableInt > 1 || body.Available != nil && value != *body.AvailableInt {
			c.JSON(http.StatusBadRequest, gin.H{"code": common.CodeArgumentError, "message": "Invalid availability"})
			return
		}
		value = *body.AvailableInt
	}
	if err := h.chunkService.SwitchChunks(c.Request.Context(), user.ID, datasetID, documentID, value, body.ChunkIDs); err != nil {
		chunkManagementError(c, err)
		return
	}
	jsonResponse(c, common.CodeSuccess, true, "success")
}

// UpdateChunk takes all three identities from the authenticated path.
func (h *ChunkHandler) UpdateChunk(c *gin.Context) {
	user, code, msg := GetUser(c)
	if code != common.CodeSuccess {
		jsonError(c, code, msg)
		return
	}
	req := service.UpdateChunkRequest{DatasetID: c.Param("dataset_id"), DocumentID: c.Param("document_id"), ChunkID: c.Param("chunk_id")}
	if bindObjectJSON(c, &req) != nil || req.DatasetID == "" || req.DocumentID == "" || req.ChunkID == "" || (req.Content == nil && req.Available == nil && req.Questions == nil && req.ImportantKwd == nil && req.Positions == nil && req.TagKwd == nil && req.TagFeas == nil) {
		c.JSON(http.StatusBadRequest, gin.H{"code": common.CodeArgumentError, "message": "Invalid chunk update"})
		return
	}
	if err := h.chunkService.UpdateChunk(c.Request.Context(), &req, user.ID); err != nil {
		chunkManagementError(c, err)
		return
	}
	jsonResponse(c, common.CodeSuccess, nil, "chunk updated successfully")
}

func (h *ChunkHandler) RemoveChunks(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		jsonError(c, errorCode, errorMessage)
		return
	}

	var req service.RemoveChunksRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": err.Error(),
		})
		return
	}

	if req.DocID != "" && req.DocID != c.Param("document_id") {
		jsonError(c, common.CodeDataError, "document identity mismatch")
		return
	}
	req.DocID = c.Param("document_id")
	req.DatasetID = c.Param("dataset_id")
	if req.DocID == "" || req.DatasetID == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": "doc_id is required",
		})
		return
	}

	deletedCount, err := h.chunkService.RemoveChunks(c.Request.Context(), &req, user.ID)
	if err != nil {
		code := common.CodeServerError
		switch {
		case errors.Is(err, service.ErrDatasetAccessDenied):
			code = common.CodeForbidden
		case errors.Is(err, service.ErrChunkNotFound):
			code = common.CodeNotFound
		case errors.Is(err, service.ErrInvalidChunkScope):
			code = common.CodeDataError
		}
		jsonError(c, code, err.Error())
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"code":    0,
		"data":    deletedCount,
		"message": "success",
	})
}

// Parse reparse the datasets' files
func (h *ChunkHandler) Parse(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		jsonError(c, errorCode, errorMessage)
		return
	}

	userID := strings.TrimSpace(user.ID)
	if userID == "" {
		c.JSON(http.StatusOK, gin.H{
			"code":    common.CodeArgumentError,
			"data":    nil,
			"message": "user_id is required",
		})
		return
	}
	datasetID := strings.TrimSpace(c.Param("dataset_id"))
	if datasetID == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    common.CodeBadRequest,
			"message": "dataset_id is required",
		})
		return
	}

	var req service.ParseFileRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    common.CodeArgumentError,
			"data":    nil,
			"message": err.Error(),
		})
		return
	}

	data, code, err := h.chunkService.Parse(c.Request.Context(), userID, datasetID, &req)
	if code != common.CodeSuccess {
		c.JSON(http.StatusOK, gin.H{
			"code":    code,
			"data":    data,
			"message": err.Error(),
		})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"code":    code,
		"data":    data,
		"message": "success",
	})
}

func (h *ChunkHandler) StopParsing(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		jsonError(c, errorCode, errorMessage)
		return
	}

	datasetID := c.Param("dataset_id")
	if datasetID == "" {
		jsonError(c, common.CodeDataError, "dataset_id is required")
		return
	}

	var req service.StopParsingRequest
	if err := bindObjectJSON(c, &req); err != nil {
		jsonError(c, common.CodeDataError, err.Error())
		return
	}
	if len(req.DocumentIDs) == 0 {
		jsonError(c, common.CodeDataError, "`document_ids` is required")
		return
	}

	resp, code, err := h.chunkService.StopParsing(c.Request.Context(), user.ID, datasetID, req)
	if err != nil {
		var data interface{}
		if resp != nil {
			data = resp.Data
		}
		c.JSON(http.StatusOK, gin.H{
			"code":    code,
			"data":    data,
			"message": err.Error(),
		})
		return
	}

	message := "success"
	var data interface{}
	if resp != nil {
		if resp.Message != "" {
			message = resp.Message
		}
		data = resp.Data
	}

	c.JSON(http.StatusOK, gin.H{
		"code":    common.CodeSuccess,
		"data":    data,
		"message": message,
	})
}
