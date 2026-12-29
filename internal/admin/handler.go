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

package admin

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/engine"
	"multirag/internal/engine/redis"
	"multirag/internal/entity/models"
	"multirag/internal/handler"
	"multirag/internal/server"
	"multirag/internal/service"
	"multirag/internal/storage"
	"multirag/internal/utility"
	"net/http"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/gin-gonic/gin"
)

// Common errors
var (
	ErrUserNotFound = errors.New("user not found")
)

// Handler admin handler
type Handler struct {
	catalog     *models.ProviderManager
	pullMu      sync.Mutex
	service     *Service
	userService *service.UserService
}

// NewHandler create admin handler
func NewHandler(svc *Service) *Handler {
	return NewHandlerWithCatalog(svc, dao.GetModelProviderManager())
}
func NewHandlerWithCatalog(svc *Service, catalog *models.ProviderManager) *Handler {
	// Bind this handler's catalog once, without changing other users of svc.
	bound := *svc
	bound.modelCatalog = service.NewModelProviderServiceWithCatalog(catalog, nil)
	return &Handler{catalog: catalog,
		service:     &bound,
		userService: service.NewUserService(),
	}
}

// ErrorResponse error response
type ErrorResponse struct {
	Code    int    `json:"code"`
	Message string `json:"message"`
}

// Healthz to get system health
func (h *Handler) Healthz(c *gin.Context) {
	result, allOK := service.GetComponentsHealthz(c.Request.Context())
	if allOK {
		c.JSON(http.StatusOK, gin.H{
			"code": 0,
			"data": result,
		})
	} else {
		c.JSON(http.StatusInternalServerError, gin.H{
			"code": common.CodeServerError,
			"data": result,
		})
	}
}

// Live endpoint
func (h *Handler) Live(c *gin.Context) {
	common.SuccessNoData(c, "")
}

// Ping ping endpoint
func (h *Handler) Ping(c *gin.Context) {
	common.SuccessNoData(c, "PONG")
}

// Login handle admin login
// @Summary Admin Login
// @Description Admin login verification using email, only superuser can login
// @Tags admin
// @Accept json
// @Produce json
// @Param request body service.EmailLoginRequest true "login info with email"
// @Success 200 {object} map[string]interface{}
// @Router /admin/login [post]
func (h *Handler) Login(c *gin.Context) {
	var req service.EmailLoginRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	user, code, err := h.userService.LoginAdmin(c.Request.Context(), &req)
	if err != nil {
		// A failed database lookup may contain SQL or credential values.
		if code >= common.CodeServerError {
			common.ErrorWithCode(c, code, code.Message())
			return
		}
		common.ErrorWithCode(c, code, err.Error())
		return
	}

	// Check if user is superuser (admin)
	if user.IsSuperuser == nil || !*user.IsSuperuser {
		common.ErrorWithCode(c, common.CodeForbidden, "Only superuser can login admin system")
		return
	}

	secretKey := server.GetSecretKey()
	authToken, err := utility.SignUserJWT(user.ID, secretKey, user.AccessToken)
	if err != nil {
		common.ErrorWithCode(c, common.CodeServerError, fmt.Sprintf("Failed to generate auth token: %s", err.Error()))
		return
	}

	// Set Authorization header with access_token
	c.Header("Authorization", authToken)
	// Set CORS headers
	c.Header("Access-Control-Allow-Origin", "*")
	c.Header("Access-Control-Allow-Methods", "*")
	c.Header("Access-Control-Allow-Headers", "*")
	c.Header("Access-Control-Expose-Headers", "Authorization")

	common.SuccessWithData(c, user, "Welcome back!")
}

// Logout handle logout
func (h *Handler) Logout(c *gin.Context) {
	user, exists := c.Get("user")
	if !exists {
		common.ResponseWithHttpCodeData(c, http.StatusUnauthorized, common.CodeUnauthorized, nil, "Not authenticated")
		return
	}

	if err := h.service.Logout(c.Request.Context(), user); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessNoData(c, "Logout successful")
}

// AuthCheck check admin auth
func (h *Handler) AuthCheck(c *gin.Context) {
	common.SuccessNoData(c, "Admin is authorized")
}

// ListTasks returns ingestion task summaries for authenticated administrators.
func (h *Handler) ListTasks(c *gin.Context) {
	tasks, err := h.service.ListTasks(c.Request.Context())
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, common.CodeServerError.Message())
		return
	}
	common.SuccessWithData(c, tasks, "Get all tasks")
}

