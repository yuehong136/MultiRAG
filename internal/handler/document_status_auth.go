package handler

import (
	"net/http"
	"strings"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/server/local"
)

// DocumentStatusAuthMiddleware accepts the current Python web JWT as well as
// existing Go login/API tokens. The signed subject and current session identify the user.
// No tenant/user supplied by the status request is trusted.
func (h *AuthHandler) DocumentStatusAuthMiddleware() gin.HandlerFunc {
	return func(c *gin.Context) {
		raw := strings.TrimSpace(strings.TrimPrefix(c.GetHeader("Authorization"), "Bearer "))
		var user *entity.User
		var err error
		if strings.Count(raw, ".") == 2 {
			user, _, err = h.userService.GetUserByToken(c.Request.Context(), c.GetHeader("Authorization"))
		} else {
			user, _, err = h.userService.GetUserByAPIToken(c.Request.Context(), c.GetHeader("Authorization"))
		}
		valid := err == nil && user.CanSignIn()
		if valid {
			var memberships int64
			err = dao.DB.Table("t_ai_user_tenants AS membership").
				Joins("JOIN t_ai_tenants AS tenant ON tenant.id = membership.tenant_id").
				Where("membership.user_id = ? AND membership.tenant_id = ? AND membership.role = ? AND membership.status = ? AND tenant.status = ?", user.ID, user.ID, "owner", "1", "1").
				Count(&memberships).Error
			valid = err == nil && memberships == 1
		}
		if !valid {
			c.AbortWithStatusJSON(http.StatusUnauthorized, gin.H{"code": common.CodeAuthenticationError, "message": "Invalid access token"})
			return
		}
		if user.IsSuperuser != nil && *user.IsSuperuser {
			c.AbortWithStatusJSON(http.StatusForbidden, gin.H{"code": common.CodeForbidden, "message": "Super user shouldn't access the URL"})
			return
		}
		if !local.IsAdminAvailable() {
			c.AbortWithStatusJSON(http.StatusServiceUnavailable, gin.H{"code": common.CodeUnauthorized, "message": "Server unavailable"})
			return
		}
		c.Set("user", user)
		c.Set("user_id", user.ID)
		c.Set("email", user.Email)
		c.Next()
	}
}
