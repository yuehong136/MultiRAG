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
	"errors"
	"multirag/internal/common"
	"net/http"
	"strconv"
	"strings"

	"github.com/gin-gonic/gin"
)

// ListRoles handle list roles
func (h *Handler) ListRoles(c *gin.Context) {
	roles, err := h.service.ListRoles()
	if err != nil {
		errorResponse(c, err.Error(), 500)
		return
	}

	if roles == nil {
		roles = []map[string]interface{}{}
	}

	success(c, roles, "")
}

// CreateRoleHTTPRequest create role request
type CreateRoleHTTPRequest struct {
	RoleName    string `json:"role_name" binding:"required"`
	Description string `json:"description"`
}

// CreateRole handle create role
func (h *Handler) CreateRole(c *gin.Context) {
	var req CreateRoleHTTPRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		errorResponse(c, "Role name is required", 400)
		return
	}

	role, err := h.service.CreateRole(req.RoleName, req.Description)
	if err != nil {
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, role, "")
}

// ShowRole handle get role
func (h *Handler) ShowRole(c *gin.Context) {
	roleName := c.Param("role_name")
	if roleName == "" {
		errorResponse(c, "Role name is required", 400)
		return
	}

	role, err := h.service.ShowRole(roleName)
	if err != nil {
		errorResponse(c, err.Error(), http.StatusNotImplemented)
		return
	}

	success(c, role, "")
}

// UpdateRoleHTTPRequest update role request
type UpdateRoleHTTPRequest struct {
	Description string `json:"description" binding:"required"`
}

// UpdateRole handle update role
func (h *Handler) UpdateRole(c *gin.Context) {
	roleName := c.Param("role_name")
	if roleName == "" {
		errorResponse(c, "Role name is required", 400)
		return
	}

	var req UpdateRoleHTTPRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		errorResponse(c, "Role description is required", 400)
		return
	}

	role, err := h.service.UpdateRole(roleName, req.Description)
	if err != nil {
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, role, "")
}

// DropRole handle delete role
func (h *Handler) DropRole(c *gin.Context) {
	roleName := c.Param("role_name")
	if roleName == "" {
		errorResponse(c, "Role name is required", 400)
		return
	}

	role, err := h.service.DropRole(roleName)
	if err != nil {
		errorResponse(c, "Role not found", 404)
		return
	}

	success(c, role, "")
}

// ShowRolePermission handle get role permission
func (h *Handler) ShowRolePermission(c *gin.Context) {
	roleName := c.Param("role_name")
	if roleName == "" {
		errorResponse(c, "Role name is required", 400)
		return
	}

	permissions, err := h.service.ShowRolePermission(roleName)
	if err != nil {
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, permissions, "")
}

// GrantRolePermissionHTTPRequest grant role permission request
type GrantRolePermissionHTTPRequest struct {
	Actions  []string `json:"actions" binding:"required"`
	Resource string   `json:"resource" binding:"required"`
}

// GrantRolePermission handle grant role permission
func (h *Handler) GrantRolePermission(c *gin.Context) {
	roleName := c.Param("role_name")
	if roleName == "" {
		errorResponse(c, "Role name is required", 400)
		return
	}

	var req GrantRolePermissionHTTPRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		errorResponse(c, "Permission is required", 400)
		return
	}

	result, err := h.service.GrantRolePermission(roleName, req.Actions, req.Resource)
	if err != nil {
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, result, "")
}

// RevokeRolePermissionHTTPRequest revoke role permission request
type RevokeRolePermissionHTTPRequest struct {
	Actions  []string `json:"actions" binding:"required"`
	Resource string   `json:"resource" binding:"required"`
}

// RevokeRolePermission handle revoke role permission
func (h *Handler) RevokeRolePermission(c *gin.Context) {
	roleName := c.Param("role_name")
	if roleName == "" {
		errorResponse(c, "Role name is required", 400)
		return
	}

	var req RevokeRolePermissionHTTPRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		errorResponse(c, "Permission is required", 400)
		return
	}

	result, err := h.service.RevokeRolePermission(roleName, req.Actions, req.Resource)
	if err != nil {
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, result, "")
}

type ShowUserActivityRequest struct {
	Days  int    `json:"days"`
	Email string `json:"email"`
}