// ListUsers accepts zero-based pages. The CLI and the administration UI
// use the complete list when pagination is omitted.
func (h *Handler) ListUsers(c *gin.Context) {
	filter, err := parseUserList(c)
	if errors.Is(err, errEnterpriseUserFilter) {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}
	users, err := h.service.ListUsers(c.Request.Context(), filter)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, "Could not list users")
		return
	}
	common.SuccessWithData(c, users, "List users")
}

var errEnterpriseUserFilter = errors.New("enterprise user filtering is not supported")

func parseUserList(c *gin.Context) (dao.UserListFilter, error) {
	var filter dao.UserListFilter
	if c.Request.ContentLength != 0 {
		return filter, errors.New("user filters must be supplied in the query string")
	}
	for _, key := range []string{"keyword", "status", "order", "sort", "role", "plan"} {
		if len(c.QueryArray(key)) > 1 {
			return filter, fmt.Errorf("duplicate %s", key)
		}
	}
	page, err := common.NonnegativeQueryInt(c, "page", 0)
	if err != nil {
		return filter, err
	}
	if c.QueryArray("page") != nil || c.QueryArray("page_size") != nil {
		size, err := common.NonnegativeQueryInt(c, "page_size", 10)
		if err != nil || size == 0 || page > math.MaxInt/size {
			return filter, errors.New("invalid page size or offset")
		}
		filter.Limit, filter.Offset = size, page*size
	}
	enterprise := c.Query("role") != "" || c.Query("plan") != ""
	for _, key := range []string{"top", "days", "quota"} {
		value, err := common.NonnegativeQueryInt(c, key, 0)
		if err != nil {
			return filter, err
		}
		if key == "quota" && value > 100 {
			return filter, errors.New("quota must be at most 100")
		}
		enterprise = enterprise || len(c.QueryArray(key)) > 0
	}
	if enterprise {
		return filter, errEnterpriseUserFilter
	}
	filter.Keyword = strings.TrimSpace(c.Query("keyword"))
	switch strings.ToLower(c.Query("status")) {
	case "", "all":
	case "active", "1", "true":
		active := true
		filter.Active = &active
	case "inactive", "0", "false":
		active := false
		filter.Active = &active
	default:
		return filter, errors.New("invalid user status")
	}
	switch strings.ToLower(c.Query("sort")) {
	case "", "asc", "ascending":
	case "desc", "descending":
		filter.Desc = true
	default:
		return filter, errors.New("invalid sort direction")
	}
	filter.Order = strings.ToLower(c.Query("order"))
	switch filter.Order {
	case "":
		filter.Order = "email"
	case "email", "nickname", "id", "create_date", "create_time", "last_login_time", "is_active", "is_superuser":
	case "status":
		filter.Order = "is_active"
	case "documents", "storage", "index", "quota":
		return filter, errEnterpriseUserFilter
	default:
		return filter, errors.New("invalid user order")
	}
	return filter, nil
}

// CreateUserHTTPRequest create user request
type CreateUserHTTPRequest struct {
	Username string `json:"username" binding:"required"`
	Password string `json:"password" binding:"required"`
	Role     string `json:"role"`
}

// CreateUser handle create user
func (h *Handler) CreateUser(c *gin.Context) {
	var req CreateUserHTTPRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username and password are required")
		return
	}

	if req.Role == "" {
		req.Role = "user"
	}

	userInfo, err := h.service.CreateUser(c.Request.Context(), req.Username, req.Password, req.Role)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, userInfo, "User created successfully")
}

// GetUser handle get user
func (h *Handler) GetUser(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	userDetails, err := h.service.GetUserDetails(username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, userDetails, "")
}

// DeleteUser handle delete user
func (h *Handler) DeleteUser(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	result, err := h.service.DeleteUser(c.Request.Context(), username)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	detailsMsg := "Successfully deleted user. Details:\n"
	for _, detail := range result.DeletedDetails {
		detailsMsg += detail + "\n"
	}

	common.SuccessNoData(c, detailsMsg)
}

// ChangePasswordHTTPRequest change password request
type ChangePasswordHTTPRequest struct {
	NewPassword string `json:"new_password" binding:"required"`
}

