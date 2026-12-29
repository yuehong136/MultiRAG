package handler

import (
	"net/http"

	"github.com/gin-gonic/gin"
	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/service"
)

func invalidCompilationRequest(message string) error {
	return &service.CompilationError{Status: http.StatusUnprocessableEntity, Message: message}
}

func registerCompilationGroups(v1 *gin.RouterGroup) {
	groups := v1.Group("/compilation-template-groups")
	groups.GET("", compilationRoute(func(c *gin.Context, db *gorm.DB, tenant string) (any, error) {
		query := c.Request.URL.Query()
		page, size, err := common.ParsePagination(query)
		if err != nil {
			return nil, invalidCompilationRequest(err.Error())
		}
		for _, field := range []string{"scope", "orderby", "desc", "keywords"} {
			if len(query[field]) > 1 {
				return nil, invalidCompilationRequest("Duplicate group filter")
			}
		}
		if query.Has("desc") && query.Get("desc") != "true" && query.Get("desc") != "false" {
			return nil, invalidCompilationRequest("Expected a boolean desc")
		}
		return service.ListCompilationGroups(c.Request.Context(), db, tenant, dao.CompilationGroupQuery{
			Page: page, PageSize: size, Keywords: query.Get("keywords"), Scope: query.Get("scope"), OrderBy: query.Get("orderby"), Desc: query.Get("desc") != "false",
		})
	}))
	groups.GET("/:group_id", compilationRoute(func(c *gin.Context, db *gorm.DB, tenant string) (any, error) {
		return service.CompilationGroup(c.Request.Context(), db, tenant, c.Param("group_id"))
	}))
	save := compilationRoute(func(c *gin.Context, db *gorm.DB, tenant string) (any, error) {
		var body service.CompilationGroupInput
		if err := bindObjectJSON(c, &body); err != nil {
			return nil, invalidCompilationRequest("Invalid template group request")
		}
		return service.SaveCompilationGroup(c.Request.Context(), db, tenant, c.Param("group_id"), body)
	})
	groups.POST("", save)
	groups.PUT("/:group_id", save)
	groups.DELETE("/:group_id", compilationRoute(func(c *gin.Context, db *gorm.DB, tenant string) (any, error) {
		return service.DeleteCompilationGroup(c.Request.Context(), db, tenant, c.Param("group_id"))
	}))
}
