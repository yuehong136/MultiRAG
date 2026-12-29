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
	datasetsvc "multirag/internal/service/dataset"
	docsvc "multirag/internal/service/document"

	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"mime/multipart"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"net/http"
	"net/url"
	"reflect"
	"strconv"
	"strings"

	"github.com/gin-gonic/gin"

	"multirag/internal/service"
)

type documentMetadataReader interface {
	ListDocumentsByKBID(context.Context, string, string, int, int) ([]*docsvc.DocumentResponse, int64, error)
	GetDocumentMetadataByID(context.Context, string, string) (map[string]interface{}, error)
	GetMetadataSummary(context.Context, string, string, []string) (map[string]interface{}, error)
}

type documentServiceIface interface {
	UploadLocalDocuments(ctx context.Context, kb *entity.Knowledgebase, tenantID string, files []*multipart.FileHeader, parentPath string, parserConfigOverride map[string]interface{}) ([]map[string]interface{}, []string)
	UploadWebDocument(ctx context.Context, kb *entity.Knowledgebase, tenantID, name, url string) (map[string]interface{}, common.ErrorCode, error)
	UploadEmptyDocument(ctx context.Context, kb *entity.Knowledgebase, tenantID, name string) (map[string]interface{}, common.ErrorCode, error)

	documentMetadataReader
	ListIngestionTasks(context.Context, string, *string, int, int) ([]*entity.IngestionTask, error)
	StopIngestionTasks(context.Context, string, []string) ([]map[string]string, error)
	RemoveIngestionTasks(context.Context, string, []string) ([]map[string]string, error)
	Ingest(context.Context, string, *docsvc.IngestDocumentRequest) (common.ErrorCode, error)
	BatchUpdateDocumentMetadatas(context.Context, string, string, *docsvc.DocumentMetadataSelector, []docsvc.DocumentMetadataUpdate, []docsvc.DocumentMetadataDelete) (*docsvc.BatchUpdateDocumentMetadatasResponse, common.ErrorCode, error)
	UploadDocumentInfos(context.Context, string, []*multipart.FileHeader) ([]service.AgentUploadDescriptor, common.ErrorCode, error)
	UploadDocumentInfoByURL(context.Context, string, string) (*service.AgentUploadDescriptor, common.ErrorCode, error)
	GetDocumentByID(context.Context, string, string) (*docsvc.DocumentResponse, error)
	UpdateDocument(context.Context, string, string, *docsvc.UpdateDocumentRequest) error
	ListDocuments(context.Context, string, int, int) ([]*docsvc.DocumentResponse, int64, error)
	SetDocumentMetadata(context.Context, string, string, map[string]interface{}) error
	DeleteDocumentMetadata(context.Context, string, string, []string) error
	GetMetadataByKBs(context.Context, string, []string) (map[string]interface{}, error)
	GetThumbnails(context.Context, string, []string) (map[string]*string, error)
	GetDocumentImage(context.Context, string, string) ([]byte, string, error)
	ListDocumentsByDatasetIDWithOptions(context.Context, string, dao.DocumentListOptions, int, int) (*docsvc.DatasetDocuments, common.ErrorCode, error)
	UpdateDatasetDocument(context.Context, string, string, string, *docsvc.UpdateDatasetDocumentRequest, map[string]bool) (*docsvc.UpdateDatasetDocumentResponse, common.ErrorCode, error)
	StopParseDocuments(context.Context, string, string, []string) (int, error)
	DeleteDocuments(context.Context, string, string, []string, bool) (int, error)
	BatchUpdateDocumentStatus(ctx context.Context, userID, datasetID, status string, documentIDs []string) (map[string]interface{}, common.ErrorCode, error)
}

type DocumentHandler struct {
	datasetService  *datasetsvc.DatasetService
	documentService documentServiceIface
	fileService     documentFileReader
	metadataService documentMetadataReader
}

// NewDocumentHandler create document handler
func NewDocumentHandler(documentService documentServiceIface) *DocumentHandler {
	return &DocumentHandler{
		datasetService:  datasetsvc.NewDatasetService(),
		documentService: documentService,
	}
}

func (h *DocumentHandler) metadataReader() documentMetadataReader {
	if h.metadataService != nil {
		return h.metadataService
	}
	return h.documentService
}

func documentMetadataReadError(c *gin.Context, err error) {
	status, code := http.StatusInternalServerError, common.CodeExceptionError
	if errors.Is(err, service.ErrDatasetAccessDenied) {
		status, code = http.StatusForbidden, common.CodeForbidden
	} else if errors.Is(err, service.ErrChunkNotFound) {
		status, code = http.StatusNotFound, common.CodeDataError
	}
	common.ResponseWithHttpCodeData(c, status, code, nil, "Document metadata is unavailable.")
}

// GetDocumentByID get document by ID
// @Summary Get Document Info
// @Description Get document details by ID
// @Tags documents
// @Accept json
// @Produce json
// @Param id path int true "document ID"
// @Success 200 {object} map[string]interface{}
// @Router /api/v1/documents/{id} [get]
func (h *DocumentHandler) GetDocumentByID(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	id := c.Param("id")
	if id == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"error": "invalid document id",
		})
		return
	}

	document, err := h.documentService.GetDocumentByID(c.Request.Context(), user.ID, id)
	if err != nil {
		c.JSON(http.StatusNotFound, gin.H{
			"error": "document not found",
		})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"data": document,
	})
}

