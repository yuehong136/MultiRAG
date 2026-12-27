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
	registry := builtinRegistry(c)
	if registry == nil {
		return
	}
	items := registry.List()
	for i := range items.BuiltinPipelines {
		row := &items.BuiltinPipelines[i]
		row.Enabled = service.ParserEnabled(row.ParserID)
	}
	common.SuccessWithData(c, items, "success")
}

// GetPipeline serves one public definition, never a tenant canvas.
func GetPipeline(c *gin.Context) {
	registry := builtinRegistry(c)
	if registry == nil {
		return
	}
	item, ok := registry.Get(c.Param("id"))
	if !ok {
		common.ErrorWithCode(c, common.CodeDataError, "pipeline not found")
		return
	}
	common.SuccessWithData(c, gin.H{"dsl": item.DSL}, "success")
}

func builtinRegistry(c *gin.Context) *pipeline.Registry {
	registry, err := pipeline.DefaultRegistry()
	if err != nil {
		common.Error("Failed to load builtin pipeline catalog", err)
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, "Builtin pipeline catalog unavailable")
		return nil
	}
	return registry
}