// ChangePassword handle change password
func (h *Handler) ChangePassword(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	var req ChangePasswordHTTPRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "New password is required")
		return
	}

	if err := h.service.ChangePassword(c.Request.Context(), username, req.NewPassword); err != nil {
		if errors.Is(err, errExternalPasswordReset) {
			common.ResponseWithHttpCodeData(c, http.StatusConflict, common.CodeConflict, nil, err.Error())
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessNoData(c, "Password updated successfully")
}

// UpdateActivateStatusHTTPRequest update activate status request
type UpdateActivateStatusHTTPRequest struct {
	ActivateStatus string `json:"activate_status" binding:"required"`
}

// UpdateUserActivateStatus handle update user activate status
func (h *Handler) UpdateUserActivateStatus(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	var req UpdateActivateStatusHTTPRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Activation status is required")
		return
	}

	if req.ActivateStatus != "on" && req.ActivateStatus != "off" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Activation status must be 'on' or 'off'")
		return
	}

	isActive := req.ActivateStatus == "on"
	if err := h.service.UpdateUserActivateStatus(c.Request.Context(), username, isActive); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessNoData(c, "Activation status updated")
}

// GrantAdmin handle grant admin role
func (h *Handler) GrantAdmin(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	// Get current user email from context
	email, _ := c.Get("email")
	if email != nil && email.(string) == username {
		common.ResponseWithHttpCodeData(c, http.StatusConflict, common.CodeConflict, nil, "can't grant current user: "+username)
		return
	}

	if err := h.service.GrantAdmin(c.Request.Context(), username); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessNoData(c, "Admin role granted")
}

// RevokeAdmin handle revoke admin role
func (h *Handler) RevokeAdmin(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	// Get current user email from context
	email, _ := c.Get("email")
	if email != nil && email.(string) == username {
		common.ResponseWithHttpCodeData(c, http.StatusConflict, common.CodeConflict, nil, "can't revoke current user: "+username)
		return
	}

	if err := h.service.RevokeAdmin(c.Request.Context(), username); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessNoData(c, "Admin role revoked")
}

// ListUserAPITokens handle get user API tokens
func (h *Handler) ListUserAPITokens(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	apiTokens, err := h.service.ListUserAPITokens(c.Request.Context(), username)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, apiTokens, "Get user API tokens")
}

// GenerateUserAPIToken handle generate user API token
func (h *Handler) GenerateUserAPIToken(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	apiToken, err := h.service.GenerateUserAPIToken(c.Request.Context(), username)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, apiToken, "API token generated successfully")
}

// DeleteUserAPIToken handle delete user API token
func (h *Handler) DeleteUserAPIToken(c *gin.Context) {
	username := c.Param("username")
	key := c.Param("token")
	if username == "" || key == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username and token are required")
		return
	}

	if err := h.service.DeleteUserAPIToken(c.Request.Context(), username, key); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, err.Error())
		return
	}

	common.SuccessNoData(c, "API token deleted successfully")
}

// GetServices handle get all services
func (h *Handler) GetServices(c *gin.Context) {
	services, err := h.service.ListServices(c.Request.Context())
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, services, "Get all services")
}

// GetServicesByType handle get services by type
func (h *Handler) GetServicesByType(c *gin.Context) {
	serviceType := c.Param("service_type")
	if serviceType == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Service type is required")
		return
	}

	services, err := h.service.GetServicesByType(c.Request.Context(), serviceType)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, services, "")
}

// GetService handle get service details
func (h *Handler) GetService(c *gin.Context) {
	serviceID := c.Param("service_id")
	if serviceID == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Service ID is required")
		return
	}

	// Get all services and find the one with matching ID
	rows, err := server.GetAllConfigs()
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, "Service configuration unavailable")
		return
	}
	allConfigs := visibleServiceConfigs(rows)

	var targetService map[string]interface{}
	for _, config := range allConfigs {
		if id, ok := config["id"]; ok {
			if strconv.Itoa(id.(int)) == serviceID {
				targetService = config
				break
			}
		}
	}

	if targetService == nil {
		for _, info := range heartbeatServices(len(allConfigs)) {
			if strconv.Itoa(info["id"].(int)) == serviceID {
				common.SuccessWithData(c, info, "")
				return
			}
		}
		common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "Service not found")
		return
	}

	serviceStatus, err := h.service.GetServiceDetails(c.Request.Context(), targetService)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	if targetService["service_type"] == "file_store" {
		serviceStatus["id"] = targetService["id"]
	}
	common.SuccessWithData(c, serviceStatus, "")
}

