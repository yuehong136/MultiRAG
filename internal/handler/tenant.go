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
	"net/http"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/entity/models"
	"multirag/internal/service"
)

// TenantHandler tenant handler
type TenantHandler struct {
	tenantService *service.TenantService
	userService   *service.UserService
}

// NewTenantHandler create tenant handler
func NewTenantHandler(tenantService *service.TenantService, userService *service.UserService) *TenantHandler {
	return &TenantHandler{
		tenantService: tenantService,
		userService:   userService,
	}
}

// GetModels lists the current tenant's default models.
func (h *TenantHandler) GetModels(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ResponseWithCodeData(c, errorCode, nil, errorMessage)
		return
	}

	include := c.QueryArray("include_builtin")
	if len(include) > 1 || len(include) == 1 && include[0] != "true" && include[0] != "false" {
		common.ResponseWithHttpCodeData(c, http.StatusUnprocessableEntity, common.CodeBadRequest, nil, "Invalid boolean query parameter")
		return
	}
	defaultModels, err := h.tenantService.ListTenantDefaultModelsWithContext(c.Request.Context(), user.ID)
	if modelRepairFailed(c, err) {
		return
	}
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeExceptionError, false, "default models unavailable")
		return
	}
	rows := make([]gin.H, 0, len(defaultModels))
	for _, item := range defaultModels {
		// A numeric binding is an explicit CLI choice. Never synthesize a
		// registration ID for it or coerce it to a JSON string.
		var id any = ""
		if item.ModelID != nil {
			id = item.ModelID
		}
		kind := item.ModelType
		if kind == "llm" && (item.ModelID == nil || models.IsRegisteredModelID(string(*item.ModelID))) {
			kind = "chat"
		}
		if kind == "image2text" {
			kind = "vision"
		}
		rows = append(rows, gin.H{
			"model_id": id, "model_type": kind, "model_provider": item.ModelProvider,
			"model_instance": item.ModelInstance, "model_name": item.ModelName, "enable": item.Enable,
		})
	}
	result := gin.H{"models": rows}
	if len(include) == 1 && include[0] == "true" {
		builtin, err := h.tenantService.AvailableBuiltinEmbedding(c.Request.Context(), user.ID)
		if err != nil {
			common.ResponseWithCodeData(c, common.CodeExceptionError, nil, "default models unavailable")
			return
		}
		choices := []gin.H{}
		if builtin != nil {
			choices = append(choices, gin.H{
				"model_id": "", "model_type": builtin.ModelType, "model_provider": builtin.ModelProvider,
				"model_instance": builtin.ModelInstance, "model_name": builtin.ModelName, "enable": builtin.Enable,
			})
		}
		result["builtin_models"] = choices
	}
	common.SuccessWithData(c, result, "success")
}

// SetModelRequest is the payload used to select a tenant default model.
type SetModelRequest struct {
	ModelID       modelSelectionID `json:"model_id"`
	ModelProvider string           `json:"model_provider"`
	ModelInstance string           `json:"model_instance"`
	ModelName     string           `json:"model_name"`
	ModelType     string           `json:"model_type" binding:"required"`
}

// SetModels updates one of the current tenant's default models.
func (h *TenantHandler) SetModels(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ResponseWithCodeData(c, errorCode, nil, errorMessage)
		return
	}

	var req SetModelRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Invalid request body: "+err.Error())
		return
	}

	var err error
	if req.ModelID.binding != nil {
		if e := validateModelSelection(req.ModelID.binding, req.ModelProvider, req.ModelInstance, req.ModelName); e != nil {
			common.ResponseWithCodeData(c, common.CodeBadRequest, nil, e.Error())
			return
		}
		err = h.tenantService.SetTenantDefaultModelByID(c.Request.Context(), user.ID, req.ModelType, *req.ModelID.binding)
	} else {
		err = h.tenantService.SetTenantDefaultModels(c.Request.Context(), user.ID, req.ModelProvider, req.ModelInstance, req.ModelName, req.ModelType, req.ModelID.registered)
	}
	if modelRepairFailed(c, err) {
		return
	}
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "default model unavailable")
		return
	}

	common.SuccessNoData(c, "success")
}

// TenantInfo get tenant information
// @Summary Get Tenant Information
// @Description Get current user's tenant information (owner tenant)
// @Tags tenants
// @Accept json
// @Produce json
// @Security ApiKeyAuth
// @Success 200 {object} map[string]interface{}
// @Router /v1/user/tenant_info [get]
func (h *TenantHandler) TenantInfo(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	tenantInfo, err := h.tenantService.GetTenantInfo(c.Request.Context(), user.ID)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeExceptionError, false, err.Error())
		return
	}

	if tenantInfo == nil {
		common.ResponseWithCodeData(c, common.CodeDataError, false, "Tenant not found!")
		return
	}

	common.SuccessWithData(c, tenantInfo, "success")
}

// TenantList get tenant list for current user
// @Summary Get Tenant List
// @Description Get all tenants that the current user belongs to
// @Tags tenants
// @Accept json
// @Produce json
// @Security ApiKeyAuth
// @Success 200 {object} map[string]interface{}
// @Router /v1/tenant/list [get]
func (h *TenantHandler) TenantList(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	tenantList, err := h.tenantService.GetTenantList(c.Request.Context(), user.ID)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeExceptionError, false, err.Error())
		return
	}

	common.SuccessWithData(c, tenantList, "success")
}