// ShowUserActivity handle show user activity
func (h *Handler) ShowUserActivity(c *gin.Context) {
	var req ShowUserActivityRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		errorResponse(c, err.Error(), http.StatusBadRequest)
		return
	}
	username := c.Param("username")
	if req.Email != "" && req.Email != username {
		errorResponse(c, "Email must match username", 400)
		return
	}
	userActivity, err := h.service.ShowUserActivity(username, req.Days)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, userActivity, "")
}

type ShowUserDatasetSummaryRequest struct {
	Dataset string `json:"dataset"`
}

// ShowUserDatasetSummary handle show user dataset summary
func (h *Handler) ShowUserDatasetSummary(c *gin.Context) {
	var req ShowUserDatasetSummaryRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		errorResponse(c, err.Error(), http.StatusBadRequest)
		return
	}

	username := c.Param("username")
	if username == "" {
		errorResponse(c, "Username is required", 400)
		return
	}

	userDatasetSummary, err := h.service.ShowUserDatasetSummary(username, req.Dataset)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, userDatasetSummary, "")
}

// ShowUserSummary handle show user summary
func (h *Handler) ShowUserSummary(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		errorResponse(c, "Username is required", 400)
		return
	}

	userSummary, err := h.service.ShowUserSummary(username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, userSummary, "")
}

// ShowUserStorage handle show user storage
func (h *Handler) ShowUserStorage(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		errorResponse(c, "Username is required", 400)
		return
	}

	userStorage, err := h.service.ShowUserStorage(username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, userStorage, "")
}

// ShowUserQuota handle show user quota
func (h *Handler) ShowUserQuota(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		errorResponse(c, "Username is required", 400)
		return
	}

	userQuota, err := h.service.ShowUserQuota(username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, userQuota, "")
}

// ShowUserIndex handle show user index
func (h *Handler) ShowUserIndex(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		errorResponse(c, "Username is required", 400)
		return
	}

	userIndex, err := h.service.ShowUserIndex(username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, userIndex, "")
}

// UpdateUserRoleHTTPRequest update user role request
type UpdateUserRoleHTTPRequest struct {
	RoleName string `json:"role_name" binding:"required"`
}

// UpdateUserRole handle update user role
func (h *Handler) UpdateUserRole(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		errorResponse(c, "Username is required", 400)
		return
	}

	var req UpdateUserRoleHTTPRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		errorResponse(c, "Role name is required", 400)
		return
	}

	result, err := h.service.UpdateUserRole(username, req.RoleName)
	if err != nil {
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, result, "")
}

// ShowUserPermission handle show user permission
func (h *Handler) ShowUserPermission(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		errorResponse(c, "Username is required", 400)
		return
	}

	permissions, err := h.service.ShowUserPermission(username)
	if err != nil {
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, permissions, "")
}

// ShowUsersSummary handle show users summary
func (h *Handler) ShowUsersSummary(c *gin.Context) {
	usersSummary, err := h.service.ShowUsersSummary()
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, usersSummary, "")
}

type ShowUsersActivityRequest struct {
	Days   *int `json:"days"`
	Window *int `json:"window"`
}

// ShowUsersActivity handle show users activity
func (h *Handler) ShowUsersActivity(c *gin.Context) {
	var req ShowUsersActivityRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		errorResponse(c, err.Error(), http.StatusBadRequest)
		return
	}
	usersActivity, err := h.service.ShowUsersActivity(req.Days, req.Window)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, usersActivity, "")
}

type ListUsersReportsRequest struct {
	Status *string `json:"status"`
	Days   *int    `json:"days"`
	Plan   *string `json:"plan"`
}

// ListUsersReports handle show users reports
func (h *Handler) ListUsersReports(c *gin.Context) {
	var req ListUsersReportsRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		errorResponse(c, err.Error(), http.StatusBadRequest)
		return
	}

	pageIndex, pageSize, _, err := enterpriseReportPage(c, false)
	if err != nil {
		errorResponse(c, err.Error(), 400)
		return
	}

	usersReports, err := h.service.ListUsersReports(pageIndex, pageSize, req.Status, req.Plan, req.Days)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, usersReports, "")
}

// ListUsersStorage handle show users storage
func (h *Handler) ListUsersStorage(c *gin.Context) {

	pageIndex, pageSize, top, err := enterpriseReportPage(c, true)
	if err != nil {
		errorResponse(c, err.Error(), 400)
		return
	}

	usersStorage, err := h.service.ListUsersStorage(pageIndex, pageSize, top)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, usersStorage, "")
}

