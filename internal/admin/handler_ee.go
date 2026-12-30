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
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/gin-gonic/gin"
)

// ListRoles handle list roles
func (h *Handler) ListRoles(c *gin.Context) {
	roles, err := h.service.ListRoles()
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	if roles == nil {
		roles = []map[string]interface{}{}
	}

	common.SuccessWithData(c, roles, "")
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
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Role name is required")
		return
	}

	role, err := h.service.CreateRole(req.RoleName, req.Description)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, role, "")
}

// ShowRole handle get role
func (h *Handler) ShowRole(c *gin.Context) {
	roleName := c.Param("role_name")
	if roleName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Role name is required")
		return
	}

	role, err := h.service.ShowRole(roleName)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}

	common.SuccessWithData(c, role, "")
}

// UpdateRoleHTTPRequest update role request
type UpdateRoleHTTPRequest struct {
	Description string `json:"description" binding:"required"`
}

// UpdateRole handle update role
func (h *Handler) UpdateRole(c *gin.Context) {
	roleName := c.Param("role_name")
	if roleName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Role name is required")
		return
	}

	var req UpdateRoleHTTPRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Role description is required")
		return
	}

	role, err := h.service.UpdateRole(roleName, req.Description)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, role, "")
}

// DropRole handle delete role
func (h *Handler) DropRole(c *gin.Context) {
	roleName := c.Param("role_name")
	if roleName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Role name is required")
		return
	}

	role, err := h.service.DropRole(roleName)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "Role not found")
		return
	}

	common.SuccessWithData(c, role, "")
}

// ShowRolePermission handle get role permission
func (h *Handler) ShowRolePermission(c *gin.Context) {
	roleName := c.Param("role_name")
	if roleName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Role name is required")
		return
	}

	permissions, err := h.service.ShowRolePermission(roleName)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, permissions, "")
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
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Role name is required")
		return
	}

	var req GrantRolePermissionHTTPRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Permission is required")
		return
	}

	result, err := h.service.GrantRolePermission(roleName, req.Actions, req.Resource)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, result, "")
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
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Role name is required")
		return
	}

	var req RevokeRolePermissionHTTPRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Permission is required")
		return
	}

	result, err := h.service.RevokeRolePermission(roleName, req.Actions, req.Resource)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, result, "")
}

type ShowUserActivityRequest struct {
	Days  int    `json:"days"`
	Email string `json:"email"`
}

// ShowUserActivity handle show user activity
func (h *Handler) ShowUserActivity(c *gin.Context) {
	var req ShowUserActivityRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}
	username := c.Param("username")
	if req.Email != "" && req.Email != username {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Email must match username")
		return
	}
	userActivity, err := h.service.ShowUserActivity(c.Request.Context(), username, req.Days)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, userActivity, "")
}

type ShowUserDatasetSummaryRequest struct {
	Dataset string `json:"dataset"`
}

// ShowUserDatasetSummary handle show user dataset summary
func (h *Handler) ShowUserDatasetSummary(c *gin.Context) {
	var req ShowUserDatasetSummaryRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	userDatasetSummary, err := h.service.ShowUserDatasetSummary(c.Request.Context(), username, req.Dataset)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, userDatasetSummary, "")
}

// ShowUserSummary handle show user summary
func (h *Handler) ShowUserSummary(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	userSummary, err := h.service.ShowUserSummary(c.Request.Context(), username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, userSummary, "")
}

// ShowUserStorage handle show user storage
func (h *Handler) ShowUserStorage(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	userStorage, err := h.service.ShowUserStorage(c.Request.Context(), username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, userStorage, "")
}

// ShowUserQuota handle show user quota
func (h *Handler) ShowUserQuota(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	userQuota, err := h.service.ShowUserQuota(c.Request.Context(), username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, userQuota, "")
}

// ShowUserIndex handle show user index
func (h *Handler) ShowUserIndex(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	userIndex, err := h.service.ShowUserIndex(c.Request.Context(), username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, userIndex, "")
}