// UpdateDocument update document
// @Summary Update Document
// @Description Update document info
// @Tags documents
// @Accept json
// @Produce json
// @Param id path int true "document ID"
// @Param request body service.UpdateDocumentRequest true "update info"
// @Success 200 {object} map[string]interface{}
// @Router /api/v1/documents/{id} [put]
func (h *DocumentHandler) UpdateDocument(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	id := c.Param("id")
	if id == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"error": "invalid document id",
		})
		return
	}

	var req docsvc.UpdateDocumentRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusBadRequest, gin.H{
			"error": err.Error(),
		})
		return
	}

	if err := h.documentService.UpdateDocument(c.Request.Context(), user.ID, id, &req); err != nil {
		switch {
		case errors.Is(err, service.ErrDatasetAccessDenied):
			common.ResponseWithCodeData(c, common.CodeForbidden, nil, "no authorization")
		case errors.Is(err, service.ErrInvalidChunkScope):
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "No document changes.")
		default:
			jsonInternalError(c, err)
		}
		return
	}

	common.SuccessWithMessage(c, "updated successfully")
}

// ListDocuments document list
// @Summary Document List
// @Description Get paginated document list
// @Tags documents
// @Accept json
// @Produce json
// @Param page query int false "page number" default(1)
// @Param page_size query int false "items per page" default(10)
// @Success 200 {object} map[string]interface{}
// @Router /api/v1/documents [get]
func (h *DocumentHandler) ListDocuments(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ResponseWithCodeData(c, errorCode, nil, errorMessage)
		return
	}

	page, _ := strconv.Atoi(c.DefaultQuery("page", "1"))
	pageSize, _ := strconv.Atoi(c.DefaultQuery("page_size", "10"))

	if page < 1 {
		page = 1
	}
	if pageSize < 1 || pageSize > 100 {
		pageSize = 10
	}

	documents, total, err := h.documentService.ListDocuments(c.Request.Context(), user.ID, page, pageSize)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{
			"error": "failed to get documents",
		})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"data": gin.H{
			"items":     documents,
			"total":     total,
			"page":      page,
			"page_size": pageSize,
		},
	})
}

// ListDocumentsByKB lists documents of a knowledge base with their metadata
// @Summary List Documents of a Dataset
// @Description List documents (with meta_fields) belonging to a knowledge base
// @Tags documents
// @Accept json
// @Produce json
// @Security ApiKeyAuth
// @Param id query string true "Knowledge Base ID"
// @Param page query int false "page number" default(1)
// @Param page_size query int false "items per page" default(10)
// @Success 200 {object} map[string]interface{}
// @Router /v1/document/list [post]
func (h *DocumentHandler) ListDocumentsByKB(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ResponseWithCodeData(c, errorCode, nil, errorMessage)
		return
	}
	if user == nil || user.ID == "" {
		common.ResponseWithCodeData(c, common.CodeUnauthorized, nil, "User not found")
		return
	}

	// Accept both "id" (multirag CLI convention) and "kb_id"
	kbID := c.Query("id")
	if kbID == "" {
		kbID = c.Query("kb_id")
	}
	if kbID == "" {
		common.ResponseWithCodeData(c, 1, false, "Lack of KB ID")
		return
	}

	page, _ := strconv.Atoi(c.DefaultQuery("page", "1"))
	pageSize, _ := strconv.Atoi(c.DefaultQuery("page_size", "10"))

	if page < 1 {
		page = 1
	}
	if pageSize < 1 || pageSize > 100 {
		pageSize = 10
	}

	documents, total, err := h.metadataReader().ListDocumentsByKBID(c.Request.Context(), kbID, user.ID, page, pageSize)
	if err != nil {
		documentMetadataReadError(c, err)
		return
	}

	docs := make([]map[string]interface{}, 0, len(documents))
	for _, doc := range documents {
		metaFields, err := h.metadataReader().GetDocumentMetadataByID(c.Request.Context(), doc.ID, user.ID)
		if err != nil {
			documentMetadataReadError(c, err)
			return
		}

		docs = append(docs, map[string]interface{}{
			"id":          doc.ID,
			"name":        doc.Name,
			"size":        doc.Size,
			"type":        doc.Type,
			"status":      doc.Status,
			"created_at":  doc.CreatedAt,
			"meta_fields": metaFields,
		})
	}

	common.SuccessWithData(c, gin.H{
		"total": total,
		"docs":  docs,
	}, "success")
}

// MetadataSummary handles the metadata summary request
// @Summary Document Metadata Summary
// @Description Aggregate metadata across documents of a knowledge base
// @Tags documents
// @Accept json
// @Produce json
// @Security ApiKeyAuth
// @Param request body service.GetMetadataSummaryRequest true "metadata summary parameters"
// @Success 200 {object} map[string]interface{}
// @Router /v1/document/metadata/summary [post]
func (h *DocumentHandler) MetadataSummary(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}
	if user == nil || user.ID == "" {
		common.ResponseWithCodeData(c, common.CodeUnauthorized, nil, "User not found")
		return
	}

	var requestBody struct {
		KBID   string   `json:"kb_id" binding:"required"`
		DocIDs []string `json:"doc_ids"`
	}

	if err := c.ShouldBindJSON(&requestBody); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, 1, nil, "kb_id is required")
		return
	}

	kbID := requestBody.KBID
	if kbID == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, 1, nil, "kb_id is required")
		return
	}

	summary, err := h.metadataReader().GetMetadataSummary(c.Request.Context(), kbID, user.ID, requestBody.DocIDs)
	if err != nil {
		documentMetadataReadError(c, err)
		return
	}

	common.SuccessWithData(c, gin.H{
		"summary": summary,
	}, "success")
}