// ShutdownService handle shutdown service
func (h *Handler) ShutdownService(c *gin.Context) {
	serviceID := c.Param("service_id")
	if serviceID == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Service ID is required")
		return
	}

	result, err := h.service.ShutdownService(serviceID)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, result, "")
}

// RestartService handle restart service
func (h *Handler) RestartService(c *gin.Context) {
	serviceID := c.Param("service_id")
	if serviceID == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Service ID is required")
		return
	}

	result, err := h.service.RestartService(serviceID)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, result, "")
}

func (h *Handler) ListVariables(c *gin.Context) {
	c.Header("Cache-Control", "no-store")
	if c.Request.ContentLength != 0 || len(c.Request.TransferEncoding) > 0 || c.Request.URL.RawQuery != "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Invalid variable list request")
		return
	}
	rows, err := h.service.ListAllVariables(c.Request.Context())
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, "Failed to read variables")
		return
	}
	common.SuccessWithData(c, rows, "")
}

func (h *Handler) ShowVariable(c *gin.Context) {
	c.Header("Cache-Control", "no-store")
	name, err := common.DecodeFromBase64(strings.TrimPrefix(c.Param("var_name"), "/"))
	if err != nil || strings.TrimSpace(name) == "" || c.Request.ContentLength != 0 || len(c.Request.TransferEncoding) > 0 || c.Request.URL.RawQuery != "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Invalid variable selector")
		return
	}
	rows, err := h.service.GetVariable(c.Request.Context(), name)
	if err != nil {
		if _, ok := err.(*AdminException); ok {
			common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Variable not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, "Failed to read variable")
		return
	}
	common.SuccessWithData(c, rows, "")
}

// SetVariableHTTPRequest set variable request
type SetVariableHTTPRequest struct {
	VarName  string  `json:"var_name" binding:"required"`
	VarValue *string `json:"var_value" binding:"required"`
}

// SetVariable handle set variable
// Python logic: update or create a system setting with the given name and value
func (h *Handler) SetVariable(c *gin.Context) {
	var req SetVariableHTTPRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Var name is required")
		return
	}

	if req.VarName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Var name is required")
		return
	}

	if req.VarValue == nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Var value is required")
		return
	}

	if err := h.service.SetVariable(c.Request.Context(), req.VarName, *req.VarValue); err != nil {
		// Check if it's an AdminException
		if adminErr, ok := err.(*AdminException); ok {
			common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, adminErr.Message)
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, "Failed to set variable")
		return
	}

	common.SuccessNoData(c, "Set variable successfully")
}

// ListConfigs handle get configs
// Python logic: return all service configurations
func (h *Handler) ListConfigs(c *gin.Context) {
	configs, err := h.service.ListAllConfigs()
	if err != nil {
		// Check if it's an AdminException
		if adminErr, ok := err.(*AdminException); ok {
			common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, adminErr.Message)
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, configs, "")
}

// ListEnvironments handle get environments
// Python logic: return important environment variables
func (h *Handler) ListEnvironments(c *gin.Context) {
	environments, err := h.service.ListEnvironments()
	if err != nil {
		// Check if it's an AdminException
		if adminErr, ok := err.(*AdminException); ok {
			common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, adminErr.Message)
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, environments, "")
}

// GetVersion handle get version
func (h *Handler) GetVersion(c *gin.Context) {
	version, edition := h.service.GetVersion()
	common.SuccessWithData(c, gin.H{"version": version, "version_type": edition}, "")
}

// ListSandboxProviders handle list sandbox providers
func (h *Handler) ListSandboxProviders(c *gin.Context) {
	providers, err := h.service.ListSandboxProviders()
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	common.SuccessWithData(c, providers, "")
}

// GetSandboxProviderSchema handle get sandbox provider schema
func (h *Handler) GetSandboxProviderSchema(c *gin.Context) {
	providerID := c.Param("provider_id")
	if providerID == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Provider ID is required")
		return
	}

	schema, err := h.service.GetSandboxProviderSchema(providerID)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	common.SuccessWithData(c, schema, "")
}