// UpdateUserRoleHTTPRequest update user role request
type UpdateUserRoleHTTPRequest struct {
	RoleName string `json:"role_name" binding:"required"`
}

// UpdateUserRole handle update user role
func (h *Handler) UpdateUserRole(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	var req UpdateUserRoleHTTPRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Role name is required")
		return
	}

	result, err := h.service.UpdateUserRole(c.Request.Context(), username, req.RoleName)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, result, "")
}

// ShowUserPermission handle show user permission
func (h *Handler) ShowUserPermission(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	permissions, err := h.service.ShowUserPermission(c.Request.Context(), username)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, permissions, "")
}

// ShowUsersSummary handle show users summary
func (h *Handler) ShowUsersSummary(c *gin.Context) {
	usersSummary, err := h.service.ShowUsersSummary()
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, usersSummary, "")
}

type ShowUsersActivityRequest struct {
	Days   *int `json:"days"`
	Window *int `json:"window"`
}

// ShowUsersActivity handle show users activity
func (h *Handler) ShowUsersActivity(c *gin.Context) {
	var req ShowUsersActivityRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}
	usersActivity, err := h.service.ShowUsersActivity(req.Days, req.Window)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, usersActivity, "")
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
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	pageIndex, pageSize, _, err := enterpriseReportPage(c, false)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	usersReports, err := h.service.ListUsersReports(pageIndex, pageSize, req.Status, req.Plan, req.Days)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, usersReports, "")
}

// ListUsersStorage handle show users storage
func (h *Handler) ListUsersStorage(c *gin.Context) {

	pageIndex, pageSize, top, err := enterpriseReportPage(c, true)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	usersStorage, err := h.service.ListUsersStorage(pageIndex, pageSize, top)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, usersStorage, "")
}

// ListUsersDocuments handle show users documents
func (h *Handler) ListUsersDocuments(c *gin.Context) {

	pageIndex, pageSize, top, err := enterpriseReportPage(c, true)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	usersDocuments, err := h.service.ListUsersDocuments(pageIndex, pageSize, top)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, usersDocuments, "")
}

// ListUsersIndex handle show users index
func (h *Handler) ListUsersIndex(c *gin.Context) {

	pageIndex, pageSize, top, err := enterpriseReportPage(c, true)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	usersIndex, err := h.service.ListUsersIndex(pageIndex, pageSize, top)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, usersIndex, "")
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
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	pageIndex, pageSize, top, err := enterpriseReportPage(c, true)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	usersQuota, err := h.service.ListUsersQuota(pageIndex, pageSize, top, request.QuotaThreshold, request.Plan, request.Days)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, usersQuota, "")
}

// ShowUsersQuotaSummary handle show users quota summary
func (h *Handler) ShowUsersQuotaSummary(c *gin.Context) {
	usersQuotaSummary, err := h.service.ShowUsersQuotaSummary()
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, usersQuotaSummary, "")
}

// ShowDataSummary handle show data summary
func (h *Handler) ShowDataSummary(c *gin.Context) {
	dataSummary, err := h.service.ShowDataSummary()
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, dataSummary, "")
}

// ShowDataOrphan handle show data orphan
func (h *Handler) ShowDataOrphan(c *gin.Context) {
	dataOrphan, err := h.service.ShowDataOrphan()
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, dataOrphan, "")
}

// ShowDataStorage handle show data storage
func (h *Handler) ShowDataStorage(c *gin.Context) {
	dataStorage, err := h.service.ShowDataStorage()
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, dataStorage, "")
}

// ShowDataIndex handle show data index
func (h *Handler) ShowDataIndex(c *gin.Context) {
	dataIndex, err := h.service.ShowDataIndex()
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, dataIndex, "")
}

type PurgeOrphanDataRequest struct {
	Preview bool `json:"preview"`
}

// PurgeOrphanData handle purge orphan data
func (h *Handler) PurgeOrphanData(c *gin.Context) {
	var request PurgeOrphanDataRequest
	if err := c.ShouldBindJSON(&request); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}
	result, err := h.service.PurgeOrphanData(request.Preview)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, result, "")
}