// SetMetaRequest represents the request for setting document metadata
type SetMetaRequest struct {
	DocID string `json:"doc_id" binding:"required"`
	Meta  string `json:"meta" binding:"required"`
}

// SetMeta handles the set metadata request for a document
// @Summary Set Document Metadata
// @Description Set (merge) metadata for a specific document
// @Tags documents
// @Accept json
// @Produce json
// @Security ApiKeyAuth
// @Param request body SetMetaRequest true "metadata info"
// @Success 200 {object} map[string]interface{}
// @Router /v1/document/set_meta [post]
func (h *DocumentHandler) SetMeta(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	var req SetMetaRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, 1, nil, err.Error())
		return
	}

	if req.DocID == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, 1, nil, "doc_id is required")
		return
	}

	// Parse meta JSON string
	var meta map[string]interface{}
	if err := json.Unmarshal([]byte(req.Meta), &meta); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, 1, nil, "Json syntax error: "+err.Error())
		return
	}

	if meta == nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, 1, nil, "meta is required")
		return
	}

	// Validate meta values - must be str, int, float, or list of those
	for k, v := range meta {
		switch val := v.(type) {
		case string, int, float64:
			// Valid
		case []interface{}:
			for _, item := range val {
				if _, ok := item.(string); !ok {
					if _, ok := item.(float64); !ok {
						common.ResponseWithHttpCodeData(c, http.StatusBadRequest, 1, nil, fmt.Sprintf("Unsupported type in list for key %s: %T", k, item))
						return
					}
				}
			}
		default:
			common.ResponseWithHttpCodeData(c, http.StatusBadRequest, 1, nil, fmt.Sprintf("Unsupported type for key %s: %T", k, v))
			return
		}
	}

	err := h.documentService.SetDocumentMetadata(c.Request.Context(), req.DocID, user.ID, meta)
	if err != nil {
		errMsg := err.Error()
		if errors.Is(err, service.ErrDatasetAccessDenied) {
			common.ResponseWithCodeData(c, common.CodeForbidden, nil, "no authorization")
			return
		}
		if errors.Is(err, service.ErrChunkNotFound) || strings.Contains(errMsg, "no such document") || strings.Contains(errMsg, "document not found") {
			common.ResponseWithHttpCodeData(c, http.StatusBadRequest, 1, nil, errMsg)
		} else {
			common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, 1, nil, "Failed to set metadata: "+errMsg)
		}
		return
	}

	common.SuccessWithData(c, true, "success")
}

func parseThumbnailDocIDs(c *gin.Context) []string {
	rawValues := c.QueryArray("doc_ids")
	if len(rawValues) > 100 {
		return nil
	}
	seen := make(map[string]struct{}, len(rawValues))
	docIDs := make([]string, 0, len(rawValues))

	for _, raw := range rawValues {
		id := strings.TrimSpace(raw)
		if id == "" {
			continue
		}
		if _, ok := seen[id]; ok {
			continue
		}
		seen[id] = struct{}{}
		docIDs = append(docIDs, id)
	}

	return docIDs
}

// GetThumbnails reads only thumbnails belonging to readable datasets.
func (h *DocumentHandler) GetThumbnails(c *gin.Context) {
	c.Header("Cache-Control", "no-store")
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	docIDs := parseThumbnailDocIDs(c)
	if len(docIDs) == 0 {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Provide between 1 and 100 document IDs.")
		return
	}
	data, err := h.documentService.GetThumbnails(c.Request.Context(), user.ID, docIDs)
	if err != nil {
		code := common.CodeServerError
		if errors.Is(err, docsvc.ErrInvalidImage) {
			code = common.CodeArgumentError
		}
		common.ResponseWithCodeData(c, code, nil, "Thumbnails could not be read.")
		return
	}
	common.SuccessWithData(c, data, "success")
}

// GetDocumentImage serves registered raster bytes after active membership authorization.
func (h *DocumentHandler) GetDocumentImage(c *gin.Context) {
	c.Header("Cache-Control", "no-store")
	c.Header("X-Content-Type-Options", "nosniff")
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	data, mime, err := h.documentService.GetDocumentImage(c.Request.Context(), user.ID, strings.TrimPrefix(c.Param("image_id"), "/"))
	if err != nil {
		code := common.CodeServerError
		if errors.Is(err, docsvc.ErrImageUnavailable) {
			code = common.CodeDataError
		}
		if errors.Is(err, docsvc.ErrInvalidImage) {
			code = common.CodeArgumentError
		}
		common.ResponseWithCodeData(c, code, nil, "Image could not be read.")
		return
	}
	c.Data(http.StatusOK, mime, data)
}

