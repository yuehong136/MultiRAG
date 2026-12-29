package handler

import (
	"errors"
	"net/http"

	"github.com/gin-gonic/gin"
	"gorm.io/gorm"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/service"
)

type compilationAction func(*gin.Context, *gorm.DB, string) (any, error)

func compilationRoute(action compilationAction) gin.HandlerFunc {
	return func(c *gin.Context) {
		c.Header("Cache-Control", "private, no-store")
		user, code, _ := GetUser(c)
		status, message := http.StatusOK, ""
		var data any
		switch {
		case code != common.CodeSuccess || user == nil || user.ID == "":
			status, message = http.StatusUnauthorized, "Authentication required"
		case dao.DB == nil:
			status, message = http.StatusServiceUnavailable, "Compilation service unavailable"
		default:
			var err error
			data, err = action(c, dao.DB.WithContext(c.Request.Context()), user.ID)
			if err != nil {
				data = nil
				var failure *service.CompilationError
				if errors.As(err, &failure) {
					status, message = failure.Status, failure.Message
				} else {
					status, message = http.StatusServiceUnavailable, "Compilation operation failed"
				}
			}
		}
		if c.Request.Method == http.MethodHead {
			c.Status(status)
			return
		}
		if status != http.StatusOK {
			common.ResponseWithHttpCodeData(c, status, common.ErrorCode(status), nil, message)
			return
		}
		common.ResponseWithCodeData(c, common.CodeSuccess, data, "")
	}
}

func RegisterCompilationTemplateRoutes(v1 *gin.RouterGroup) {
	for _, resource := range []string{"builtins", "wiki-presets"} {
		v1.GET("/compilation-templates/"+resource, compilationRoute(func(c *gin.Context, db *gorm.DB, tenant string) (any, error) {
			return service.CompilationCatalog(c.Request.Context(), db, tenant, resource == "wiki-presets")
		}))
	}
	registerCompilationGroups(v1)
}