type PurgeUserDataRequest struct {
	Preview bool `json:"preview"`
}

// PurgeUserData handle purge user data
func (h *Handler) PurgeUserData(c *gin.Context) {
	var request PurgeUserDataRequest
	if err := c.ShouldBindJSON(&request); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	result, err := h.service.PurgeUserData(c.Request.Context(), username, request.Preview)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, result, "")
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
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	result, err := h.service.PurgeUsersData(request.Preview, request.Days, request.Plan, request.UserStatus)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, "User not found")
			return
		}
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, result, "")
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
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, ingestionTasksSummary, "")
}

func (h *Handler) ListUserDatasets(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	datasets, err := h.service.ListUserDatasets(c.Request.Context(), username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, err.Error())
		} else {
			common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		}
		return
	}

	common.SuccessWithData(c, datasets, "")
}

func (h *Handler) ListUserAgents(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	agents, err := h.service.ListUserAgents(c.Request.Context(), username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, err.Error())
		} else {
			common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		}
		return
	}

	common.SuccessWithData(c, agents, "")
}

func (h *Handler) ListUserChats(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	chats, err := h.service.ListUserChats(c.Request.Context(), username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, err.Error())
		} else {
			common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		}
		return
	}

	common.SuccessWithData(c, chats, "")
}

func (h *Handler) ListUserSearches(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	searches, err := h.service.ListUserSearches(c.Request.Context(), username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, err.Error())
		} else {
			common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		}
		return
	}

	common.SuccessWithData(c, searches, "")
}

func (h *Handler) ListUserModels(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	models, err := h.service.ListUserModels(c.Request.Context(), username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, err.Error())
		} else {
			common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		}
		return
	}

	common.SuccessWithData(c, models, "")
}

func (h *Handler) ListUserFiles(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	files, err := h.service.ListUserFiles(c.Request.Context(), username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, err.Error())
		} else {
			common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		}
		return
	}

	common.SuccessWithData(c, files, "")
}

func (h *Handler) ListResources(c *gin.Context) {
	resources, err := h.service.ListResources()
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, resources, "")
}

func (h *Handler) GetSystemFingerprint(c *gin.Context) {
	fingerprint, err := h.service.GetSystemFingerprint()
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, fingerprint, "")
}

func (h *Handler) SetSystemLicense(c *gin.Context) {
	var req SetSystemLicenseRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	err := h.service.SetSystemLicense(req.License)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessNoData(c, "System license set successfully")
}

func (h *Handler) ShowSystemLicense(c *gin.Context) {
	check, ok := c.GetQuery("check")
	if !ok {
		check = "false"
	}
	checkFlag, err := strconv.ParseBool(check)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}
	systemLicense, err := h.service.ShowSystemLicense(checkFlag)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}

	common.SuccessWithData(c, systemLicense, "")
}

func (h *Handler) UpdateSystemLicenseConfig(c *gin.Context) {
	var req SetSystemLicenseConfigRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}
	result, err := h.service.UpdateSystemLicenseConfig(req.TimeRecordSaveInterval, req.TimeRecordTaskDuration)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "System license config updated successfully")
}

func (h *Handler) GenerateUserAPIKey(c *gin.Context) {
	username := c.Param("username")

	apiKey, err := h.service.GenerateUserAPIKey(c.Request.Context(), username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, err.Error())
		} else {
			common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		}
		return
	}

	common.SuccessWithData(c, apiKey, "API key generated successfully")
}

func (h *Handler) ListUserAPIKeys(c *gin.Context) {
	username := c.Param("username")
	if username == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	result, err := h.service.ListUserAPIKeys(c.Request.Context(), username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, err.Error())
		} else {
			common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		}
		return
	}

	common.SuccessWithData(c, result, "API keys listed successfully")
}

func (h *Handler) DeleteUserAPIKey(c *gin.Context) {
	username := c.Param("username")
	key := c.Param("key")
	if username == "" || key == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username and key are required")
		return
	}

	result, err := h.service.DeleteUserAPIKey(c.Request.Context(), username, key)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, err.Error())
		} else {
			common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		}
		return
	}

	common.SuccessWithData(c, result, "API key deleted successfully")
}

