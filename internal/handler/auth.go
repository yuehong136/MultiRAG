//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package handler

import (
	"context"
	"fmt"
	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/server/local"
	"multirag/internal/service"
	"net/http"
	"strings"

	"github.com/gin-gonic/gin"
)

// AuthHandler auth handler
type AuthHandler struct {
	userService userTokenResolver
}

// NewAuthHandler create auth handler
func NewAuthHandler() *AuthHandler {
	return &AuthHandler{
		userService: service.NewUserService(),
	}
}

// AuthMiddleware JWT auth middleware
// Validates that the user is authenticated and is a superuser (admin)
func (h *AuthHandler) AuthMiddleware() gin.HandlerFunc {
	return func(c *gin.Context) {
		// The logout handler records authenticated requests. Authentication
		// failures stop here, before the handler can see them.
		if c.Request.Method == http.MethodPost && c.FullPath() == "/api/v1/auth/logout" {
			audit := startAuthOperation("logout")
			defer func() {
				if c.IsAborted() && c.GetString("user_id") == "" {
					audit.code = common.CodeUnauthorized
					if c.Writer.Status() == http.StatusForbidden {
						audit.code = common.CodeForbidden
					}
					audit.finish(c)
				}
			}()
		}
		upload := c.Request.Method == http.MethodPost && c.FullPath() == "/api/v1/agents/:agent_id/upload"
		attachment := c.Request.Method == http.MethodGet && c.FullPath() == "/api/v1/agents/attachments/:attachment_id/download"
		if attachment {
			c.Header("Cache-Control", "no-store")
			c.Header("X-Content-Type-Options", "nosniff")
		}
		token := c.GetHeader("Authorization")
		if token == "" || len(c.Request.Header.Values("Authorization")) != 1 {
			common.ResponseWithHttpCodeData(c, http.StatusUnauthorized, common.CodeUnauthorized, nil, "Missing Authorization header")
			c.Abort()
			return
		}

		if attachment || upload {
			parts := strings.Fields(token)
			if len(parts) != 2 || !strings.EqualFold(parts[0], "Bearer") || strings.Contains(parts[1], ",") {
				common.ResponseWithHttpCodeData(c, http.StatusUnauthorized, common.CodeUnauthorized, nil, "Invalid access token")
				c.Abort()
				return
			}
		}

		// Get user by access token; fall back to API token authentication
		authViaAPIToken := false
		user, code, err := h.userService.GetUserByToken(c.Request.Context(), token)
		if err != nil || code != common.CodeSuccess || user == nil || user.ID == "" {
			authViaAPIToken = true
			user, code, err = h.userService.GetUserByAPIToken(c.Request.Context(), token)
			// Scope beta credentials to these two exact file routes. The
			// upload authorizes its path owner before parsing multipart data.
			if (attachment || upload) && (err != nil || code != common.CodeSuccess || user == nil) {
				agentID := c.Param("agent_id")
				if attachment {
					query := c.Request.URL.Query()
					if len(query["agent_id"]) == 1 && len(query["session_id"]) == 1 && query.Get("session_id") != "" {
						agentID = query.Get("agent_id")
					}
				}
				if agentID != "" {
					user, code, err = h.userService.GetUserByBotToken(c.Request.Context(), token, "", agentID)
					if err == nil && code == common.CodeSuccess && user != nil {
						c.Set("bot_beta", true)
						authViaAPIToken = false
					}
				}
			}
			if err != nil || code != common.CodeSuccess || user == nil || user.ID == "" {
				common.ResponseWithHttpCodeData(c, http.StatusUnauthorized, common.CodeUnauthorized, nil, "Invalid access token")
				c.Abort()
				return
			}
		}

		if user.IsSuperuser != nil && *user.IsSuperuser {
			common.ResponseWithHttpCodeData(c, http.StatusForbidden, common.CodeForbidden, nil, "Super user shouldn't access the URL")
			c.Abort()
			return
		}

		if !local.IsAdminAvailable() {
			license := local.GetAdminStatus()
			errMsg := fmt.Sprintf("server license %s", license.Reason)
			common.Warn(errMsg)
			common.ResponseWithHttpCodeData(c, http.StatusServiceUnavailable, common.CodeUnauthorized, "No", errMsg)
			c.Abort()
			return
		}

		c.Set("user", user)
		c.Set("user_id", user.ID)
		c.Set("email", user.Email)
		c.Set("auth_via_api_token", authViaAPIToken)
		c.Next()
	}
}

