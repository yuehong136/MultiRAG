package handler

import (
	docsvc "multirag/internal/service/document"

	"encoding/json"
	"errors"
	"strings"

	"multirag/internal/common"
	"multirag/internal/service"

	"github.com/gin-gonic/gin"
)

func (h *DocumentHandler) StopParseDocuments(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	datasetID := c.Param("dataset_id")
	if datasetID == "" || strings.TrimSpace(datasetID) != datasetID {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "dataset_id is required")
		return
	}
	fields, err := objectRequest(c)
	var ids []string
	if err == nil {
		raw, ok := fields["document_ids"]
		if !ok || json.Unmarshal(raw, &ids) != nil {
			err = docsvc.ErrInvalidDocumentStopRequest
		}
	}
	if err != nil || ids == nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "document_ids must be a nonempty array of document IDs")
		return
	}
	if len(ids) == 0 {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "`document_ids` is required")
		return
	}
	count, err := h.documentService.StopParseDocuments(c.Request.Context(), datasetID, user.ID, ids)
	if err != nil {
		code = common.CodeServerError
		if errors.Is(err, docsvc.ErrDocumentDeleteForbidden) || errors.Is(err, service.ErrTaskForbidden) {
			code = common.CodeForbidden
		}
		if errors.Is(err, docsvc.ErrDocumentStopInactive) {
			code = common.CodeDataError
		}
		if errors.Is(err, docsvc.ErrInvalidDocumentStopRequest) {
			code = common.CodeBadRequest
		}
		common.ResponseWithCodeData(c, code, nil, "Unable to accept document cancellation")
		return
	}
	common.SuccessWithData(c, gin.H{"success_count": count}, "success")
}