// MetadataSummaryByDataset uses the same actor-scoped reader as document metadata.
// Omitted or empty doc_ids means all documents, matching the Python GET API.
func (h *DocumentHandler) MetadataSummaryByDataset(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	if user == nil || user.ID == "" {
		common.ResponseWithCodeData(c, common.CodeUnauthorized, nil, "User not found")
		return
	}
	datasetID := c.Param("dataset_id")
	if strings.TrimSpace(datasetID) == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "dataset_id is required")
		return
	}
	query, err := url.ParseQuery(c.Request.URL.RawQuery)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid metadata query")
		return
	}
	var docIDs []string
	for key, values := range query {
		if key != "doc_ids" || len(values) != 1 {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid metadata query")
			return
		}
	}
	if value := query.Get("doc_ids"); value != "" {
		docIDs = strings.Split(value, ",")
		for _, id := range docIDs {
			if strings.TrimSpace(id) == "" || strings.TrimSpace(id) != id {
				common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "doc_ids must contain non-empty document IDs")
				return
			}
		}
	}
	summary, err := h.metadataReader().GetMetadataSummary(c.Request.Context(), datasetID, user.ID, docIDs)
	if err != nil {
		documentMetadataReadError(c, err)
		return
	}
	common.SuccessWithData(c, gin.H{"summary": summary}, "success")
}

func (h *DocumentHandler) UpdateDatasetDocument(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	datasetID := strings.TrimSpace(c.Param("dataset_id"))
	if datasetID == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "dataset_id is required")
		return
	}
	documentID := strings.TrimSpace(c.Param("document_id"))
	if documentID == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "document_id is required")
		return
	}

	raw, err := objectRequest(c)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, err.Error())
		return
	}
	present := make(map[string]bool, len(raw))
	for key := range raw {
		// encoding/json otherwise also binds case-insensitive field aliases.
		if key != strings.ToLower(key) || (key != "name" && bytes.Equal(bytes.TrimSpace(raw[key]), []byte("null"))) {
			common.ResponseWithCodeData(c, common.CodeDataError, nil, "Invalid document update field.")
			return
		}
		present[key] = true
	}
	body, err := json.Marshal(raw)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, err.Error())
		return
	}
	var req docsvc.UpdateDatasetDocumentRequest
	decoder := json.NewDecoder(bytes.NewReader(body))
	decoder.UseNumber()
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&req); err != nil {
		message := "Invalid document update field."
		var field *json.UnmarshalTypeError
		if errors.As(err, &field) && field.Type != nil && field.Field != "" {
			expected := "value"
			switch field.Type.Kind() {
			case reflect.String:
				expected = "string"
			case reflect.Int, reflect.Int64:
				expected = "integer"
			case reflect.Float64:
				expected = "number"
			case reflect.Map:
				expected = "dictionary"
			}
			message = fmt.Sprintf("Field: <%s> - Message: <Input should be a valid %s>", field.Field, expected)
		}
		common.ResponseWithCodeData(c, common.CodeDataError, nil, message)
		return
	}

	data, code, err := h.documentService.UpdateDatasetDocument(c.Request.Context(), user.ID, datasetID, documentID, &req, present)
	if err != nil {
		common.ErrorWithCode(c, code, err.Error())
		return
	}

	common.SuccessWithData(c, data, "success")
}

type batchDocumentStatusRequest struct {
	DocIDs []string        `json:"doc_ids"`
	Status json.RawMessage `json:"status"`
}

func parseDocumentStatus(raw json.RawMessage) (string, error) {
	switch string(raw) {
	case "0", `"0"`:
		return "0", nil
	case "1", `"1"`:
		return "1", nil
	}
	return "", errors.New("status must be 0 or 1")
}

// BatchUpdateDocumentStatus shares Python's strict body and per-document wire contract.
func (h *DocumentHandler) BatchUpdateDocumentStatus(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	var req batchDocumentStatusRequest
	err := bindObjectJSON(c, &req)
	status, statusErr := parseDocumentStatus(bytes.TrimSpace(req.Status))
	valid := err == nil && statusErr == nil && len(req.DocIDs) > 0
	for _, id := range req.DocIDs {
		valid = valid && strings.TrimSpace(id) != ""
	}
	if !valid {
		common.ResponseWithHttpCodeData(c, http.StatusUnprocessableEntity, common.CodeArgumentError, gin.H{}, "doc_ids must be non-empty strings and status must be 0 or 1")
		return
	}
	result, code, err := h.documentService.BatchUpdateDocumentStatus(c.Request.Context(), user.ID, c.Param("dataset_id"), status, req.DocIDs)
	message = "success"
	if err != nil {
		message = err.Error()
		if result == nil {
			result = map[string]interface{}{}
		}
	}
	common.ResponseWithCodeData(c, code, result, message)
}