// SystemAdminMiddleware protects process-wide settings on the API listener.
// A tenant API key cannot confer administrative access.
func (h *AuthHandler) SystemAdminMiddleware() gin.HandlerFunc {
	return func(c *gin.Context) {
		c.Header("Cache-Control", "no-store")
		token := c.GetHeader("Authorization")
		if token == "" {
			c.AbortWithStatusJSON(http.StatusUnauthorized, gin.H{"code": common.CodeUnauthorized, "message": "Authentication required"})
			return
		}
		user, _, err := h.userService.GetUserByToken(c.Request.Context(), token)
		if err != nil || user == nil {
			c.AbortWithStatusJSON(http.StatusUnauthorized, gin.H{"code": common.CodeUnauthorized, "message": "Invalid session"})
			return
		}
		if user.IsSuperuser == nil || !*user.IsSuperuser {
			c.AbortWithStatusJSON(http.StatusForbidden, gin.H{"code": common.CodeForbidden, "message": "Administrator required"})
			return
		}
		if !local.IsAdminAvailable() {
			c.AbortWithStatusJSON(http.StatusServiceUnavailable, gin.H{"code": common.CodeUnauthorized, "message": "Administrator unavailable"})
			return
		}
		c.Set("user", user)
		c.Set("user_id", user.ID)
		c.Set("email", user.Email)
		c.Next()
	}
}

type userTokenResolver interface {
	GetUserByToken(ctx context.Context, authorization string) (*entity.User, common.ErrorCode, error)
	GetUserByAPIToken(ctx context.Context, authorization string) (*entity.User, common.ErrorCode, error)
	GetUserByBotToken(ctx context.Context, authorization, dialogID, agentID string) (*entity.User, common.ErrorCode, error)
}

// BetaAuthMiddleware accepts a signed user session or the bot's beta credential.
// Regular SDK keys and search-only links cannot grant access to shared bots.
func (h *AuthHandler) BetaAuthMiddleware() gin.HandlerFunc {
	return func(c *gin.Context) {
		c.Header("Cache-Control", "no-store")
		auth := c.GetHeader("Authorization")
		if auth == "" || len(c.Request.Header.Values("Authorization")) != 1 {
			common.ResponseWithCodeData(c, common.CodeDataError, nil, "Authorization is not valid!")
			c.Abort()
			return
		}
		u, code, err := h.userService.GetUserByToken(c.Request.Context(), auth)
		if err != nil || code != common.CodeSuccess {
			u, code, err = h.userService.GetUserByBotToken(c.Request.Context(), auth, c.Param("dialog_id"), c.Param("agent_id"))
			if err == nil && code == common.CodeSuccess {
				c.Set("bot_beta", true)
			}
		}
		if err != nil || code != common.CodeSuccess || u == nil || u.ID == "" || u.IsSuperuser != nil && *u.IsSuperuser {
			common.ResponseWithCodeData(c, common.CodeDataError, nil, "Authorization is not valid!")
			c.Abort()
			return
		}
		c.Set("user", u)
		c.Set("user_id", u.ID)
		c.Next()
	}
}

// SharedReadAuthMiddleware accepts an unbound tenant beta credential only on
// registered read/search routes. Keep the original signed-session and SDK
// policies, including the stricter preview checks, on their respective paths.
func (h *AuthHandler) SharedReadAuthMiddleware(account gin.HandlerFunc) gin.HandlerFunc {
	return func(c *gin.Context) {
		c.Header("Cache-Control", "no-store")
		auth := c.GetHeader("Authorization")
		parts := strings.Fields(auth)
		if len(c.Request.Header.Values("Authorization")) != 1 || len(parts) == 0 || len(parts) > 2 || len(parts) == 2 && !strings.EqualFold(parts[0], "Bearer") {
			c.AbortWithStatusJSON(http.StatusUnauthorized, gin.H{"code": common.CodeUnauthorized, "message": "Invalid credentials"})
			return
		}
		if len(parts) == 2 && strings.Count(parts[1], ".") != 2 {
			user, code, err := h.userService.GetUserByBotToken(c.Request.Context(), auth, "", "")
			if err == nil && code == common.CodeSuccess && user != nil && user.ID != "" {
				if user.IsSuperuser != nil && *user.IsSuperuser || !local.IsAdminAvailable() {
					c.AbortWithStatusJSON(http.StatusForbidden, gin.H{"code": common.CodeForbidden, "message": "Access denied"})
					return
				}
				c.Request = c.Request.WithContext(service.WithSharedReader(c.Request.Context(), user.ID))
				c.Set("user", user)
				c.Set("user_id", user.ID)
				c.Set("email", user.Email)
				c.Next()
				return
			}
		}
		account(c)
	}
}