// ListUsersDocuments handle show users documents
func (h *Handler) ListUsersDocuments(c *gin.Context) {

	pageIndex, pageSize, top, err := enterpriseReportPage(c, true)
	if err != nil {
		errorResponse(c, err.Error(), 400)
		return
	}

	usersDocuments, err := h.service.ListUsersDocuments(pageIndex, pageSize, top)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, usersDocuments, "")
}

// ListUsersIndex handle show users index
func (h *Handler) ListUsersIndex(c *gin.Context) {

	pageIndex, pageSize, top, err := enterpriseReportPage(c, true)
	if err != nil {
		errorResponse(c, err.Error(), 400)
		return
	}

	usersIndex, err := h.service.ListUsersIndex(pageIndex, pageSize, top)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, usersIndex, "")
}

type ListUsersQuotaRequest struct {
	QuotaThreshold *int    `json:"quota_threshold"`
	Plan           *string `json:"plan"`
	Days           *int    `json:"days"`
}

// ListUsersQuota handle show users quota
func (h *Handler) ListUsersQuota(c *gin.Context) {
	var request ListUsersQuotaRequest
	if err := c.ShouldBindJSON(&request); err != nil {
		errorResponse(c, err.Error(), http.StatusBadRequest)
		return
	}

	pageIndex, pageSize, top, err := enterpriseReportPage(c, true)
	if err != nil {
		errorResponse(c, err.Error(), 400)
		return
	}

	usersQuota, err := h.service.ListUsersQuota(pageIndex, pageSize, top, request.QuotaThreshold, request.Plan, request.Days)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, usersQuota, "")
}

// ShowUsersQuotaSummary handle show users quota summary
func (h *Handler) ShowUsersQuotaSummary(c *gin.Context) {
	usersQuotaSummary, err := h.service.ShowUsersQuotaSummary()
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, usersQuotaSummary, "")
}

// ShowDataSummary handle show data summary
func (h *Handler) ShowDataSummary(c *gin.Context) {
	dataSummary, err := h.service.ShowDataSummary()
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, dataSummary, "")
}

// ShowDataOrphan handle show data orphan
func (h *Handler) ShowDataOrphan(c *gin.Context) {
	dataOrphan, err := h.service.ShowDataOrphan()
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, dataOrphan, "")
}

// ShowDataStorage handle show data storage
func (h *Handler) ShowDataStorage(c *gin.Context) {
	dataStorage, err := h.service.ShowDataStorage()
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, dataStorage, "")
}

// ShowDataIndex handle show data index
func (h *Handler) ShowDataIndex(c *gin.Context) {
	dataIndex, err := h.service.ShowDataIndex()
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, dataIndex, "")
}

type PurgeOrphanDataRequest struct {
	Preview bool `json:"preview"`
}

// PurgeOrphanData handle purge orphan data
func (h *Handler) PurgeOrphanData(c *gin.Context) {
	var request PurgeOrphanDataRequest
	if err := c.ShouldBindJSON(&request); err != nil {
		errorResponse(c, err.Error(), http.StatusBadRequest)
		return
	}
	result, err := h.service.PurgeOrphanData(request.Preview)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, result, "")
}

type PurgeUserDataRequest struct {
	Preview bool `json:"preview"`
}

// PurgeUserData handle purge user data
func (h *Handler) PurgeUserData(c *gin.Context) {
	var request PurgeUserDataRequest
	if err := c.ShouldBindJSON(&request); err != nil {
		errorResponse(c, err.Error(), http.StatusBadRequest)
		return
	}
	username := c.Param("username")
	if username == "" {
		errorResponse(c, "Username is required", 400)
		return
	}

	result, err := h.service.PurgeUserData(username, request.Preview)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, result, "")
}

type PurgeUsersDataRequest struct {
	Preview    bool    `json:"preview"`
	Days       int     `json:"days"`
	Plan       *string `json:"plan"`
	UserStatus *string `json:"user_status"`
}

// PurgeUsersData handle purge users data
func (h *Handler) PurgeUsersData(c *gin.Context) {
	var request PurgeUsersDataRequest
	if err := c.ShouldBindJSON(&request); err != nil {
		errorResponse(c, err.Error(), http.StatusBadRequest)
		return
	}

	result, err := h.service.PurgeUsersData(request.Preview, request.Days, request.Plan, request.UserStatus)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, "User not found", 404)
			return
		}
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, result, "")
}