func (h *DocumentHandler) UploadInfo(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	form, err := c.MultipartForm()
	if err != nil && !errors.Is(err, http.ErrNotMultipart) {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Failed to parse multipart form: "+err.Error())
		return
	}

	var fileHeaders []*multipart.FileHeader
	if form != nil && form.File != nil {
		fileHeaders = form.File["file"]
	}
	if form != nil && len(form.Value["file"]) != 0 {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "No file selected: every file field must have a filename.")
		return
	}
	rawURL := strings.TrimSpace(c.Query("url"))

	if len(fileHeaders) > 0 && c.Request.URL.Query().Has("url") {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Provide either multipart file(s) or ?url=..., not both.")
		return
	}
	if len(fileHeaders) == 0 && rawURL == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Missing input: provide multipart file(s) or url")
		return
	}

	if rawURL != "" {
		data, code, err := h.documentService.UploadDocumentInfoByURL(c.Request.Context(), user.ID, rawURL)
		if err != nil {
			common.ErrorWithCode(c, code, err.Error())
			return
		}
		common.SuccessWithData(c, data, "success")
		return
	}

	data, code, err := h.documentService.UploadDocumentInfos(c.Request.Context(), user.ID, fileHeaders)
	if err != nil {
		common.ErrorWithCode(c, code, err.Error())
		return
	}

	var payload interface{}
	if len(data) == 1 {
		payload = data[0]
	} else {
		payload = data
	}
	common.SuccessWithData(c, payload, "success")
}

type documentMetadataBatchRequest struct {
	Selector *docsvc.DocumentMetadataSelector `json:"selector"`
	Updates  []docsvc.DocumentMetadataUpdate  `json:"updates"`
	Deletes  []docsvc.DocumentMetadataDelete  `json:"deletes"`
}

func (h *DocumentHandler) MetadataBatchUpdate(c *gin.Context) {
	h.handleBatchUpdateDocumentMetadatas(c)
}

func (h *DocumentHandler) UpdateDocumentMetadatas(c *gin.Context) {
	h.handleBatchUpdateDocumentMetadatas(c)
}

func (h *DocumentHandler) handleBatchUpdateDocumentMetadatas(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	datasetID := strings.TrimSpace(c.Param("dataset_id"))
	if datasetID == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "dataset_id is required")
		return
	}
	var req documentMetadataBatchRequest
	if err := bindObjectJSON(c, &req); err != nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, err.Error())
		return
	}
	resp, code, err := h.documentService.BatchUpdateDocumentMetadatas(c.Request.Context(), user.ID, datasetID, req.Selector, req.Updates, req.Deletes)
	if err != nil {
		common.ErrorWithCode(c, code, err.Error())
		return
	}

	common.SuccessWithData(c, resp, "success")
}

// Ingest submits parsing actions for documents the caller may manage.
// @Summary Ingest documents
// @Tags documents
// @Accept json
// @Produce json
// @Security ApiKeyAuth
// @Param request body service.IngestDocumentRequest true "Document IDs and action"
// @Success 200 {object} map[string]interface{}
// @Router /api/v1/documents/ingest [post]
func (h *DocumentHandler) Ingest(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	userID := strings.TrimSpace(user.ID)
	if userID == "" {
		common.ResponseWithCodeData(c, common.CodeAuthenticationError, nil, "No Authentication")
		return
	}

	var req docsvc.IngestDocumentRequest
	if err := bindObjectJSON(c, &req); err != nil {
		common.ErrorWithCode(c, common.CodeBadRequest, err.Error())
		return
	}

	if code, err := h.documentService.Ingest(c.Request.Context(), userID, &req); err != nil {
		common.ErrorWithCode(c, code, err.Error())
		return
	}

	common.SuccessWithData(c, true, "success")
}

type ListIngestionsRequest struct {
	DatasetID *string `json:"dataset_id"`
}

func (h *DocumentHandler) ListIngestionTasks(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	var req ListIngestionsRequest
	if err := bindObjectJSONNullable(c, &req, map[string]bool{"dataset_id": true}); err != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, err.Error())
		return
	}
	tasks, err := h.documentService.ListIngestionTasks(c.Request.Context(), user.ID, req.DatasetID, 0, 0)
	if errors.Is(err, service.ErrDatasetAccessDenied) {
		common.ResponseWithCodeData(c, common.CodeAuthenticationError, nil, "No authorization to access the dataset.")
		return
	}
	if err != nil {
		common.ResponseWithCodeData(c, IngestionTaskErrorCode(err), nil, "Failed to list ingestion tasks.")
		return
	}
	common.SuccessWithData(c, tasks, "success")
}

func (h *DocumentHandler) StopIngestionTasks(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	var req struct {
		Tasks []string `json:"tasks"`
	}
	if bindObjectJSON(c, &req) != nil || !common.ValidIngestionTaskIDs(req.Tasks) {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "invalid ingestion task IDs")
		return
	}
	stopped, err := h.documentService.StopIngestionTasks(c.Request.Context(), user.ID, req.Tasks)
	if err != nil {
		common.ResponseWithCodeData(c, IngestionTaskErrorCode(err), nil, "failed to stop ingestion tasks")
		return
	}
	common.SuccessWithData(c, stopped, "success")
}

func (h *DocumentHandler) RemoveIngestionTasks(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	var req struct {
		Tasks []string `json:"tasks"`
	}
	if bindObjectJSON(c, &req) != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "invalid ingestion task IDs")
		return
	}
	if len(req.Tasks) == 0 {
		common.ResponseWithCodeData(c, common.CodeLackResources, nil, "task_ids is required")
		return
	}
	if !common.ValidIngestionTaskIDs(req.Tasks) {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "invalid ingestion task IDs")
		return
	}
	removed, err := h.documentService.RemoveIngestionTasks(c.Request.Context(), user.ID, req.Tasks)
	if err != nil {
		common.ResponseWithCodeData(c, IngestionTaskErrorCode(err), nil, "failed to remove ingestion tasks")
		return
	}
	common.SuccessWithData(c, removed, "success")
}

