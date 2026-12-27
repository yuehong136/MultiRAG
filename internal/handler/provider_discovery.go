package handler

import (
	"net/url"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/service"
)

// DiscoverProviderModels lists a draft endpoint without persisting credentials.
func (h *ProviderHandler) DiscoverProviderModels(c *gin.Context) {
	c.Header("Cache-Control", "no-store")
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	query, err := url.ParseQuery(c.Request.URL.RawQuery)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Invalid discovery options.")
		return
	}
	for key := range query {
		if key != "page" && key != "page_size" {
			common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Invalid discovery options.")
			return
		}
	}
	page, ok := inventoryPageFromRequest(c)
	if !ok {
		return
	}
	if page.size == 0 {
		page = inventoryPage{number: 1, size: 100}
	}
	var req service.ProviderDiscoveryRequest
	if bindExactObjectJSON(c, &req, "api_key", "base_url", "region") != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid discovery payload.")
		return
	}
	rows, code := h.modelProviderService.DiscoverProviderModels(c.Request.Context(), user.ID, c.Param("provider_name"), req)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, "Provider model discovery unavailable.")
		return
	}
	page.respond(c, rows)
}
