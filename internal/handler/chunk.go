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
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strconv"
	"strings"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/service"
)

type chunkService interface {
	AddChunk(context.Context, *service.AddChunkRequest, string) (*service.AddChunkResponse, error)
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

// Get handles GET /api/v1/datasets/:dataset_id/documents/:document_id/chunks/:chunk_id.
func (h *ChunkHandler) Get(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	req := &service.GetChunkRequest{DatasetID: c.Param("dataset_id"), DocumentID: c.Param("document_id"), ChunkID: c.Param("chunk_id")}
	response, err := h.chunkService.Get(c.Request.Context(), req, user.ID)
	if errors.Is(err, service.ErrInvalidChunkScope) {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, err.Error())
		return
	}
	if errors.Is(err, service.ErrDatasetAccessDenied) {
		common.ResponseWithCodeData(c, common.CodeForbidden, nil, err.Error())
		return
	}
	if errors.Is(err, service.ErrChunkNotFound) {
		common.ResponseWithCodeData(c, common.CodeNotFound, nil, err.Error())
		return
	}
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, err.Error())
		return
	}
	common.SuccessWithData(c, response.Chunk, "success")
}

// ListChunks retrieves chunks for a document from path/query parameters.
func (h *ChunkHandler) ListChunks(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	datasetID := c.Param("dataset_id")
	documentID := c.Param("document_id")
	if datasetID == "" || documentID == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeArgumentError, nil, "dataset_id and document_id are required")
		return
	}

	page, err := parsePositiveQueryInt(c, "page", 1)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeArgumentError, nil, err.Error())
		return
	}
	size, err := parsePositiveQueryInt(c, "page_size", 30)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeArgumentError, nil, err.Error())
		return
	}

	req := service.ListChunksRequest{
		DatasetID: datasetID,
		DocID:     documentID,
		ChunkID:   c.Query("id"),
		Page:      &page,
		Size:      &size,
		Keywords:  c.Query("keywords"),
	}
	available, ok, err := parseAvailableQuery(c.Query("available"))
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeArgumentError, nil, err.Error())
		return
	}
	if ok {
		req.AvailableInt = &available
	}

	resp, err := h.chunkService.List(c.Request.Context(), &req, user.ID)
	if errors.Is(err, service.ErrListedChunkNotFound) {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, fmt.Sprintf("Chunk not found: %s/%s", datasetID, req.ChunkID))
		return
	}
	if err != nil {
		chunkManagementError(c, err)
		return
	}
	common.SuccessWithData(c, resp, "success")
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
		common.ResponseWithCodeData(c, common.CodeDataError, nil, service.ErrDocumentDisabled.Error())
	case errors.Is(err, service.ErrDatasetAccessDenied):
		common.ResponseWithCodeData(c, common.CodeForbidden, nil, "Dataset unavailable")
	case errors.Is(err, service.ErrChunkNotFound):
		common.ResponseWithCodeData(c, common.CodeNotFound, nil, "Chunk or document unavailable")
	case errors.Is(err, service.ErrInvalidChunkScope):
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid chunk request")
	default:
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "Chunk operation failed")
	}
}

func (h *ChunkHandler) SwitchChunks(c *gin.Context) {
	user, code, msg := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, msg)
		return
	}
	datasetID, documentID := c.Param("dataset_id"), c.Param("document_id")
	var body struct {
		ChunkIDs     []string `json:"chunk_ids"`
		AvailableInt *int     `json:"available_int"`
		Available    *bool    `json:"available"`
	}
	if bindObjectJSON(c, &body) != nil || strings.TrimSpace(datasetID) == "" || strings.TrimSpace(documentID) == "" || len(body.ChunkIDs) == 0 || (body.Available == nil && body.AvailableInt == nil) {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeArgumentError, nil, "Expected chunk_ids and availability")
		return
	}
	for _, id := range body.ChunkIDs {
		if strings.TrimSpace(id) == "" {
			common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeArgumentError, nil, "Invalid chunk ID")
			return
		}
	}
	value := 0
	if body.Available != nil && *body.Available {
		value = 1
	}
	if body.AvailableInt != nil {
		if *body.AvailableInt < 0 || *body.AvailableInt > 1 || body.Available != nil && value != *body.AvailableInt {
			common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeArgumentError, nil, "Invalid availability")
			return
		}
		value = *body.AvailableInt
	}
	if err := h.chunkService.SwitchChunks(c.Request.Context(), user.ID, datasetID, documentID, value, body.ChunkIDs); err != nil {
		chunkManagementError(c, err)
		return
	}
	common.SuccessWithData(c, true, "success")
}