func (h *DocumentHandler) UploadDocuments(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}
	tenantID := user.ID
	datasetID := c.Param("dataset_id")
	uploadType := strings.ToLower(c.DefaultQuery("type", "local"))

	kb, err := h.datasetService.GetKnowledgebaseByID(c.Request.Context(), datasetID)
	if err != nil || kb == nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, fmt.Sprintf("Can't find the dataset with ID %s!", datasetID))
		return
	}
	if !h.datasetService.CheckKBTeamPermission(c.Request.Context(), kb, tenantID) {
		common.ResponseWithCodeData(c, common.CodeAuthenticationError, nil, "no authorization")
		return
	}

	switch uploadType {
	case "web":
		h.uploadWebDocument(c, kb, tenantID)
	case "empty":
		h.uploadEmptyDocument(c, kb, tenantID)
	case "local":
		h.uploadLocalDocuments(c, kb, tenantID)
	default:
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, `"type" must be one of "local", "web", or "empty".`)
	}
}

func (h *DocumentHandler) uploadLocalDocuments(c *gin.Context, kb *entity.Knowledgebase, tenantID string) {
	form, err := c.MultipartForm()
	if err != nil || form == nil || len(form.File["file"]) == 0 {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "No file part!")
		return
	}
	files := form.File["file"]
	for _, fh := range files {
		if fh == nil || fh.Filename == "" {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "No file selected!")
			return
		}
		if len([]byte(fh.Filename)) > 255 {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "File name must be 255 bytes or less.")
			return
		}
	}

	// Optional parser_config override — only the allow-listed table column keys.
	// The Go upload contract ignores malformed or non-object overrides.
	var override map[string]interface{}
	if raw := strings.TrimSpace(c.PostForm("parser_config")); raw != "" {
		var parsed map[string]interface{}
		if err := json.Unmarshal([]byte(raw), &parsed); err == nil && parsed != nil {
			override = map[string]interface{}{}
			for _, k := range []string{"table_column_mode", "table_column_roles"} {
				if v, ok := parsed[k]; ok {
					override[k] = v
				}
			}
			if len(override) == 0 {
				override = nil
			}
		}
	}

	data, errMsgs := h.documentService.UploadLocalDocuments(c.Request.Context(), kb, tenantID, files, c.PostForm("parent_path"), override)
	if len(data) == 0 && len(errMsgs) > 0 {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, strings.Join(errMsgs, "\n"))
		return
	}
	if len(data) == 0 {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "There seems to be an issue with your file format. please verify it is correct and not corrupted.")
		return
	}

	if !strings.EqualFold(c.DefaultQuery("return_raw_files", "false"), "true") {
		for i, doc := range data {
			data[i] = mapDocKeysWithRunStatus(doc)
		}
	}
	// A partial failure keeps the successfully persisted documents in data.
	if len(errMsgs) > 0 {
		common.ResponseWithCodeData(c, common.CodeServerError, data, strings.Join(errMsgs, "\n"))
		return
	}
	common.SuccessNoMessage(c, data)
}

func (h *DocumentHandler) uploadEmptyDocument(c *gin.Context, kb *entity.Knowledgebase, tenantID string) {
	var req struct {
		Name string `json:"name"`
	}
	// An empty body is valid (falls through to the name-required check below);
	// a non-empty but malformed body should report the syntax error, not a
	// misleading "File name can't be empty."
	if err := c.ShouldBindJSON(&req); err != nil && !errors.Is(err, io.EOF) {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid JSON body: "+err.Error())
		return
	}
	name := strings.TrimSpace(req.Name)
	if name == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "File name can't be empty.")
		return
	}
	if len([]byte(name)) > 255 {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "File name must be 255 bytes or less.")
		return
	}
	data, code, err := h.documentService.UploadEmptyDocument(c.Request.Context(), kb, tenantID, name)
	if err != nil {
		common.ErrorWithCode(c, code, err.Error())
		return
	}
	common.SuccessNoMessage(c, mapDocKeysWithRunStatus(data))
}

func (h *DocumentHandler) uploadWebDocument(c *gin.Context, kb *entity.Knowledgebase, tenantID string) {
	name := strings.TrimSpace(c.PostForm("name"))
	rawURL := c.PostForm("url")
	if name == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, `Lack of "name"`)
		return
	}
	if rawURL == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, `Lack of "url"`)
		return
	}
	if len([]byte(name)) > 255 {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "File name must be 255 bytes or less.")
		return
	}
	if !isValidHTTPURL(rawURL) {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "The URL format is invalid")
		return
	}
	data, code, err := h.documentService.UploadWebDocument(c.Request.Context(), kb, tenantID, name, rawURL)
	if err != nil {
		common.ErrorWithCode(c, code, err.Error())
		return
	}
	common.SuccessNoMessage(c, mapDocKeysWithRunStatus(data))
}

