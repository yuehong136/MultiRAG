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
	"errors"
	"io"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/service"
)

// ListAPIKeys list all API keys for the current user's tenant
func (h *SystemHandler) ListAPIKeys(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}

	// Get user's tenant with owner role
	userTenantDAO := dao.NewUserTenantDAO()
	tenants, err := userTenantDAO.GetByUserIDAndRole(c.Request.Context(), dao.DB, user.ID, "owner")
	if err != nil || len(tenants) == 0 {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "Tenant not found")
		return
	}
	tenantID := tenants[0].TenantID

	keys, err := h.systemService.ListAPIKeys(c.Request.Context(), tenantID)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "Failed to list keys")
		return
	}

	common.SuccessWithData(c, keys, "success")
}

// CreateKey creates a new API key for the current user's tenant
func (h *SystemHandler) CreateKey(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}

	// Get user's tenant with owner role
	userTenantDAO := dao.NewUserTenantDAO()
	tenants, err := userTenantDAO.GetByUserIDAndRole(c.Request.Context(), dao.DB, user.ID, "owner")
	if err != nil || len(tenants) == 0 {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "Tenant not found")
		return
	}
	tenantID := tenants[0].TenantID

	// Parse request (name is optional, kept for API compatibility)
	var req service.CreateAPIKeyRequest
	if c.Request.ContentLength != 0 {
		if err := c.ShouldBind(&req); err != nil && !errors.Is(err, io.EOF) {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid key request")
			return
		}
	}

	key, err := h.systemService.CreateAPIKey(c.Request.Context(), tenantID, &req)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "Failed to create key")
		return
	}

	common.SuccessWithData(c, key, "success")
}

// DeleteKey deletes an API key
func (h *SystemHandler) DeleteKey(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}

	// Get user's tenant with owner role
	userTenantDAO := dao.NewUserTenantDAO()
	tenants, err := userTenantDAO.GetByUserIDAndRole(c.Request.Context(), dao.DB, user.ID, "owner")
	if err != nil || len(tenants) == 0 {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "Tenant not found")
		return
	}
	tenantID := tenants[0].TenantID

	// Get key from path parameter
	key := c.Param("key")
	if key == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Key is required")
		return
	}

	if err := h.systemService.DeleteAPIKey(c.Request.Context(), tenantID, key); err != nil {
		common.ResponseWithCodeData(c, common.CodeServerError, nil, "Failed to delete key")
		return
	}

	common.SuccessWithData(c, true, "success")
}