// UpdateChunk takes all three identities from the authenticated path.
func (h *ChunkHandler) UpdateChunk(c *gin.Context) {
	user, code, msg := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, msg)
		return
	}
	req := service.UpdateChunkRequest{DatasetID: c.Param("dataset_id"), DocumentID: c.Param("document_id"), ChunkID: c.Param("chunk_id")}
	if bindObjectJSON(c, &req) != nil || req.DatasetID == "" || req.DocumentID == "" || req.ChunkID == "" || (req.Content == nil && req.Available == nil && req.Questions == nil && req.ImportantKwd == nil && req.Positions == nil && req.TagKwd == nil && req.TagFeas == nil) {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeArgumentError, nil, "Invalid chunk update")
		return
	}
	if err := h.chunkService.UpdateChunk(c.Request.Context(), &req, user.ID); err != nil {
		var coded interface{ Code() common.ErrorCode }
		if errors.As(err, &coded) {
			switch coded.Code() {
			case common.CodeArgumentError, common.CodeBadRequest, common.CodeDataError:
				common.ResponseWithHttpCodeData(c, http.StatusBadRequest, coded.Code(), nil, err.Error())
				return
			}
		}
		chunkManagementError(c, err)
		return
	}
	common.SuccessNoData(c, "chunk updated successfully")
}

func (h *ChunkHandler) RemoveChunks(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	var req service.RemoveChunksRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	if req.DocID != "" && req.DocID != c.Param("document_id") {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "document identity mismatch")
		return
	}
	req.DocID = c.Param("document_id")
	req.DatasetID = c.Param("dataset_id")
	if req.DocID == "" || req.DatasetID == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "doc_id is required")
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
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}

	common.SuccessWithData(c, deletedCount, "success")
}

// Parse reparse the datasets' files
func (h *ChunkHandler) Parse(c *gin.Context) {
	h.parse(c, false)
}

// ParseDocuments shares the submission service with /chunks and confirms the
// count expected by the dataset document API. It does not report job completion.
func (h *ChunkHandler) ParseDocuments(c *gin.Context) {
	h.parse(c, true)
}

func (h *ChunkHandler) parse(c *gin.Context, includeCount bool) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ResponseWithCodeData(c, errorCode, nil, errorMessage)
		return
	}

	userID := strings.TrimSpace(user.ID)
	if userID == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "user_id is required")
		return
	}
	datasetID := strings.TrimSpace(c.Param("dataset_id"))
	if datasetID == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "dataset_id is required")
		return
	}

	var req service.ParseFileRequest
	if includeCount {
		if err := bindObjectJSON(c, &req); err != nil || len(req.DocumentIDs) == 0 {
			common.ResponseWithCodeData(c, common.CodeDataError, nil, "`document_ids` is required")
			return
		}
	} else if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeArgumentError, nil, err.Error())
		return
	}

	data, code, err := h.chunkService.Parse(c.Request.Context(), userID, datasetID, &req)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, data, err.Error())
		return
	}

	if includeCount && data == nil {
		data = map[string]any{"success_count": len(req.DocumentIDs)}
	}
	common.ResponseWithCodeData(c, code, data, "success")
}

func (h *ChunkHandler) StopParsing(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	datasetID := c.Param("dataset_id")
	if datasetID == "" {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "dataset_id is required")
		return
	}

	var req service.StopParsingRequest
	if err := bindObjectJSON(c, &req); err != nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, err.Error())
		return
	}
	if len(req.DocumentIDs) == 0 {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "`document_ids` is required")
		return
	}

	resp, code, err := h.chunkService.StopParsing(c.Request.Context(), user.ID, datasetID, req)
	if err != nil {
		var data interface{}
		if resp != nil {
			data = resp.Data
		}
		common.ResponseWithCodeData(c, code, data, err.Error())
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

	common.SuccessWithData(c, data, message)
}