// mapDocKeysWithRunStatus renames a freshly-created document's raw keys to the
// public response shape (chunk_num→chunk_count, token_num→token_count,
// kb_id→dataset_id) and reports run as a label.
// Mirrors Python map_doc_keys_with_run_status / map_doc_keys.
func mapDocKeysWithRunStatus(raw map[string]interface{}) map[string]interface{} {
	out := map[string]interface{}{
		"chunk_count": raw["chunk_num"],
		"token_count": raw["token_num"],
		"dataset_id":  raw["kb_id"],
		"parser_id":   raw["parser_id"],
		"run":         "UNSTART",
	}
	for _, k := range []string{"id", "name", "type", "size", "suffix", "source_type", "created_by", "parser_config", "location", "pipeline_id", "content_hash"} {
		if v, ok := raw[k]; ok {
			out[k] = v
		}
	}
	return out
}

// isValidHTTPURL mirrors Python is_valid_url: requires an http/https scheme and a host.
func isValidHTTPURL(raw string) bool {
	u, err := url.Parse(strings.TrimSpace(raw))
	if err != nil {
		return false
	}
	return (u.Scheme == "http" || u.Scheme == "https") && u.Host != ""
}

func (h *DocumentHandler) ListDatasetDocuments(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	query := c.Request.URL.Query()
	if len(query["page"]) > 1 || len(query["page_size"]) > 1 {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Pagination parameters must be supplied only once.")
		return
	}
	page, err := strconv.Atoi(query.Get("page"))
	if err != nil || page < 1 {
		page = 1
	}
	pageSize, err := strconv.Atoi(query.Get("page_size"))
	if err != nil || pageSize < 0 {
		pageSize = 30
	}
	if pageSize < 1 || pageSize > 100 {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "page_size must be between 1 and 100")
		return
	}
	switch order := c.DefaultQuery("orderby", "create_time"); order {
	case "create_time", "update_time", "name":
	default:
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "invalid orderby field: "+order)
		return
	}

	opts, errMsg := parseDocumentListOptions(c, c.Param("dataset_id"))
	if errMsg != "" {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, errMsg)
		return
	}
	result, code, err := h.documentService.ListDocumentsByDatasetIDWithOptions(c.Request.Context(), user.ID, opts, page, pageSize)
	if errors.Is(err, service.ErrDatasetAccessDenied) {
		common.ResponseWithCodeData(c, common.CodeAuthenticationError, nil, "No authorization to access the dataset.")
		return
	}
	if err != nil {
		if result != nil && code == common.CodeDataError {
			common.ResponseWithCodeData(c, code, gin.H{"docs": result.Docs, "total": result.Total}, err.Error())
		} else {
			common.ResponseWithCodeData(c, code, nil, err.Error())
		}
		return
	}
	if opts.ForFilter {
		common.SuccessWithData(c, gin.H{"total": result.Total, "filter": result.Filter}, "success")
		return
	}
	common.SuccessWithData(c, result, "success")
}

func parseDocumentListOptions(c *gin.Context, datasetID string) (dao.DocumentListOptions, string) {
	opts := dao.DocumentListOptions{
		KbID:      datasetID,
		Keywords:  c.Query("keywords"),
		OrderBy:   c.DefaultQuery("orderby", "create_time"),
		ForFilter: c.Query("type") == "filter",
		Suffixes:  queryValues(c, "suffix"),
		Types:     queryValues(c, "types"),
	}

	var err error
	opts.Desc, err = strconv.ParseBool(c.DefaultQuery("desc", "true"))
	if err != nil {
		return opts, "invalid desc"
	}
	for _, kind := range opts.Types {
		switch kind {
		case "pdf", "doc", "visual", "aural", "virtual", "folder", "other":
		default:
			return opts, "Invalid document type"
		}
	}
	statuses := queryValues(c, "run", "run_status")
	var invalid []string
	opts.RunStatuses, invalid = normalizeRunStatusFilter(statuses)
	if len(invalid) > 0 {
		return opts, "Invalid filter run status conditions: " + strings.Join(invalid, ", ")
	}

	opts.Name = c.Query("name")
	docID := strings.TrimSpace(c.Query("id"))
	docIDs := queryValues(c, "ids")
	query := c.Request.URL.Query()
	if len(query["id"]) > 1 {
		return opts, "Use ids for multiple document IDs."
	}
	if (query.Has("id") && docID == "") || len(docIDs) != len(query["ids"])+len(query["ids[]"]) {
		return opts, "Document IDs cannot be blank"
	}
	if docID != "" && len(docIDs) > 0 {
		return opts, fmt.Sprintf("Should not provide both 'id':%s and 'ids'%v", docID, docIDs)
	}
	if docID != "" {
		opts.ExplicitDocID = docID
	} else if len(docIDs) > 0 {
		opts.DocIDs = docIDs
		opts.DocIDFilterApplied = true
	}

	if v := c.Query("create_time_from"); v != "" {
		createTimeFrom, err := strconv.ParseInt(v, 10, 64)
		if err != nil {
			return opts, "create_time_from must be an integer"
		}
		opts.CreateTimeFrom = createTimeFrom
	}
	if v := c.Query("create_time_to"); v != "" {
		createTimeTo, err := strconv.ParseInt(v, 10, 64)
		if err != nil {
			return opts, "create_time_to must be an integer"
		}
		opts.CreateTimeTo = createTimeTo
	}

	if raw := query.Get("metadata_condition"); raw != "" {
		var value any
		decoder := json.NewDecoder(strings.NewReader(raw))
		decoder.UseNumber()
		if decoder.Decode(&value) != nil || decoder.Decode(new(any)) != io.EOF {
			return opts, "metadata_condition must be valid JSON."
		}
		condition, ok := value.(map[string]any)
		if !ok {
			return opts, "metadata_condition must be an object."
		}
		if logic, supplied := condition["logic"]; supplied && logic != "and" && logic != "or" {
			return opts, "Invalid metadata condition."
		}
		if conditions, ok := condition["conditions"].([]any); ok {
			for _, item := range conditions {
				clause, _ := item.(map[string]any)
				_, hasValue := clause["value"]
				if clause["name"] == nil || clause["comparison_operator"] == nil || !hasValue {
					return opts, "Invalid metadata condition."
				}
			}
		}
		opts.MetadataCondition = common.ParseAndConvert(condition)
		if input := opts.MetadataCondition; input != nil && (len(input.Conditions) == 0 || !common.ValidMetaConditions(input.Conditions, input.Logic)) {
			return opts, "Invalid metadata condition."
		}
	}
	opts.Metadata, err = parseMetadataQuery(query)
	if err != nil {
		return opts, err.Error()
	}
	opts.EmptyMetadata, err = strconv.ParseBool(c.DefaultQuery("return_empty_metadata", "false"))
	if err != nil {
		return opts, "invalid return_empty_metadata"
	}
	for _, value := range opts.Metadata["empty_metadata"] {
		empty, err := strconv.ParseBool(value)
		if err != nil {
			return opts, "invalid empty_metadata"
		}
		opts.EmptyMetadata = opts.EmptyMetadata || empty
	}
	delete(opts.Metadata, "empty_metadata")
	return opts, ""
}