// These community endpoints report unsupported operations without reading license material.
func (h *Handler) GetFingerprint(c *gin.Context) {
	common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeServerError, nil, "method not implemented")
}

func (h *Handler) SetLicense(c *gin.Context) {
	common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeServerError, nil, "method not implemented")
}

func (h *Handler) UpdateLicenseConfig(c *gin.Context) {
	common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeServerError, nil, "method not implemented")
}

func (h *Handler) ShowLicense(c *gin.Context) {
	common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeServerError, nil, "method not implemented")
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
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	providers, err := h.service.ListUserProviders(c.Request.Context(), username)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, err.Error())
		} else {
			common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		}
		return
	}

	common.SuccessWithData(c, providers, "")
}

func (h *Handler) ListUserProviderInstances(c *gin.Context) {
	userName := c.Param("username")
	if userName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	providerName := c.Param("provider_name")
	if providerName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Provider name is required")
		return
	}

	instances, err := h.service.ListUserProviderInstances(c.Request.Context(), userName, providerName)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, err.Error())
		} else {
			common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		}
		return
	}

	common.SuccessWithData(c, instances, "")
}

func (h *Handler) ListUserProviderInstanceModels(c *gin.Context) {
	userName := c.Param("username")
	if userName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	providerName := c.Param("provider_name")
	if providerName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Provider name is required")
		return
	}

	instanceName := c.Param("instance_name")
	if instanceName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Instance name is required")
		return
	}

	models, err := h.service.ListUserProviderInstanceModels(c.Request.Context(), userName, providerName, instanceName)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, err.Error())
		} else {
			common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		}
		return
	}

	common.SuccessWithData(c, models, "")
}

func (h *Handler) ListUserDefaultModels(c *gin.Context) {
	userName := c.Param("username")
	if userName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Username is required")
		return
	}

	models, err := h.service.ListUserDefaultModels(c.Request.Context(), userName)
	if err != nil {
		if errors.Is(err, ErrUserNotFound) {
			common.ResponseWithHttpCodeData(c, http.StatusNotFound, common.CodeNotFound, nil, err.Error())
		} else {
			common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, err.Error())
		}
		return
	}

	common.SuccessWithData(c, models, "")
}

func (h *Handler) ListModelProviders(c *gin.Context) {
	if h.catalog == nil {
		common.ResponseWithHttpCodeData(c, http.StatusServiceUnavailable, http.StatusServiceUnavailable, nil, "provider catalog unavailable")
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
			common.ErrorWithCode(c, common.CodeNotFound, err.Error())
			return
		}

		common.SuccessWithData(c, providers, "success")
		return
	}

	providers, code, err := h.service.ListModelProviders(c.Request.Context(), c.GetString("user_id"), h.catalog)
	if err != nil {
		common.ErrorWithCode(c, code, err.Error())
		return
	}
	common.SuccessWithData(c, providers, "")
}

func (h *Handler) ShowProvider(c *gin.Context) {
	if h.catalog == nil {
		common.ResponseWithHttpCodeData(c, http.StatusServiceUnavailable, http.StatusServiceUnavailable, nil, "provider catalog unavailable")
		return
	}
	providerName := c.Param("provider_name")
	if providerName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Provider name is required")
		return
	}

	provider, err := h.catalog.GetProviderByName(providerName)
	if err != nil {
		common.ErrorWithCode(c, common.CodeNotFound, err.Error())
		return
	}
	common.SuccessWithData(c, provider, "success")
}

func (h *Handler) ListModels(c *gin.Context) {
	if h.catalog == nil {
		common.ResponseWithHttpCodeData(c, http.StatusServiceUnavailable, http.StatusServiceUnavailable, nil, "provider catalog unavailable")
		return
	}
	providerName := c.Param("provider_name")
	if providerName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Provider name is required")
		return
	}
	models, err := h.catalog.ListModels(providerName)
	if err != nil {
		common.ErrorWithCode(c, common.CodeNotFound, err.Error())
		return
	}
	common.SuccessWithData(c, models, "success")
}