func addChunkStringField(rawBody map[string]json.RawMessage, field string) (string, error) {
	raw, ok := rawBody[field]
	if !ok {
		return "", nil
	}
	var value string
	if err := json.Unmarshal(raw, &value); err != nil {
		return "", fmt.Errorf("`%s` must be a string", field)
	}
	return value, nil
}

func addChunkStringPtrField(rawBody map[string]json.RawMessage, field string) (*string, error) {
	raw, ok := rawBody[field]
	if !ok {
		return nil, nil
	}
	var value string
	if err := json.Unmarshal(raw, &value); err != nil {
		return nil, fmt.Errorf("`%s` must be a string", field)
	}
	return &value, nil
}

func addChunkStringListField(rawBody map[string]json.RawMessage, field, listMessage, elementMessage string) ([]string, error) {
	raw, ok := rawBody[field]
	if !ok {
		return nil, nil
	}
	var values []interface{}
	if err := json.Unmarshal(raw, &values); err != nil || values == nil {
		return nil, errors.New(listMessage)
	}
	result := make([]string, len(values))
	for i, value := range values {
		str, ok := value.(string)
		if !ok {
			return nil, errors.New(elementMessage)
		}
		result[i] = str
	}
	return result, nil
}

func addChunkResponseMessage(code common.ErrorCode, err error) string {
	if code == common.CodeServerError {
		common.Warn("add chunk failed")
		return "Failed to add chunk"
	}
	return err.Error()
}

func (h *ChunkHandler) AddChunk(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	userID := user.ID
	datasetID, documentID := strings.TrimSpace(c.Param("dataset_id")), strings.TrimSpace(c.Param("document_id"))

	var rawBody map[string]json.RawMessage
	decoder := json.NewDecoder(http.MaxBytesReader(c.Writer, c.Request.Body, 32<<20))
	if err := decoder.Decode(&rawBody); err != nil || rawBody == nil || decoder.Decode(new(any)) != io.EOF {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "invalid request payload")
		return
	}
	content, err := addChunkStringField(rawBody, "content")
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
		return
	}
	importantKeywords, err := addChunkStringListField(rawBody, "important_keywords", "`important_keywords` is required to be a list", "`important_keywords` must be a list of strings")
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
		return
	}
	questions, err := addChunkStringListField(rawBody, "questions", "`questions` is required to be a list", "`questions` must be a list of strings")
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
		return
	}
	tagKwd, err := addChunkStringListField(rawBody, "tag_kwd", "`tag_kwd` is required to be a list", "`tag_kwd` must be a list of strings")
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
		return
	}
	imageBase64, err := addChunkStringPtrField(rawBody, "image_base64")
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
		return
	}
	var tagFeas interface{}
	if raw, ok := rawBody["tag_feas"]; ok {
		if err := json.Unmarshal(raw, &tagFeas); err != nil {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
			return
		}
	}

	req := service.AddChunkRequest{
		DatasetID:         datasetID,
		DocumentID:        documentID,
		Content:           content,
		ImportantKeywords: importantKeywords,
		Questions:         questions,
		TagKwd:            tagKwd,
		TagFeas:           tagFeas,
		ImageBase64:       imageBase64,
	}

	resp, err := h.chunkService.AddChunk(c.Request.Context(), &req, userID)
	if err != nil {
		var codedErr service.ErrorCoder
		if errors.As(err, &codedErr) {
			common.ResponseWithCodeData(c, codedErr.Code(), nil, addChunkResponseMessage(codedErr.Code(), codedErr))
			return
		}
		common.ResponseWithCodeData(c, common.CodeServerError, nil, addChunkResponseMessage(common.CodeServerError, err))
		return
	}

	common.SuccessWithData(c, resp, "success")
}