func enterpriseReportPage(c *gin.Context, ranked bool) (page, size, top int, err error) {
	page, err = strconv.Atoi(c.DefaultQuery("page", "0"))
	if err != nil || page < 0 {
		return 0, 0, 0, errors.New("invalid page")
	}
	size, err = strconv.Atoi(c.DefaultQuery("page_size", "10"))
	if err != nil || size < 0 {
		return 0, 0, 0, errors.New("invalid page_size")
	}
	if ranked {
		top, err = strconv.Atoi(c.DefaultQuery("top", "10"))
		if err != nil || top < 0 {
			return 0, 0, 0, errors.New("invalid top")
		}
	}
	return page, size, top, nil
}

func (h *Handler) ShowIngestionTasksSummary(c *gin.Context) {
	ingestionTasksSummary, err := h.service.ShowIngestionTasksSummary()
	if err != nil {
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, ingestionTasksSummary, "")
}

func (h *Handler) ListUserDatasets(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		errorResponse(c, "Username is required", 400)
		return
	}

	datasets, err := h.service.ListUserDatasets(username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, err.Error(), http.StatusNotFound)
		} else {
			errorResponse(c, err.Error(), http.StatusInternalServerError)
		}
		return
	}

	success(c, datasets, "")
}

func (h *Handler) ListUserAgents(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		errorResponse(c, "Username is required", 400)
		return
	}

	agents, err := h.service.ListUserAgents(username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, err.Error(), http.StatusNotFound)
		} else {
			errorResponse(c, err.Error(), http.StatusInternalServerError)
		}
		return
	}

	success(c, agents, "")
}

func (h *Handler) ListUserChats(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		errorResponse(c, "Username is required", 400)
		return
	}

	chats, err := h.service.ListUserChats(username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, err.Error(), http.StatusNotFound)
		} else {
			errorResponse(c, err.Error(), http.StatusInternalServerError)
		}
		return
	}

	success(c, chats, "")
}

func (h *Handler) ListUserSearches(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		errorResponse(c, "Username is required", 400)
		return
	}

	searches, err := h.service.ListUserSearches(username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, err.Error(), http.StatusNotFound)
		} else {
			errorResponse(c, err.Error(), http.StatusInternalServerError)
		}
		return
	}

	success(c, searches, "")
}

func (h *Handler) ListUserModels(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		errorResponse(c, "Username is required", 400)
		return
	}

	models, err := h.service.ListUserModels(username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, err.Error(), http.StatusNotFound)
		} else {
			errorResponse(c, err.Error(), http.StatusInternalServerError)
		}
		return
	}

	success(c, models, "")
}

func (h *Handler) ListUserFiles(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		errorResponse(c, "Username is required", 400)
		return
	}

	files, err := h.service.ListUserFiles(username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, err.Error(), http.StatusNotFound)
		} else {
			errorResponse(c, err.Error(), http.StatusInternalServerError)
		}
		return
	}

	success(c, files, "")
}

func (h *Handler) ListResources(c *gin.Context) {
	resources, err := h.service.ListResources()
	if err != nil {
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, resources, "")
}

func (h *Handler) GetSystemFingerprint(c *gin.Context) {
	fingerprint, err := h.service.GetSystemFingerprint()
	if err != nil {
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, fingerprint, "")
}

func (h *Handler) SetSystemLicense(c *gin.Context) {
	var req SetSystemLicenseRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		errorResponse(c, err.Error(), 400)
		return
	}

	err := h.service.SetSystemLicense(req.License)
	if err != nil {
		errorResponse(c, err.Error(), 501)
		return
	}
	success(c, nil, "System license set successfully")
}

func (h *Handler) ShowSystemLicense(c *gin.Context) {
	check, ok := c.GetQuery("check")
	if !ok {
		check = "false"
	}
	checkFlag, err := strconv.ParseBool(check)
	if err != nil {
		errorResponse(c, err.Error(), 400)
		return
	}
	systemLicense, err := h.service.ShowSystemLicense(checkFlag)
	if err != nil {
		errorResponse(c, err.Error(), 500)
		return
	}

	success(c, systemLicense, "")
}