func (h *Handler) ShowProviderModel(c *gin.Context) {
	if h.catalog == nil {
		common.ResponseWithHttpCodeData(c, http.StatusServiceUnavailable, http.StatusServiceUnavailable, nil, "provider catalog unavailable")
		return
	}
	providerName := c.Param("provider_name")
	if providerName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Provider name is required")
		return
	}
	modelName := c.Param("model_name")
	if modelName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Model name is required")
		return
	}
	model, err := h.catalog.GetModelByName(providerName, modelName)
	if err != nil {
		common.ErrorWithCode(c, common.CodeNotFound, err.Error())
		return
	}
	common.SuccessWithData(c, model.CatalogDetail(), "success")
}

func (h *Handler) ShowRoleDefaultModels(c *gin.Context) {
	role := c.Param("role_name")
	if strings.TrimSpace(role) == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "role name required")
		return
	}
	result, err := h.service.ShowRoleDefaultModels(role)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "")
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
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "role, type and one model selector required")
		return
	}
	var model string
	if req.ModelID != nil {
		model = strconv.FormatInt(*req.ModelID, 10)
	} else {
		model = *req.ModelName
		parts := strings.Split(model, "@")
		if len(parts) != 3 {
			common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "invalid composite name")
			return
		}
		for _, part := range parts {
			if strings.TrimSpace(part) != part || part == "" {
				common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "invalid composite name")
				return
			}
		}
	}
	result, err := h.service.SetRoleDefaultModel(role, model, req.ModelType)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "")
}

type ResetRoleDefaultModelRequest struct {
	ModelType string `json:"model_type" binding:"required,oneof=chat vision embedding rerank asr tts ocr"`
}

func (h *Handler) ResetRoleDefaultModel(c *gin.Context) {
	role := c.Param("role_name")
	var req ResetRoleDefaultModelRequest
	if strings.TrimSpace(role) == "" || c.ShouldBindJSON(&req) != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "role and type required")
		return
	}
	result, err := h.service.ResetRoleDefaultModel(role, req.ModelType)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "")
}

type AddProviderRequest struct {
	ProviderName string `json:"provider_name" binding:"required"`
}

func (h *Handler) AddModelProvider(c *gin.Context) {
	var req AddProviderRequest
	if c.ShouldBindJSON(&req) != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "invalid model request")
		return
	}
	result, err := h.service.AddModelProvider(c.GetString("user_id"), req.ProviderName)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "")
}

type DeleteProviderRequest struct {
	ProviderNames []string `json:"provider_names" binding:"required,min=1,max=100,dive,required"`
}

func (h *Handler) DeleteModelProvider(c *gin.Context) {
	var req DeleteProviderRequest
	if c.ShouldBindJSON(&req) != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "invalid model request")
		return
	}
	result, err := h.service.DeleteModelProviders(c.GetString("user_id"), req.ProviderNames)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "")
}

type AddModelInstanceRequest struct {
	InstanceName string `json:"instance_name" binding:"required"`
}

func (h *Handler) AddModelInstance(c *gin.Context) {
	var req AddModelInstanceRequest
	if c.ShouldBindJSON(&req) != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "invalid model request")
		return
	}
	result, err := h.service.AddModelInstance(c.GetString("user_id"), c.Param("provider_name"), req.InstanceName)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "")
}

type DropModelInstanceRequest struct {
	InstanceNames []string `json:"instance_names" binding:"required,min=1,max=100,dive,required"`
}

func (h *Handler) DeleteModelInstance(c *gin.Context) {
	var req DropModelInstanceRequest
	if c.ShouldBindJSON(&req) != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "invalid model request")
		return
	}
	result, err := h.service.DeleteModelInstances(c.GetString("user_id"), c.Param("provider_name"), req.InstanceNames)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "")
}

type AddModelsRequest struct {
	ModelNames []string `json:"model_names" binding:"required,min=1,max=100,dive,required"`
}