// GetSandboxConfig handle get sandbox config
func (h *Handler) GetSandboxConfig(c *gin.Context) {
	config, err := h.service.GetSandboxConfig()
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	common.SuccessWithData(c, config, "")
}

// SetSandboxConfigHTTPRequest set sandbox config request
type SetSandboxConfigHTTPRequest struct {
	ProviderType string                 `json:"provider_type" binding:"required"`
	Config       map[string]interface{} `json:"config"`
	SetActive    bool                   `json:"set_active"`
}

// SetSandboxConfig handle set sandbox config
func (h *Handler) SetSandboxConfig(c *gin.Context) {
	var req SetSandboxConfigHTTPRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Request body is required")
		return
	}

	if req.ProviderType == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "provider_type is required")
		return
	}

	// Default to true for backward compatibility
	_ = c.Request.Body.Close()
	req.SetActive = true

	result, err := h.service.SetSandboxConfig(req.ProviderType, req.Config, req.SetActive)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	common.SuccessWithData(c, result, "Sandbox configuration updated successfully")
}

// TestSandboxConnectionHTTPRequest test sandbox connection request
type TestSandboxConnectionHTTPRequest struct {
	ProviderType string                 `json:"provider_type" binding:"required"`
	Config       map[string]interface{} `json:"config"`
}

// TestSandboxConnection handle test sandbox connection
func (h *Handler) TestSandboxConnection(c *gin.Context) {
	var req TestSandboxConnectionHTTPRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Request body is required")
		return
	}

	if req.ProviderType == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "provider_type is required")
		return
	}

	result, err := h.service.TestSandboxConnection(req.ProviderType, req.Config)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Invalid access token")
		return
	}

	common.SuccessWithData(c, result, "")
}

// AuthMiddleware JWT auth middleware
// Validates that the user is authenticated and is a superuser (admin)
func (h *Handler) AuthMiddleware() gin.HandlerFunc {
	return func(c *gin.Context) {
		token := c.GetHeader("Authorization")
		if token == "" {
			common.ResponseWithHttpCodeData(c, http.StatusUnauthorized, common.CodeUnauthorized, nil, "Missing authorization header")
			c.Abort()
			return
		}

		// Get user by access token
		user, code, err := h.userService.GetUserByToken(c.Request.Context(), token)
		if err != nil {
			common.ResponseWithHttpCodeData(c, http.StatusUnauthorized, code, nil, "Invalid access token")
			c.Abort()
			return
		}

		if user.IsSuperuser == nil || !*user.IsSuperuser {
			common.ResponseWithHttpCodeData(c, http.StatusForbidden, common.CodeForbidden, nil, "Permission denied")
			c.Abort()
			return
		}

		c.Set("user", user)
		c.Set("user_id", user.ID)
		c.Set("email", user.Email)
		c.Next()
	}
}

// HandleNoRoute handle undefined routes
func (h *Handler) HandleNoRoute(c *gin.Context) {
	common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "The requested resource was not found")
}

// GetLogLevel returns the current log level
func (h *Handler) GetLogLevel(c *gin.Context) {
	level := common.GetLogLevel()
	common.SuccessWithData(c, gin.H{"level": level}, "SUCCESS")
}

// SetLogLevelRequest set log level request
type SetLogLevelRequest struct {
	Level string `json:"level" binding:"required"`
}

// SetLogLevel sets the log level at runtime
func (h *Handler) SetLogLevel(c *gin.Context) {
	var req SetLogLevelRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "level is required")
		return
	}

	if err := common.SetLogLevel(req.Level); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	common.SuccessWithData(c, gin.H{"level": req.Level}, "SUCCESS")
}

// Reports handle heartbeat reports from servers
func (h *Handler) Reports(c *gin.Context) {
	var req common.BaseMessage
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Invalid request body: "+err.Error())
		return
	}

	// Set default timestamp if not provided
	if req.Timestamp.IsZero() {
		req.Timestamp = time.Now()
	}

	// Only process heartbeat messages for now
	if req.MessageType != common.MessageHeartbeat {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Unsupported report type: "+string(req.MessageType))
		return
	}

	// Handle the heartbeat
	errCode, message := h.service.HandleHeartbeat(&req)
	if message == "" {
		message = errCode.Message()
	}
	if errCode != common.CodeLicenseValid {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, errCode, nil, message)
		return
	}

	common.ErrorWithCode(c, errCode, message)
}

