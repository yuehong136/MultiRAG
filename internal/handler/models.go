package handler

import (
	"net/http"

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
		c.JSON(http.StatusUnauthorized, gin.H{"code": common.CodeUnauthorized, "message": "Authentication required"})
		return
	}
	page, size, err := common.CatalogPagination(c.Request.URL.RawQuery)
	if err != nil {
		jsonError(c, common.CodeBadRequest, "Invalid catalog pagination")
		return
	}
	models, total, err := h.modelProviderService.ListAllModels(page, size)
	if err != nil {
		jsonError(c, common.CodeServerError, "Model catalog unavailable")
		return
	}
	c.JSON(http.StatusOK, gin.H{"code": common.CodeSuccess, "data": models, "total": total, "message": "success"})
}

func (h *ModelHandler) ShowModel(c *gin.Context) {
	if user, code, _ := GetUser(c); code != common.CodeSuccess || user == nil {
		c.JSON(http.StatusUnauthorized, gin.H{"code": common.CodeUnauthorized, "message": "Authentication required"})
		return
	}
	name, err := common.CatalogModelName(c.Param("model_name"), c.Request.URL.RawQuery)
	if err != nil {
		jsonError(c, common.CodeBadRequest, "Model name required")
		return
	}
	model, err := h.modelProviderService.ShowModel(name)
	if err != nil {
		jsonError(c, common.CodeNotFound, "Model not found")
		return
	}
	jsonResponse(c, common.CodeSuccess, model, "success")
}