func (h *Handler) AddModels(c *gin.Context) {
	var req AddModelsRequest
	if c.ShouldBindJSON(&req) != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "invalid model request")
		return
	}
	result, err := h.service.AddModels(c.GetString("user_id"), c.Param("provider_name"), c.Param("instance_name"), req.ModelNames)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "")
}

type DropModelsRequest struct {
	ModelNames []string `json:"model_names" binding:"required,min=1,max=100,dive,required"`
}

func (h *Handler) DeleteModels(c *gin.Context) {
	var req DropModelsRequest
	if c.ShouldBindJSON(&req) != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "invalid model request")
		return
	}
	result, err := h.service.DeleteModels(c.GetString("user_id"), c.Param("provider_name"), c.Param("instance_name"), req.ModelNames)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "")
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
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "")
}

func (h *Handler) ShowProviderInstance(c *gin.Context) {
	result, err := h.service.ShowProviderInstance(c.GetString("user_id"), c.Param("provider_name"), c.Param("instance_name"))
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "")
}

func (h *Handler) ShowProviderInstanceBalance(c *gin.Context) {
	result, err := h.service.ShowProviderInstanceBalance(c.GetString("user_id"), c.Param("provider_name"), c.Param("instance_name"))
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "")
}

func (h *Handler) CheckInstanceConnection(c *gin.Context) {
	result, err := h.service.CheckInstanceConnection(c.GetString("user_id"), c.Param("provider_name"), c.Param("instance_name"))
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "")
}

func (h *Handler) CheckProviderConnection(c *gin.Context) {
	var req CheckConnectionRequest
	if c.ShouldBindJSON(&req) != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "invalid model request")
		return
	}
	result, err := h.service.CheckProviderConnection(c.GetString("user_id"), c.Param("provider_name"), req.Region, *req.APIKey, req.BaseURL)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "")
}

func (h *Handler) AlterProviderInstance(c *gin.Context) {
	var req AlterProviderInstanceRequest
	if c.ShouldBindJSON(&req) != nil || (req.InstanceName == "" && req.APIKey == nil) {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "invalid model request")
		return
	}
	key := ""
	if req.APIKey != nil {
		key = *req.APIKey
	}
	result, err := h.service.AlterProviderInstance(c.GetString("user_id"), c.Param("provider_name"), c.Param("instance_name"), req.InstanceName, key)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "")
}

func (h *Handler) ListInstanceModels(c *gin.Context) {
	result, err := h.service.ListInstanceModels(c.GetString("user_id"), c.Param("provider_name"), c.Param("instance_name"))
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "")
}

func (h *Handler) EnableOrDisableModel(c *gin.Context) {
	var req EnableOrDisableModelRequest
	if c.ShouldBindJSON(&req) != nil || c.Param("model_name") == "/" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "invalid model request")
		return
	}
	result, err := h.service.EnableOrDisableModel(c.GetString("user_id"), c.Param("provider_name"), c.Param("instance_name"), strings.TrimPrefix(c.Param("model_name"), "/"), req.ModelID, req.Status)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "")
}

func (h *Handler) ShowUsersPlanSummary(c *gin.Context) {
	data, err := h.service.ShowUsersPlanSummary()
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, data, "")
}

func (h *Handler) ShowUsersPlan(c *gin.Context) {
	var quota int
	if raw, ok := c.GetQuery("quota"); ok {
		var err error
		quota, err = strconv.Atoi(raw)
		if err != nil || quota < 0 || quota > 100 || len(c.QueryArray("quota")) != 1 {
			common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "quota must be an integer from 0 to 100")
			return
		}
	}
	result, err := h.service.ShowUsersPlanQuota(quota)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "")
}

func (h *Handler) ListRolesWithPermission(c *gin.Context) {
	common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, "list roles with permission is not supported")
}

func (h *Handler) DownloadSensitiveWords(c *gin.Context) {
	common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, "download sensitive words is not supported")
}

func (h *Handler) UploadSensitiveWords(c *gin.Context) {
	common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, "upload sensitive words is not supported")
}

func (h *Handler) BindVerificationEmail(c *gin.Context) {
	common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, "bind verification email is not supported")
}

