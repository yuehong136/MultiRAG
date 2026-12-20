package handler

import (
	"errors"
	"strings"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/service"
)

func (h *ProviderHandler) ListTenantModels(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	owners := c.QueryArray("owner_tenant_id")
	if len(owners) > 1 || (len(owners) == 1 && strings.TrimSpace(owners[0]) == "") {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "invalid owner tenant")
		return
	}
	rows, err := h.modelProviderService.ListTenantModels(c.Request.Context(), user.ID, c.Query("type"), c.Query("owner_tenant_id"))
	if errors.Is(err, service.ErrModelInventoryDenied) {
		common.ResponseWithCodeData(c, common.CodePermissionError, nil, "model inventory unavailable")
		return
	}
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeNotFound, nil, "model inventory unavailable")
		return
	}
	common.SuccessWithData(c, rows, "success")
}
