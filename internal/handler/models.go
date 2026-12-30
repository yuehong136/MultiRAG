package handler

import (
	"net/http"
	"strings"

	"multirag/internal/common"
	"multirag/internal/service"

	"github.com/gin-gonic/gin"
)

// ModelHandler serves static metadata. Both routers must mount it behind their
// existing authentication middleware; it never resolves tenant model bindings.
type ModelHandler struct{ modelProviderService *service.ModelProviderService }

func NewModelHandler(models *service.ModelProviderService) *ModelHandler {
	return &ModelHandler{models}
}

func (h *ModelHandler) ListAllModels(c *gin.Context) {
	if user, code, _ := GetUser(c); code != common.CodeSuccess || user == nil {
		common.ResponseWithHttpCodeData(c, http.StatusUnauthorized, common.CodeUnauthorized, nil, "Authentication required")
		return
	}
	page, size, err := common.CatalogPagination(c.Request.URL.RawQuery)
	if err != nil || c.Request.ContentLength != 0 || len(c.Request.TransferEncoding) != 0 {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Invalid catalog pagination")
		return
	}
	models, total, err := h.modelProviderService.ListAllModels(page, size)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "Model catalog unavailable")
		return
	}
	c.JSON(http.StatusOK, gin.H{"code": common.CodeSuccess, "data": models, "total": total, "message": "success"})
}

func (h *ModelHandler) ShowModel(c *gin.Context) {
	if user, code, _ := GetUser(c); code != common.CodeSuccess || user == nil {
		common.ResponseWithHttpCodeData(c, http.StatusUnauthorized, common.CodeUnauthorized, nil, "Authentication required")
		return
	}
	// The wildcard includes its leading slash. Strip only that delimiter.
	name, err := common.DecodeFromBase64(strings.TrimPrefix(c.Param("model_name"), "/"))
	if err != nil || strings.TrimSpace(name) == "" || c.Request.URL.RawQuery != "" || c.Request.ContentLength != 0 || len(c.Request.TransferEncoding) != 0 {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Model name required")
		return
	}
	model, err := h.modelProviderService.ShowModel(name)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeNotFound, nil, "Model not found")
		return
	}
	common.SuccessWithData(c, model.CatalogDetail(), "success")
}
