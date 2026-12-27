package handler

import (
	datasetsvc "multirag/internal/service/dataset"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
)

func (h *DatasetsHandler) UpdateDocumentMetadataConfig(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	var req datasetsvc.DocumentMetadataConfigRequest
	if err := bindExactObjectJSON(c, &req, "metadata"); err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid document metadata configuration.")
		return
	}
	result, code, err := h.datasetsService.UpdateDocumentMetadataConfig(c.Request.Context(), user.ID, c.Param("dataset_id"), c.Param("document_id"), req)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "success")
}
