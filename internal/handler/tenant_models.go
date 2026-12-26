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
	filters := append(c.QueryArray("model_type"), c.QueryArray("type")...)
	if len(filters) > 1 {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "ambiguous model type")
		return
	}
	var modelType string
	if len(filters) == 1 {
		modelType = filters[0]
	}
	page, ok := inventoryPageFromRequest(c)
	if !ok {
		return
	}
	active, ok := inventoryFlag(c, "active")
	if !ok {
		return
	}
	var rows []map[string]any
	var err error
	if page.size > 0 {
		rows, err = h.modelProviderService.ListRegisteredModels(c.Request.Context(), user.ID, modelType, c.Query("owner_tenant_id"), active)
	} else {
		rows, err = h.modelProviderService.ListTenantModels(c.Request.Context(), user.ID, modelType, c.Query("owner_tenant_id"))
	}
	if errors.Is(err, service.ErrModelInventoryDenied) {
		common.ResponseWithCodeData(c, common.CodePermissionError, nil, "model inventory unavailable")
		return
	}
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeNotFound, nil, "model inventory unavailable")
		return
	}
	page.respond(c, rows)
}