// decodeIngestionRequest accepts exactly one JSON object. An absent body is
// meaningful for the unfiltered GET. A malformed filter must never fall back.
func decodeIngestionRequest(c *gin.Context, target any) error {
	if c.Request.URL.RawQuery != "" {
		return errors.New("ingestion task filters belong in the JSON body")
	}
	decoder := json.NewDecoder(c.Request.Body)
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(target); err != nil {
		return err
	}
	if err := decoder.Decode(new(any)); !errors.Is(err, io.EOF) {
		return errors.New("unexpected data after ingestion task request")
	}
	return nil
}

func validateIngestionTaskIDs(ids []string) error {
	if len(ids) == 0 {
		return errors.New("task IDs are required")
	}
	for _, id := range ids {
		if strings.TrimSpace(id) == "" {
			return errors.New("task ID must not be empty")
		}
	}
	return nil
}

// An omitted filter selects the open-source operation. An explicitly supplied
// filter must be a string so malformed input cannot select that operation.
type ingestionTaskFilter struct {
	value *string
}

func (f *ingestionTaskFilter) UnmarshalJSON(data []byte) error {
	if err := json.Unmarshal(data, &f.value); err != nil {
		return err
	}
	if f.value == nil {
		return errors.New("ingestion task filter must be a string")
	}
	return nil
}

func respondIngestionTaskError(c *gin.Context, err error) {
	code := handler.IngestionTaskErrorCode(err)
	status := http.StatusInternalServerError
	if code == common.CodeNotFound || code == common.CodeConflict {
		status = int(code)
	}
	common.ResponseWithHttpCodeData(c, status, code, nil, "ingestion task operation failed")
}

type RemoveIngestionTaskRequest struct {
	Tasks  []string            `json:"tasks"`
	Email  ingestionTaskFilter `json:"email"`
	Status ingestionTaskFilter `json:"status"`
}

func (h *Handler) RemoveIngestionTasks(c *gin.Context) {
	var req RemoveIngestionTaskRequest
	if err := decodeIngestionRequest(c, &req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "invalid ingestion task request")
		return
	}

	if req.Email.value == nil && req.Status.value == nil {
		if err := validateIngestionTaskIDs(req.Tasks); err != nil {
			common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
			return
		}
		tasks, err := h.service.RemoveIngestionTasks(c.Request.Context(), req.Tasks)
		if err != nil {
			respondIngestionTaskError(c, err)
			return
		}

		common.SuccessWithData(c, tasks, "")
	} else {
		tasks, err := h.service.RemoveIngestionTasksByCondition(req.Tasks, req.Email.value, req.Status.value)
		if err != nil {
			common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
			return
		}
		common.SuccessWithData(c, tasks, "")
	}
}

type StopIngestionTaskRequest struct {
	Tasks  []string            `json:"tasks"`
	Email  ingestionTaskFilter `json:"email"`
	Status ingestionTaskFilter `json:"status"`
}

func (h *Handler) StopIngestionTasks(c *gin.Context) {
	var req StopIngestionTaskRequest
	if err := decodeIngestionRequest(c, &req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "invalid ingestion task request")
		return
	}

	if req.Email.value == nil && req.Status.value == nil {
		if err := validateIngestionTaskIDs(req.Tasks); err != nil {
			common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
			return
		}
		tasks, err := h.service.StopIngestionTasks(c.Request.Context(), req.Tasks)
		if err != nil {
			respondIngestionTaskError(c, err)
			return
		}
		var result []map[string]string
		for _, task := range tasks {
			result = append(result, map[string]string{
				"task_id": task.ID,
				"status":  task.Status,
			})
		}

		common.SuccessWithData(c, result, "Stop tasks successfully")
	} else {
		tasks, err := h.service.StopIngestionTasksByCondition(req.Tasks, req.Email.value, req.Status.value)
		if err != nil {
			common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
			return
		}
		common.SuccessWithData(c, tasks, "")
	}
}

type ListIngestionTasksRequest struct {
	Email  ingestionTaskFilter `json:"email"`
	Status ingestionTaskFilter `json:"status"`
}

