package handler

import (
	"github.com/gin-gonic/gin"
	"multirag/internal/common"
)

func (h *ProviderHandler) ListTenantModels(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	rows, err := h.modelProviderService.ListTenantModels(c.Request.Context(), user.ID, c.Query("type"))
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeNotFound, nil, "model inventory unavailable")
		return
	}
	common.SuccessWithData(c, rows, "success")
}