func (h *Handler) UpdateSystemLicenseConfig(c *gin.Context) {
	var req SetSystemLicenseConfigRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		errorResponse(c, err.Error(), 400)
		return
	}
	result, err := h.service.UpdateSystemLicenseConfig(req.TimeRecordSaveInterval, req.TimeRecordTaskDuration)
	if err != nil {
		errorResponse(c, err.Error(), 500)
		return
	}
	success(c, result, "System license config updated successfully")
}

func (h *Handler) GenerateUserAPIKey(c *gin.Context) {
	username := c.Param("username")

	apiKey, err := h.service.GenerateUserAPIKey(username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, err.Error(), 404)
		} else {
			errorResponse(c, err.Error(), 500)
		}
		return
	}

	success(c, apiKey, "API key generated successfully")
}

func (h *Handler) ListUserAPIKeys(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		errorResponse(c, "Username is required", 400)
		return
	}

	result, err := h.service.ListUserAPIKeys(username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, err.Error(), 404)
		} else {
			errorResponse(c, err.Error(), 500)
		}
		return
	}

	success(c, result, "API keys listed successfully")
}

func (h *Handler) DeleteUserAPIKey(c *gin.Context) {
	username := c.Param("username")
	key := c.Param("key")
	if username == "" || key == "" {
		errorResponse(c, "Username and key are required", 400)
		return
	}

	result, err := h.service.DeleteUserAPIKey(username, key)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, err.Error(), 404)
		} else {
			errorResponse(c, err.Error(), 500)
		}
		return
	}

	success(c, result, "API key deleted successfully")
}

type SetSystemLicenseRequest struct {
	License string `json:"license" binding:"required"`
}

type SetSystemLicenseConfigRequest struct {
	TimeRecordSaveInterval int64 `json:"value1" binding:"required"`
	TimeRecordTaskDuration int64 `json:"value2" binding:"required"`
}

func (h *Handler) ListUserProviders(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		errorResponse(c, "Username is required", 400)
		return
	}

	providers, err := h.service.ListUserProviders(username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, err.Error(), 404)
		} else {
			errorResponse(c, err.Error(), 500)
		}
		return
	}

	success(c, providers, "")
}

func (h *Handler) ListUserProviderInstances(c *gin.Context) {
	userName := c.Param("username")
	if userName == "" {
		errorResponse(c, "Username is required", 400)
		return
	}

	providerName := c.Param("provider_name")
	if providerName == "" {
		errorResponse(c, "Provider name is required", 400)
		return
	}

	instances, err := h.service.ListUserProviderInstances(userName, providerName)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, err.Error(), 404)
		} else {
			errorResponse(c, err.Error(), 500)
		}
		return
	}

	success(c, instances, "")
}

func (h *Handler) ListUserProviderInstanceModels(c *gin.Context) {
	userName := c.Param("username")
	if userName == "" {
		errorResponse(c, "Username is required", 400)
		return
	}

	providerName := c.Param("provider_name")
	if providerName == "" {
		errorResponse(c, "Provider name is required", 400)
		return
	}

	instanceName := c.Param("instance_name")
	if instanceName == "" {
		errorResponse(c, "Instance name is required", 400)
		return
	}

	models, err := h.service.ListUserProviderInstanceModels(userName, providerName, instanceName)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, err.Error(), 404)
		} else {
			errorResponse(c, err.Error(), 500)
		}
		return
	}

	success(c, models, "")
}

func (h *Handler) ListUserDefaultModels(c *gin.Context) {
	userName := c.Param("username")
	if userName == "" {
		errorResponse(c, "Username is required", 400)
		return
	}

	models, err := h.service.ListUserDefaultModels(userName)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			errorResponse(c, err.Error(), 404)
		} else {
			errorResponse(c, err.Error(), 500)
		}
		return
	}

	success(c, models, "")
}