func (h *Handler) ListIngestionTasks(c *gin.Context) {
	var req ListIngestionTasksRequest
	var tasks []map[string]interface{}
	err := decodeIngestionRequest(c, &req)
	switch {
	case errors.Is(err, io.EOF) && c.Request.ContentLength == 0:
		tasks, err = h.service.ListIngestionTasks(c.Request.Context())
	case err != nil || (req.Email.value == nil && req.Status.value == nil):
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "invalid ingestion task filter")
		return
	default:
		tasks, err = h.service.ListIngestionTasksByCondition(c.Request.Context(), req.Email.value, req.Status.value)
	}
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}
	common.SuccessWithData(c, tasks, "")
}

func (h *Handler) PingStore(c *gin.Context) {
	ctx, cancel := context.WithTimeout(c.Request.Context(), 5*time.Second)
	defer cancel()
	if err := storage.Readiness(ctx); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusServiceUnavailable, 503, nil, "storage health check failed")
		return
	}
	common.SuccessNoMessage(c, "SUCCESS")
}

func (h *Handler) PingCache(c *gin.Context) {
	ctx, cancel := context.WithTimeout(c.Request.Context(), 5*time.Second)
	defer cancel()
	if client := redis.Get(); client == nil || client.PingContext(ctx) != nil {
		common.ResponseWithHttpCodeData(c, http.StatusServiceUnavailable, 503, nil, "cache health check failed")
		return
	}
	common.SuccessNoMessage(c, "SUCCESS")
}

func (h *Handler) PingEngine(c *gin.Context) {
	ctx, cancel := context.WithTimeout(c.Request.Context(), 5*time.Second)
	defer cancel()
	doc := engine.Get()
	if doc == nil {
		respondEngineFailure(c, nil)
		return
	}
	if err := doc.Ping(ctx); err != nil {
		respondEngineFailure(c, err)
		return
	}
	common.SuccessNoMessage(c, "SUCCESS")
}

// Expose a stable saturation code, never driver errors or endpoint details.
func respondEngineFailure(c *gin.Context, err error) {
	var coded interface{ Code() common.ErrorCode }
	if errors.As(err, &coded) && coded.Code() == common.CodeConnectionPoolExhausted {
		common.ResponseWithHttpCodeData(c, http.StatusServiceUnavailable, coded.Code(), nil, coded.Code().Message())
		return
	}
	common.ResponseWithHttpCodeData(c, http.StatusServiceUnavailable, 503, nil, "document engine health check failed")
}

func (h *Handler) ListBucketObjects(c *gin.Context) {
	id := c.Param("bucket_id")
	if strings.TrimSpace(id) == "" || id == "." || id == ".." || strings.ContainsAny(id, "/\\\x00") {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, 400, nil, "invalid bucket")
		return
	}
	store := storage.GetStorageFactory().GetStorage()
	if store == nil {
		common.ResponseWithHttpCodeData(c, http.StatusServiceUnavailable, 503, nil, "storage unavailable")
		return
	}
	names, err := store.ListObjects(id)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusServiceUnavailable, 503, nil, "failed to list bucket objects")
		return
	}
	sort.Strings(names)
	common.SuccessNoMessage(c, names)
}

func (h *Handler) ShowMessageQueue(c *gin.Context) {

	msgQueueEngine := engine.GetMessageQueueEngine()
	if msgQueueEngine == nil {
		common.ResponseWithHttpCodeData(c, http.StatusServiceUnavailable, 503, nil, "message queue unavailable")
		return
	}
	result, err := msgQueueEngine.ShowMessageQueue()
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	common.SuccessWithData(c, result, "show message queue successfully")
}

func (h *Handler) PublishMessageToQueue(c *gin.Context) {
	var req PublishMessageToQueueRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "message is required")
		return
	}

	taskMessage := common.TaskMessage{
		TaskID:   req.Message,
		TaskType: "ingestion_test",
	}

	// convert task
	taskMessageStr, err := json.Marshal(taskMessage)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	msgQueueEngine := engine.GetMessageQueueEngine()
	if msgQueueEngine == nil {
		common.ResponseWithHttpCodeData(c, http.StatusServiceUnavailable, 503, nil, "message queue unavailable")
		return
	}
	err = msgQueueEngine.PublishTask(common.IngestionTaskSubject, taskMessageStr)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	common.SuccessNoData(c, "Publish message successfully")
}