func parseMetadataQuery(values url.Values) (map[string][]string, error) {
	metadata := map[string][]string{}
	if raw := strings.TrimSpace(values.Get("metadata")); raw != "" {
		var parsed map[string]any
		decoder := json.NewDecoder(strings.NewReader(raw))
		decoder.UseNumber()
		if err := decoder.Decode(&parsed); err != nil || parsed == nil || decoder.Decode(new(any)) != io.EOF {
			return nil, fmt.Errorf("metadata must be a JSON object")
		}
		for key, value := range parsed {
			items, err := interfaceToStringSlice(value)
			if err != nil {
				return nil, err
			}
			if len(items) > 0 {
				metadata[key] = items
			}
		}
	}
	for key, vals := range values {
		if !strings.HasPrefix(key, "metadata[") {
			continue
		}
		name := strings.TrimSuffix(strings.TrimPrefix(key, "metadata["), "[]")
		name, ok := strings.CutSuffix(name, "]")
		if !ok || name == "" || strings.ContainsAny(name, "[]") {
			return nil, fmt.Errorf("invalid metadata key")
		}
		for _, value := range vals {
			if label := strings.TrimSpace(value); label != "" {
				metadata[name] = append(metadata[name], label)
			}
		}
	}
	return metadata, nil
}

func interfaceToStringSlice(value any) ([]string, error) {
	items, ok := value.([]any)
	if !ok {
		items = []any{value}
	}
	out := make([]string, 0, len(items))
	for _, item := range items {
		switch item.(type) {
		case nil:
			continue
		case string, json.Number, bool:
			if label := strings.TrimSpace(fmt.Sprint(item)); label != "" {
				out = append(out, label)
			}
		default:
			return nil, fmt.Errorf("metadata values must be scalars or arrays of scalars")
		}
	}
	return out, nil
}

func queryValues(c *gin.Context, names ...string) []string {
	values := make([]string, 0)
	for _, name := range names {
		values = append(values, c.QueryArray(name)...)
		values = append(values, c.QueryArray(name+"[]")...)
	}
	out := make([]string, 0, len(values))
	for _, value := range values {
		if trimmed := strings.TrimSpace(value); trimmed != "" {
			out = append(out, trimmed)
		}
	}
	return out
}

func normalizeRunStatusFilter(statuses []string) ([]string, []string) {
	if len(statuses) == 0 {
		return nil, nil
	}
	statusTextToNumeric := map[string]string{
		"UNSTART":  string(entity.TaskStatusUnstart),
		"RUNNING":  string(entity.TaskStatusRunning),
		"CANCEL":   string(entity.TaskStatusCancel),
		"DONE":     string(entity.TaskStatusDone),
		"FAIL":     string(entity.TaskStatusFail),
		"SCHEDULE": string(entity.TaskStatusSchedule),
	}
	validStatuses := map[string]bool{
		string(entity.TaskStatusUnstart):  true,
		string(entity.TaskStatusRunning):  true,
		string(entity.TaskStatusCancel):   true,
		string(entity.TaskStatusDone):     true,
		string(entity.TaskStatusFail):     true,
		string(entity.TaskStatusSchedule): true,
	}
	out := make([]string, 0, len(statuses))
	var invalid []string
	for _, status := range statuses {
		normalized := statusTextToNumeric[strings.ToUpper(status)]
		if normalized == "" {
			normalized = status
		}
		if !validStatuses[normalized] {
			invalid = append(invalid, status)
			continue
		}
		out = append(out, normalized)
	}
	return out, invalid
}