func (h *Handler) ListModelProviders(c *gin.Context) {
	if h.catalog == nil {
		errorResponse(c, "provider catalog unavailable", http.StatusServiceUnavailable)
		return
	}
	keywords := ""
	if queryKeywords := c.Query("available"); queryKeywords != "" {
		keywords = queryKeywords
	}

	// convert keywords to small case
	keywords = strings.ToLower(keywords)
	if keywords == "true" {
		// list pool providers
		providers, err := h.catalog.ListProviders()
		if err != nil {
			c.JSON(http.StatusOK, gin.H{
				"code":    common.CodeNotFound,
				"message": err.Error(),
			})
			return
		}

		c.JSON(http.StatusOK, gin.H{
			"code":    0,
			"message": "success",
			"data":    providers,
		})
		return
	}

	providers, code, err := h.service.ListModelProviders(c.GetString("user_id"), h.catalog)
	if err != nil {
		c.JSON(http.StatusOK, gin.H{"code": code, "message": err.Error()})
		return
	}
	success(c, providers, "")
}

func (h *Handler) ShowProvider(c *gin.Context) {
	if h.catalog == nil {
		errorResponse(c, "provider catalog unavailable", http.StatusServiceUnavailable)
		return
	}
	providerName := c.Param("provider_name")
	if providerName == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": "Provider name is required",
		})
		return
	}

	provider, err := h.catalog.GetProviderByName(providerName)
	if err != nil {
		c.JSON(http.StatusOK, gin.H{
			"code":    common.CodeNotFound,
			"message": err.Error(),
		})
		return
	}
	c.JSON(http.StatusOK, gin.H{
		"code":    0,
		"message": "success",
		"data":    provider,
	})
}

func (h *Handler) ListModels(c *gin.Context) {
	if h.catalog == nil {
		errorResponse(c, "provider catalog unavailable", http.StatusServiceUnavailable)
		return
	}
	providerName := c.Param("provider_name")
	if providerName == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": "Provider name is required",
		})
		return
	}
	models, err := h.catalog.ListModels(providerName)
	if err != nil {
		c.JSON(http.StatusOK, gin.H{
			"code":    common.CodeNotFound,
			"message": err.Error(),
		})
		return
	}
	c.JSON(http.StatusOK, gin.H{
		"code":    0,
		"message": "success",
		"data":    models,
	})
}

func (h *Handler) ShowProviderModel(c *gin.Context) {
	if h.catalog == nil {
		errorResponse(c, "provider catalog unavailable", http.StatusServiceUnavailable)
		return
	}
	providerName := c.Param("provider_name")
	if providerName == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": "Provider name is required",
		})
		return
	}
	modelName := c.Param("model_name")
	if modelName == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": "Model name is required",
		})
		return
	}
	model, err := h.catalog.GetModelByName(providerName, modelName)
	if err != nil {
		c.JSON(http.StatusOK, gin.H{
			"code":    common.CodeNotFound,
			"message": err.Error(),
		})
		return
	}
	c.JSON(http.StatusOK, gin.H{
		"code":    0,
		"message": "success",
		"data":    model,
	})
}

func (h *Handler) ShowRoleDefaultModels(c *gin.Context) {
	role := c.Param("role_name")
	if strings.TrimSpace(role) == "" {
		errorResponse(c, "role name required", 400)
		return
	}
	result, err := h.service.ShowRoleDefaultModels(role)
	if err != nil {
		errorResponse(c, err.Error(), http.StatusNotImplemented)
		return
	}
	success(c, result, "")
}

type SetRoleDefaultModelRequest struct {
	ModelID   *int64  `json:"model_id" binding:"omitempty,gt=0"`
	ModelName *string `json:"model_name"`
	ModelType string  `json:"model_type" binding:"required,oneof=chat vision embedding rerank asr tts ocr"`
}

func (h *Handler) SetRoleDefaultModel(c *gin.Context) {
	role := c.Param("role_name")
	var req SetRoleDefaultModelRequest
	if strings.TrimSpace(role) == "" || c.ShouldBindJSON(&req) != nil || (req.ModelID == nil) == (req.ModelName == nil) {
		errorResponse(c, "role, type and one model selector required", 400)
		return
	}
	var model string
	if req.ModelID != nil {
		model = strconv.FormatInt(*req.ModelID, 10)
	} else {
		model = *req.ModelName
		parts := strings.Split(model, "@")
		if len(parts) != 3 {
			errorResponse(c, "invalid composite name", 400)
			return
		}
		for _, part := range parts {
			if strings.TrimSpace(part) != part || part == "" {
				errorResponse(c, "invalid composite name", 400)
				return
			}
		}
	}
	result, err := h.service.SetRoleDefaultModel(role, model, req.ModelType)
	if err != nil {
		errorResponse(c, err.Error(), http.StatusNotImplemented)
		return
	}
	success(c, result, "")
}