func (h *Handler) ListMessagesFromQueue(c *gin.Context) {

	msgQueueEngine := engine.GetMessageQueueEngine()
	if msgQueueEngine == nil {
		common.ResponseWithHttpCodeData(c, http.StatusServiceUnavailable, 503, nil, "message queue unavailable")
		return
	}
	messages, err := msgQueueEngine.ListMessages("ingestion", false)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}
	result := make([]map[string]string, 0)
	for _, message := range messages {
		var taskMessage common.TaskMessage
		err = json.Unmarshal([]byte(message["message"]), &taskMessage)
		if err != nil {
			common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, "invalid queued task")
			return
		}
		result = append(result, map[string]string{
			"subject": message["subject"],
			"id":      taskMessage.TaskID,
			"type":    taskMessage.TaskType,
		})
	}

	common.SuccessWithData(c, result, "List messages from queue successfully")
}

func (h *Handler) PullMessageFromQueue(c *gin.Context) {
	var req PullMessageFromQueueRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, fmt.Sprintf("message count and ack_policy are required, error: %s", err.Error()))
		return
	}

	msgQueueEngine := engine.GetMessageQueueEngine()
	if msgQueueEngine == nil {
		common.ResponseWithHttpCodeData(c, http.StatusServiceUnavailable, 503, nil, "message queue unavailable")
		return
	}
	if req.MessageCount < 1 || req.MessageCount > 100 || (req.AckPolicy != "ACK" && req.AckPolicy != "NOACK") {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "expected count 1..100 and ACK or NOACK")
		return
	}
	h.pullMu.Lock()
	defer h.pullMu.Unlock()
	err := msgQueueEngine.InitConsumer(common.IngestionTaskSubject)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}
	messages, err := msgQueueEngine.GetMessages(req.MessageCount)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}
	result := make([]map[string]string, 0, len(messages))
	for _, handle := range messages {
		task := handle.GetMessage()
		row := map[string]string{"id": task.TaskID, "type": task.TaskType}
		if req.AckPolicy == "ACK" {
			err = handle.Ack()
			row["ack"] = "true"
		} else {
			err = handle.Nack()
			row["nack"] = "true"
		}
		if err != nil {
			common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
			return
		}
		result = append(result, row)
	}
	common.SuccessWithData(c, result, "")
}

func (h *Handler) ListIngestors(c *gin.Context) {
	infos := GlobalServerStore.ListInfosByType(common.ServerTypeWorker)
	rows := make([]map[string]string, 0, len(infos))
	now := time.Now()
	for _, info := range infos {
		rows = append(rows, map[string]string{"name": info.ServerName, "host": info.Host, "status": heartbeatServiceStatus(info.Timestamp, now)})
	}
	common.SuccessWithData(c, rows, "")
}

func (h *Handler) ShutdownIngestor(c *gin.Context) {
	common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, "ingestor shutdown is not implemented")
}

type PublishMessageToQueueRequest struct {
	Message string `json:"message" binding:"required"`
}

type PullMessageFromQueueRequest struct {
	MessageCount int    `json:"message_count" binding:"required"`
	AckPolicy    string `json:"ack_policy" binding:"required"`
}

func (h *Handler) StartService(c *gin.Context) {
	serviceID := c.Param("service_id")
	if serviceID == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Service ID is required")
		return
	}

	result, err := h.service.StartService(serviceID)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, result, "")
}

func (h *Handler) ListAllModels(c *gin.Context) {
	page, size, err := common.CatalogPagination(c.Request.URL.RawQuery)
	if err != nil || c.Request.ContentLength != 0 || len(c.Request.TransferEncoding) != 0 {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Invalid catalog pagination")
		return
	}
	rows, total, err := h.service.ListAllModels(page, size)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, "Model catalog unavailable")
		return
	}
	c.JSON(http.StatusOK, gin.H{"code": 0, "data": rows, "total": total, "message": "success"})
}
func (h *Handler) ShowModel(c *gin.Context) {
	// The wildcard includes its leading slash. Strip only that delimiter.
	name, err := common.DecodeFromBase64(strings.TrimPrefix(c.Param("model_name"), "/"))
	if err != nil || strings.TrimSpace(name) == "" || c.Request.URL.RawQuery != "" || c.Request.ContentLength != 0 || len(c.Request.TransferEncoding) != 0 {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Model name required")
		return
	}
	model, err := h.service.GetModelByModelName(name)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "Model not found")
		return
	}
	common.SuccessWithData(c, model, "success")
}