func (h *Handler) ShowVerificationEmail(c *gin.Context) {
	common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, "show verification email is not supported")
}

func (h *Handler) ShowWhiteList(c *gin.Context) {
	common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, "show white list is not supported")
}

func (h *Handler) AddWhiteList(c *gin.Context) {
	common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, "add white list is not supported")
}

func (h *Handler) BatchAddWhiteList(c *gin.Context) {
	common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, "batch add white list is not supported")
}

func (h *Handler) UpdateWhiteList(c *gin.Context) {
	common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, "update white list is not supported")
}

func (h *Handler) DeleteWhiteList(c *gin.Context) {
	common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, "delete white list is not supported")
}

func (h *Handler) BatchDeleteWhiteList(c *gin.Context) {
	common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, "batch delete white list is not supported")
}

func (h *Handler) ListLogs(c *gin.Context) {
	query, err := url.ParseQuery(c.Request.URL.RawQuery)
	name := query.Get("user_name")
	for key, values := range query {
		if (key != "user_name" && key != "days") || len(values) != 1 {
			err = errors.New("invalid operation log query")
			break
		}
	}
	if err != nil || strings.TrimSpace(name) == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Invalid operation log query")
		return
	}
	days := 7
	if query.Has("days") {
		raw := query.Get("days")
		days, err = strconv.Atoi(raw)
		if err != nil || days <= 0 || strings.HasPrefix(raw, "+") || len(raw) > 19 {
			common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Invalid days")
			return
		}
	}
	rows, err := h.service.ListLogs(c.Request.Context(), name, days)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, rows, "success")
}

// tokenStatsQuery rejects malformed or repeated arguments before dispatch.
// A supplied blank never broadens a query to the default reporting window.
func tokenStatsQuery(c *gin.Context, extra ...string) (url.Values, bool) {
	query, err := url.ParseQuery(c.Request.URL.RawQuery)
	allowed := map[string]bool{"from": true, "to": true}
	for _, key := range extra {
		allowed[key] = true
	}
	for key, values := range query {
		if !allowed[key] || len(values) != 1 || strings.TrimSpace(values[0]) == "" {
			err = errors.New("invalid statistics query")
			break
		}
	}
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Invalid statistics query")
		return nil, false
	}
	now := time.Now().UTC()
	from, to := query.Get("from"), query.Get("to")
	if from == "" {
		from = now.AddDate(0, 0, -7).Format(time.DateOnly)
	}
	if to == "" {
		to = now.Format(time.DateTime)
	}
	from, to, err = common.TokenStatsRange(from, to)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return nil, false
	}
	query.Set("from", from)
	query.Set("to", to)
	return query, true
}

func (h *Handler) GetTokenStats(c *gin.Context) {
	query, ok := tokenStatsQuery(c, "user_name", "granularity")
	if !ok {
		return
	}
	name := query.Get("user_name")
	if name == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "User name is required")
		return
	}
	granularity := strings.ToLower(query.Get("granularity"))
	switch granularity {
	case "":
		granularity = "hour"
	case "hour", "day", "month":
	default:
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Invalid granularity")
		return
	}
	result, err := h.service.GetTokenStats(c.Request.Context(), name, query.Get("from"), query.Get("to"), granularity)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "success")
}

func (h *Handler) GetTokenUsersStats(c *gin.Context) {
	query, ok := tokenStatsQuery(c, "top")
	if !ok {
		return
	}
	top, err := strconv.Atoi(query.Get("top"))
	if err != nil || top <= 0 || strings.HasPrefix(query.Get("top"), "+") {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Invalid top")
		return
	}
	result, err := h.service.GetTokenUsersStats(query.Get("from"), query.Get("to"), top)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "success")
}

func (h *Handler) GetTokenStatsSummary(c *gin.Context) {
	query, ok := tokenStatsQuery(c)
	if !ok {
		return
	}
	result, err := h.service.GetTokenStatsSummary(query.Get("from"), query.Get("to"))
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, err.Error())
		return
	}
	common.SuccessWithData(c, result, "success")
}