type ResetRoleDefaultModelRequest struct {
	ModelType string `json:"model_type" binding:"required,oneof=chat vision embedding rerank asr tts ocr"`
}

func (h *Handler) ResetRoleDefaultModel(c *gin.Context) {
	role := c.Param("role_name")
	var req ResetRoleDefaultModelRequest
	if strings.TrimSpace(role) == "" || c.ShouldBindJSON(&req) != nil {
		errorResponse(c, "role and type required", 400)
		return
	}
	result, err := h.service.ResetRoleDefaultModel(role, req.ModelType)
	if err != nil {
		errorResponse(c, err.Error(), http.StatusNotImplemented)
		return
	}
	success(c, result, "")
}

type AddProviderRequest struct {
	ProviderName string `json:"provider_name" binding:"required"`
}

func (h *Handler) AddModelProvider(c *gin.Context) {
	var req AddProviderRequest
	if c.ShouldBindJSON(&req) != nil {
		errorResponse(c, "invalid model request", 400)
		return
	}
	result, err := h.service.AddModelProvider(c.GetString("user_id"), req.ProviderName)
	if err != nil {
		errorResponse(c, err.Error(), http.StatusNotImplemented)
		return
	}
	success(c, result, "")
}

type DeleteProviderRequest struct {
	ProviderNames []string `json:"provider_names" binding:"required,min=1,max=100,dive,required"`
}

func (h *Handler) DeleteModelProvider(c *gin.Context) {
	var req DeleteProviderRequest
	if c.ShouldBindJSON(&req) != nil {
		errorResponse(c, "invalid model request", 400)
		return
	}
	result, err := h.service.DeleteModelProviders(c.GetString("user_id"), req.ProviderNames)
	if err != nil {
		errorResponse(c, err.Error(), http.StatusNotImplemented)
		return
	}
	success(c, result, "")
}

type AddModelInstanceRequest struct {
	InstanceName string `json:"instance_name" binding:"required"`
}

func (h *Handler) AddModelInstance(c *gin.Context) {
	var req AddModelInstanceRequest
	if c.ShouldBindJSON(&req) != nil {
		errorResponse(c, "invalid model request", 400)
		return
	}
	result, err := h.service.AddModelInstance(c.GetString("user_id"), c.Param("provider_name"), req.InstanceName)
	if err != nil {
		errorResponse(c, err.Error(), http.StatusNotImplemented)
		return
	}
	success(c, result, "")
}

type DropModelInstanceRequest struct {
	InstanceNames []string `json:"instance_names" binding:"required,min=1,max=100,dive,required"`
}

func (h *Handler) DeleteModelInstance(c *gin.Context) {
	var req DropModelInstanceRequest
	if c.ShouldBindJSON(&req) != nil {
		errorResponse(c, "invalid model request", 400)
		return
	}
	result, err := h.service.DeleteModelInstances(c.GetString("user_id"), c.Param("provider_name"), req.InstanceNames)
	if err != nil {
		errorResponse(c, err.Error(), http.StatusNotImplemented)
		return
	}
	success(c, result, "")
}

type AddModelsRequest struct {
	ModelNames []string `json:"model_names" binding:"required,min=1,max=100,dive,required"`
}

func (h *Handler) AddModels(c *gin.Context) {
	var req AddModelsRequest
	if c.ShouldBindJSON(&req) != nil {
		errorResponse(c, "invalid model request", 400)
		return
	}
	result, err := h.service.AddModels(c.GetString("user_id"), c.Param("provider_name"), c.Param("instance_name"), req.ModelNames)
	if err != nil {
		errorResponse(c, err.Error(), http.StatusNotImplemented)
		return
	}
	success(c, result, "")
}

type DropModelsRequest struct {
	ModelNames []string `json:"model_names" binding:"required,min=1,max=100,dive,required"`
}

func (h *Handler) DeleteModels(c *gin.Context) {
	var req DropModelsRequest
	if c.ShouldBindJSON(&req) != nil {
		errorResponse(c, "invalid model request", 400)
		return
	}
	result, err := h.service.DeleteModels(c.GetString("user_id"), c.Param("provider_name"), c.Param("instance_name"), req.ModelNames)
	if err != nil {
		errorResponse(c, err.Error(), http.StatusNotImplemented)
		return
	}
	success(c, result, "")
}

