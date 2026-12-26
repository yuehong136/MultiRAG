package handler

import (
	"net/http"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/ingestion/pipeline"
	"multirag/internal/service"
)

// ListPipelines serves static builtins only. User canvases require tenant access.
func ListPipelines(c *gin.Context) {
	if kind := c.Query("type"); kind != "" && kind != "builtin" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Unsupported pipeline type")
		return
	}
	registry, err := pipeline.DefaultRegistry()
	if err != nil {
		common.Error("Failed to load builtin pipeline catalog", err)
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, "Builtin pipeline catalog unavailable")
		return
	}
	items := registry.List()
	for i := range items {
		items[i].Enabled = service.ParserEnabled(items[i].ParserID)
	}
	common.SuccessWithData(c, items, "success")
}