// CreateMetadataStore handles the create doc meta table request
// @Summary Create Doc Meta Table
// @Description Create the document metadata table for a tenant
// @Tags tenants
// @Accept json
// @Produce json
// @Security ApiKeyAuth
// @Success 200 {object} map[string]interface{}
// @Router /v1/tenant/metadata_store [post]
func (h *TenantHandler) CreateMetadataStore(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	// Use user.ID as tenant ID (user IS the tenant in user mode)
	tenantID := user.ID

	code, err := h.tenantService.CreateMetadataStore(c.Request.Context(), tenantID)
	if err != nil {
		common.ErrorWithCode(c, code, err.Error())
		return
	}

	common.SuccessNoData(c, "success")
}

// DeleteMetadataStore handles the delete doc meta table request
// @Summary Delete Metadata In Doc Engine
// @Description Delete the document metadata table for a tenant
// @Tags tenants
// @Accept json
// @Produce json
// @Security ApiKeyAuth
// @Success 200 {object} map[string]interface{}
// @Router /v1/tenant/metadata_store [delete]
func (h *TenantHandler) DeleteMetadataStore(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	// Use user.ID as tenant ID (user IS the tenant in user mode)
	tenantID := user.ID

	code, err := h.tenantService.DeleteMetadataStore(c.Request.Context(), tenantID)
	if err != nil {
		common.ErrorWithCode(c, code, err.Error())
		return
	}

	common.SuccessNoData(c, "success")
}

// InsertMetadataFromFile handles inserting document metadata from a JSON file
// @Summary Insert document metadata from JSON file
// @Description Internal: Insert metadata into tenant's metadata table from a JSON file
// @Tags tenants
// @Accept json
// @Produce json
// @Security ApiKeyAuth
// @Param request body common.DatasetImport true "insert metadata request"
// @Success 200 {object} map[string]interface{}
// @Router /v1/tenant/dev_insert_metadata_from_file [post]
func (h *TenantHandler) InsertMetadataFromFile(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	req, err := common.DecodeDatasetImport(c.Request.Body, true)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, err.Error())
		return
	}

	result, code, err := h.tenantService.InsertMetadataFromFile(c.Request.Context(), user.ID, req)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}

	common.SuccessWithData(c, result, "success")
}

// ListTenantMembers lists all non-owner members of a tenant.
// @Summary List tenant members
// @Tags tenants
// @Produce json
// @Param tenant_id path string true "Tenant ID"
// @Router /api/v1/tenants/{tenant_id}/users [get]
func (h *TenantHandler) ListTenantMembers(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	tenantID := c.Param("tenant_id")
	if tenantID == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "tenant_id is required")
		return
	}

	members, code, err := h.tenantService.ListMembers(c.Request.Context(), user.ID, tenantID)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.SuccessWithData(c, members, "success")
}

// AddTenantMember invites a user (by email) to the tenant.
// @Summary Invite a user to a tenant
// @Tags tenants
// @Accept json
// @Produce json
// @Param tenant_id path string true "Tenant ID"
// @Param request body service.AddMemberRequest true "Invite request"
// @Router /api/v1/tenants/{tenant_id}/users [post]
func (h *TenantHandler) AddTenantMember(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	tenantID := c.Param("tenant_id")
	if tenantID == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "tenant_id is required")
		return
	}

	var req service.AddMemberRequest
	if err := bindObjectJSON(c, &req); err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "invalid request body: "+err.Error())
		return
	}

	resp, code, err := h.tenantService.AddMember(c.Request.Context(), user.ID, tenantID, &req)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.SuccessWithData(c, resp, "success")
}

// RemoveTenantMember removes a user from the tenant.
// @Summary Remove a user from a tenant
// @Tags tenants
// @Accept json
// @Produce json
// @Param tenant_id path string true "Tenant ID"
// @Param request body object true "Remove member request" SchemaExample({"user_id":"string"})
// @Router /api/v1/tenants/{tenant_id}/users [delete]
func (h *TenantHandler) RemoveTenantMember(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	tenantID := c.Param("tenant_id")
	if tenantID == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "tenant_id is required")
		return
	}

	var body struct {
		UserID string `json:"user_id"`
	}
	if err := bindObjectJSON(c, &body); err != nil || body.UserID == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "user_id is required")
		return
	}

	code, err := h.tenantService.RemoveMember(c.Request.Context(), user.ID, tenantID, body.UserID)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.SuccessWithData(c, true, "success")
}

// AcceptTenantInvite accepts a pending team invitation, transitioning role invite → normal.
// @Summary Accept tenant invitation
// @Tags tenants
// @Produce json
// @Param tenant_id path string true "Tenant ID"
// @Router /api/v1/tenants/{tenant_id} [patch]
func (h *TenantHandler) AcceptTenantInvite(c *gin.Context) {
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, errorMessage)
		return
	}

	tenantID := c.Param("tenant_id")
	if tenantID == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "tenant_id is required")
		return
	}

	code, err := h.tenantService.AcceptInvite(c.Request.Context(), user.ID, tenantID)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.SuccessWithData(c, true, "success")
}