type CheckConnectionRequest struct {
	APIKey  *string `json:"api_key" binding:"required"`
	Region  string  `json:"region"`
	BaseURL string  `json:"base_url"`
}
type AlterProviderInstanceRequest struct {
	InstanceName string  `json:"instance_name"`
	APIKey       *string `json:"api_key"`
}
type EnableOrDisableModelRequest struct {
	ModelID string `json:"model_id"`
	Status  string `json:"status" binding:"required,oneof=active inactive"`
}

func (h *Handler) ListModelInstances(c *gin.Context) {
	result, err := h.service.ListModelInstances(c.GetString("user_id"), c.Param("provider_name"))
	if err != nil {
		errorResponse(c, err.Error(), http.StatusNotImplemented)
		return
	}
	success(c, result, "")
}

func (h *Handler) ShowProviderInstance(c *gin.Context) {
	result, err := h.service.ShowProviderInstance(c.GetString("user_id"), c.Param("provider_name"), c.Param("instance_name"))
	if err != nil {
		errorResponse(c, err.Error(), http.StatusNotImplemented)
		return
	}
	success(c, result, "")
}

func (h *Handler) ShowProviderInstanceBalance(c *gin.Context) {
	result, err := h.service.ShowProviderInstanceBalance(c.GetString("user_id"), c.Param("provider_name"), c.Param("instance_name"))
	if err != nil {
		errorResponse(c, err.Error(), http.StatusNotImplemented)
		return
	}
	success(c, result, "")
}

func (h *Handler) CheckInstanceConnection(c *gin.Context) {
	result, err := h.service.CheckInstanceConnection(c.GetString("user_id"), c.Param("provider_name"), c.Param("instance_name"))
	if err != nil {
		errorResponse(c, err.Error(), http.StatusNotImplemented)
		return
	}
	success(c, result, "")
}

func (h *Handler) CheckProviderConnection(c *gin.Context) {
	var req CheckConnectionRequest
	if c.ShouldBindJSON(&req) != nil {
		errorResponse(c, "invalid model request", 400)
		return
	}
	result, err := h.service.CheckProviderConnection(c.GetString("user_id"), c.Param("provider_name"), req.Region, *req.APIKey, req.BaseURL)
	if err != nil {
		errorResponse(c, err.Error(), http.StatusNotImplemented)
		return
	}
	success(c, result, "")
}

func (h *Handler) AlterProviderInstance(c *gin.Context) {
	var req AlterProviderInstanceRequest
	if c.ShouldBindJSON(&req) != nil || (req.InstanceName == "" && req.APIKey == nil) {
		errorResponse(c, "invalid model request", 400)
		return
	}
	key := ""
	if req.APIKey != nil {
		key = *req.APIKey
	}
	result, err := h.service.AlterProviderInstance(c.GetString("user_id"), c.Param("provider_name"), c.Param("instance_name"), req.InstanceName, key)
	if err != nil {
		errorResponse(c, err.Error(), http.StatusNotImplemented)
		return
	}
	success(c, result, "")
}

func (h *Handler) ListInstanceModels(c *gin.Context) {
	result, err := h.service.ListInstanceModels(c.GetString("user_id"), c.Param("provider_name"), c.Param("instance_name"))
	if err != nil {
		errorResponse(c, err.Error(), http.StatusNotImplemented)
		return
	}
	success(c, result, "")
}

func (h *Handler) EnableOrDisableModel(c *gin.Context) {
	var req EnableOrDisableModelRequest
	if c.ShouldBindJSON(&req) != nil || c.Param("model_name") == "/" {
		errorResponse(c, "invalid model request", 400)
		return
	}
	result, err := h.service.EnableOrDisableModel(c.GetString("user_id"), c.Param("provider_name"), c.Param("instance_name"), strings.TrimPrefix(c.Param("model_name"), "/"), req.ModelID, req.Status)
	if err != nil {
		errorResponse(c, err.Error(), http.StatusNotImplemented)
		return
	}
	success(c, result, "")
}

func (h *Handler) ShowUsersPlanSummary(c *gin.Context) {
	data, err := h.service.ShowUsersPlanSummary()
	if err != nil {
		errorResponse(c, err.Error(), http.StatusNotImplemented)
		return
	}
	success(c, data, "")
}
