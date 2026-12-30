package handler

import (
	"bytes"
	"encoding/json"
	"errors"
	"strings"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	docsvc "multirag/internal/service/document"
)

func (h *DocumentHandler) DeleteDocuments(c *gin.Context) {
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
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Invalid document deletion request")
		return
	}
	for key := range fields {
		if key != "ids" && key != "delete_all" {
			common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Invalid document deletion request")
			return
		}
	}
	var ids []string
	raw, hasIDs := fields["ids"]
	if hasIDs {
		if bytes.Equal(bytes.TrimSpace(raw), []byte("null")) || json.Unmarshal(raw, &ids) != nil || ids == nil {
			common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "ids must be an array")
			return
		}
	}
	deleteAll := false
	if raw, ok := fields["delete_all"]; ok {
		if bytes.Equal(bytes.TrimSpace(raw), []byte("null")) || json.Unmarshal(raw, &deleteAll) != nil {
			common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "delete_all must be boolean")
			return
		}
	}
	if deleteAll && hasIDs {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "should not provide both ids and delete_all")
		return
	}
	if !deleteAll && len(ids) == 0 {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "should either provide doc ids or set delete_all(true)")
		return
	}
	seen := make(map[string]struct{}, len(ids))
	for _, id := range ids {
		if _, duplicate := seen[id]; duplicate {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Duplicate document ids.")
			return
		}
		seen[id] = struct{}{}
	}
	deleted, err := h.documentService.DeleteDocuments(c.Request.Context(), datasetID, user.ID, ids, deleteAll)
	if err != nil {
		code = common.CodeServerError
		if errors.Is(err, docsvc.ErrDocumentDeleteForbidden) {
			code = common.CodeForbidden
		}
		if errors.Is(err, docsvc.ErrInvalidDocumentDeleteRequest) {
			code = common.CodeBadRequest
		}
		if deleted > 0 {
			common.ResponseWithCodeData(c, code, gin.H{"deleted": deleted}, "Documents deleted; cleanup confirmation is incomplete")
			return
		}
		common.ResponseWithCodeData(c, code, nil, "Unable to delete documents; canceled documents remain available for retry")
		return
	}
	common.SuccessWithData(c, gin.H{"deleted": deleted}, "success")
}
