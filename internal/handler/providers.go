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
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity/models"
	"multirag/internal/service"
	"net/http"
	"strings"
	"time"

	"github.com/gin-gonic/gin"
)

// ProviderHandler provider handler
type ProviderHandler struct {
	userService          *service.UserService
	modelProviderService *service.ModelProviderService
	userTenantDAO        *dao.UserTenantDAO
}

// NewProviderHandler create provider handler
func NewProviderHandler(userService *service.UserService, modelProviderService *service.ModelProviderService) *ProviderHandler {
	return &ProviderHandler{
		userService:          userService,
		modelProviderService: modelProviderService,
		userTenantDAO:        dao.NewUserTenantDAO(),
	}
}

func (h *ProviderHandler) ListProviders(c *gin.Context) {
	page, ok := inventoryPageFromRequest(c)
	if !ok {
		return
	}
	available, ok := inventoryFlag(c, "available")
	if !ok {
		return
	}
	userID := c.GetString("user_id")
	rows, code, err := h.modelProviderService.ProviderInventory(c.Request.Context(), userID, available, page.size != 0)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, "provider inventory unavailable")
		return
	}
	page.respond(c, rows)
}

type AddProviderRequest struct {
	ProviderName string `json:"provider_name" binding:"required"`
}

func (h *ProviderHandler) AddProvider(c *gin.Context) {

	var req AddProviderRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, false, err.Error())
		return
	}

	userID := c.GetString("user_id")

	errorCode, err := h.modelProviderService.AddModelProvider(c.Request.Context(), req.ProviderName, userID)
	if err != nil || errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, err.Error())
		return
	}

	common.SuccessWithMessage(c, "success")
}

func (h *ProviderHandler) DeleteProvider(c *gin.Context) {
	providerName := c.Param("provider_name")
	if providerName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Provider name is required")
		return
	}

	userID := c.GetString("user_id")

	errorCode, err := h.modelProviderService.DeleteModelProvider(c.Request.Context(), userID, providerName)
	if err != nil || errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, err.Error())
		return
	}

	common.SuccessWithMessage(c, "success")
}

func (h *ProviderHandler) ShowProvider(c *gin.Context) {
	providerName := c.Param("provider_name")
	if providerName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Provider name is required")
		return
	}

	provider, err := dao.GetModelProviderManager().GetProviderByName(providerName)
	if err != nil {
		common.ErrorWithCode(c, common.CodeNotFound, err.Error())
		return
	}
	common.SuccessWithData(c, provider, "success")
}

func (h *ProviderHandler) ListModels(c *gin.Context) {
	providerName := c.Param("provider_name")
	if providerName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Provider name is required")
		return
	}
	page, ok := inventoryPageFromRequest(c)
	if !ok {
		return
	}
	if page.size > 0 {
		if len(c.QueryArray("region")) > 1 {
			common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "duplicate region")
			return
		}
		presets, err := h.modelProviderService.ProviderPresets(c.Request.Context(), c.GetString("user_id"), providerName, c.Query("region"))
		if err != nil {
			common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "provider catalog unavailable")
			return
		}
		page.respond(c, presets)
		return
	}
	models, err := dao.GetModelProviderManager().ListModels(providerName)
	if err != nil {
		common.ErrorWithCode(c, common.CodeNotFound, err.Error())
		return
	}
	common.SuccessWithData(c, models, "success")
}

func (h *ProviderHandler) ShowModel(c *gin.Context) {
	providerName := c.Param("provider_name")
	if providerName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Provider name is required")
		return
	}
	modelName := strings.TrimPrefix(c.Param("model_name"), "/")
	if modelName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Model name is required")
		return
	}
	model, err := dao.GetModelProviderManager().GetModelByName(providerName, modelName)
	if err != nil {
		common.ErrorWithCode(c, common.CodeNotFound, err.Error())
		return
	}
	common.SuccessWithData(c, model.CatalogDetail(), "success")
}

func (h *ProviderHandler) CreateProviderInstance(c *gin.Context) {
	h.saveInstance(c, "")
}

func (h *ProviderHandler) saveInstance(c *gin.Context, selector string) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithHttpCodeData(c, http.StatusUnauthorized, code, nil, message)
		return
	}
	fields, err := objectRequest(c)
	invalid := func() { common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Invalid instance changes") }
	if err != nil || len(fields) == 0 || len(fields) == 1 && fields["verify"] != nil {
		invalid()
		return
	}
	for key, value := range fields {
		switch key {
		case "instance_name", "api_key", "region", "base_url", "model_info", "model_ids", "custom_model", "custom_models", "clear_api_key", "verify":
		default:
			invalid()
			return
		}
		if bytes.Equal(value, []byte("null")) {
			invalid()
			return
		}
	}
	raw, err := json.Marshal(fields)
	if err != nil {
		invalid()
		return
	}
	var req service.InstanceChange
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&req); err != nil {
		invalid()
		return
	}
	instance, code, err := h.modelProviderService.SaveInstance(c.Request.Context(), user.ID, c.Param("provider_name"), selector, req)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, "Unable to save provider instance")
		return
	}
	common.SuccessWithData(c, instance, "success")
}

func (h *ProviderHandler) ListProviderInstances(c *gin.Context) {
	page, ok := inventoryPageFromRequest(c)
	if !ok {
		return
	}
	providerName := c.Param("provider_name")
	if providerName == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Provider name is required")
		return
	}

	userID := c.GetString("user_id")

	instances, errorCode, err := h.modelProviderService.ListProviderInstances(c.Request.Context(), providerName, userID)
	if err != nil || errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, err.Error())
		return
	}

	page.respond(c, instances)
}

func (h *ProviderHandler) ShowProviderInstance(c *gin.Context) {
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

	userID := c.GetString("user_id")

	// Get tenant ID from user
	instance, errorCode, err := h.modelProviderService.ShowProviderInstance(c.Request.Context(), providerName, instanceName, userID)
	if err != nil || errorCode != common.CodeSuccess {
		common.ErrorWithCode(c, errorCode, err.Error())
		return
	}

	common.SuccessWithData(c, instance, "success")
}

func (h *ProviderHandler) ShowInstanceBalance(c *gin.Context) {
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

	userID := c.GetString("user_id")

	balance, errorCode, err := h.modelProviderService.ShowInstanceBalance(c.Request.Context(), providerName, instanceName, userID)
	if err != nil || errorCode != common.CodeSuccess {
		message := "Unable to read provider balance"
		if err != nil && errorCode != common.CodeServerError {
			message = err.Error()
		}
		common.ErrorWithCode(c, errorCode, message)
		return
	}

	common.SuccessWithData(c, balance, "success")
}

// The CLI checks connectivity only. A model probe can incur usage, so a
// malformed or conflicting selector must never silently start one.
func providerProbeOptions(c *gin.Context, instance bool) (bool, string, bool) {
	q := c.Request.URL.Query()
	for key, values := range q {
		if len(values) != 1 || key != "connection_only" && (key != "model_id" || !instance) {
			return false, "", false
		}
	}
	only := q.Get("connection_only")
	if q.Has("connection_only") && only != "true" && only != "false" {
		return false, "", false
	}
	id := q.Get("model_id")
	if q.Has("model_id") && (!models.IsRegisteredModelID(id) || only == "true") {
		return false, "", false
	}
	return only == "true", id, true
}

func providerProbeResponse(c *gin.Context, report *service.ProviderVerification, code common.ErrorCode, err error) {
	if err == nil {
		if report == nil {
			common.SuccessNoData(c, "success")
			return
		}
		common.SuccessWithData(c, report, "success")
		return
	}
	message := "Provider connection failed"
	if errors.Is(err, models.ErrUnsupportedCapability) {
		message = "Provider connection check is unsupported"
	} else if errors.Is(err, context.DeadlineExceeded) {
		message = "Provider connection timed out"
	} else if errors.Is(err, context.Canceled) {
		message = "Provider connection cancelled"
	}
	if report != nil {
		common.ResponseWithCodeData(c, code, gin.H{"results": report.Results}, err.Error())
		return
	}
	common.ResponseWithCodeData(c, code, nil, message)
}

// CheckConnection validates submitted credentials without creating an instance.
func (h *ProviderHandler) CheckConnection(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	var req service.CheckConnectionRequest
	if err := bindObjectJSON(c, &req); err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid provider check payload.")
		return
	}
	only, _, ok := providerProbeOptions(c, false)
	if !ok {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Invalid provider check options")
		return
	}
	req.ConnectionOnly = only
	report, code, err := h.modelProviderService.CheckConnection(c.Request.Context(), c.Param("provider_name"), user.ID, req)
	providerProbeResponse(c, report, code, err)
}

func (h *ProviderHandler) CheckInstanceConnection(c *gin.Context) {
	providerName := c.Param("provider_name")
	if providerName == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Provider name is required")
		return
	}
	instanceName := c.Param("instance_name")
	if instanceName == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Instance name is required")
		return
	}
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		common.ResponseWithCodeData(c, errorCode, nil, errorMessage)
		return
	}
	only, modelID, ok := providerProbeOptions(c, true)
	if !ok {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Invalid provider check options")
		return
	}
	report, code, err := h.modelProviderService.CheckInstanceConnection(c.Request.Context(), providerName, instanceName, user.ID, modelID, service.CheckConnectionRequest{ConnectionOnly: only})
	providerProbeResponse(c, report, code, err)
}

func (h *ProviderHandler) AlterProviderInstance(c *gin.Context) {
	h.saveInstance(c, c.Param("instance_name"))
}

type DropProviderInstanceRequest struct {
	Instances []string `json:"instances" binding:"required"`
}

func (h *ProviderHandler) DropProviderInstance(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithHttpCodeData(c, http.StatusUnauthorized, code, nil, message)
		return
	}
	var req DropProviderInstanceRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Invalid instance deletion request")
		return
	}
	code, err := h.modelProviderService.DropProviderInstances(c.Request.Context(), c.Param("provider_name"), user.ID, req.Instances)
	if err != nil {
		message := err.Error()
		if code == common.CodeServerError {
			message = "Unable to delete provider instances"
		}
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	common.SuccessNoData(c, "success")
}

func (h *ProviderHandler) ListInstanceModels(c *gin.Context) {
	page, ok := inventoryPageFromRequest(c)
	if !ok {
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
	if strings.EqualFold(c.Query("supported"), "true") {
		models, err := h.modelProviderService.ListSupportedModels(c.Request.Context(), providerName, instanceName, c.GetString("user_id"))
		if err != nil {
			common.ErrorWithCode(c, common.CodeServerError, "Provider model listing failed")
			return
		}
		page.respond(c, models)
		return
	}
	models, err := h.modelProviderService.ListInstanceModels(c.Request.Context(), providerName, instanceName, c.GetString("user_id"))
	if modelRepairFailed(c, err) {
		return
	}
	if err != nil {
		common.ErrorWithCode(c, common.CodeNotFound, err.Error())
		return
	}
	page.respond(c, models)
}

type AlterModelRequest struct {
	ModelType any            `json:"model_type"`
	MaxTokens *int           `json:"max_tokens"`
	Extra     map[string]any `json:"extra"`
	ModelID   string         `json:"model_id"`
	Status    string         `json:"status"`
}

func (h *ProviderHandler) AlterModel(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithHttpCodeData(c, http.StatusUnauthorized, code, nil, message)
		return
	}
	var req AlterModelRequest
	fields, err := objectRequest(c)
	for key, value := range fields {
		if string(value) == "null" || (key != "model_id" && key != "model_type" && key != "max_tokens" && key != "extra" && key != "status") {
			common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Invalid model field")
			return
		}
	}
	data, _ := json.Marshal(fields)
	if err != nil || json.Unmarshal(data, &req) != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Invalid model status request")
		return
	}
	name := strings.TrimSpace(strings.TrimPrefix(c.Param("model_name"), "/"))
	id, status := strings.TrimSpace(req.ModelID), strings.TrimSpace(req.Status)
	if name == "" && id == "" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "model_name or model_id is required")
		return
	}
	if _, present := fields["status"]; present && status != "active" && status != "inactive" {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Status must be active or inactive")
		return
	}
	changes := map[string]any{}
	if status != "" {
		changes["status"] = status
	}
	if req.ModelType != nil {
		changes["model_type"] = req.ModelType
	}
	if req.MaxTokens != nil {
		changes["max_tokens"] = *req.MaxTokens
	}
	if req.Extra != nil {
		changes["extra"] = req.Extra
	}
	if len(changes) == 0 {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "At least one model update is required")
		return
	}
	model, code, err := h.modelProviderService.AlterModel(c.Request.Context(), c.Param("provider_name"), c.Param("instance_name"), name, user.ID, id, changes)
	if err != nil {
		message = err.Error()
		if code == common.CodeServerError {
			message = "Unable to update model status"
		}
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	common.SuccessWithData(c, model, "success")
}

type DropInstanceModelRequest struct {
	Names    []string `json:"model_name"`
	ModelIDs []string `json:"model_ids"`
	Models   []string `json:"models"`
}

func (h *ProviderHandler) DropInstanceModels(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithHttpCodeData(c, http.StatusUnauthorized, code, nil, message)
		return
	}
	var req DropInstanceModelRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		common.ResponseWithCodeData(c, common.CodeBadRequest, nil, "Invalid model deletion request")
		return
	}
	if req.Names != nil {
		if req.ModelIDs != nil || req.Models != nil {
			common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Conflicting model selectors")
			return
		}
		req.Models = req.Names
	}
	if len(req.ModelIDs) == 0 && len(req.Models) == 0 {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "model_ids or models is required")
		return
	}
	code, err := h.modelProviderService.DropInstanceModels(c.Request.Context(), c.Param("provider_name"), c.Param("instance_name"), user.ID, req.ModelIDs, req.Models)
	if err != nil {
		message := err.Error()
		if code == common.CodeServerError {
			message = "Unable to delete instance models"
		}
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	common.SuccessNoData(c, "success")
}

type ChatToModelRequest struct {
	ModelID      modelSelectionID `json:"model_id"`
	ProviderName string           `json:"provider_name"`
	InstanceName string           `json:"instance_name"`
	ModelName    string           `json:"model_name"`
	Message      *string          `json:"message"`
	Messages     []models.Message `json:"messages"`
	Stream       *bool            `json:"stream"`
	Thinking     *bool            `json:"thinking"`
	Effort       *string          `json:"effort"`
	Verbosity    *string          `json:"verbosity"`
}

func (h *ProviderHandler) ChatToModel(c *gin.Context) {
	var req ChatToModelRequest
	if err := c.ShouldBindJSON(&req); err != nil || req.ModelID.validate(req.ProviderName, req.InstanceName, req.ModelName) != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Provider, instance, model and message are required")
		return
	}
	messages, err := req.chatMessages()
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, err.Error())
		return
	}

	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithHttpCodeData(c, http.StatusUnauthorized, code, nil, message)
		return
	}

	apiConfig := models.APIConfig{Context: c.Request.Context(), ModelID: req.ModelID.binding, RegisteredModelID: req.ModelID.registered}
	chatConfig := models.ChatConfig{
		Thinking:  req.Thinking,
		Stream:    req.Stream,
		Stop:      &[]string{},
		Effort:    req.Effort,
		Verbosity: req.Verbosity,
	}

	// Keep the request snapshot private to middleware. Resolve credentials
	// once and complete authorization before writing any SSE headers.
	usage := common.ModelUsage{UserID: user.ID, Type: "chat", StartAt: time.Now()}
	defer func() {
		usage.Finish(err)
		c.Set("model_usage", usage)
	}()
	bound, errorCode, err := h.modelProviderService.PrepareUserChatModel(c.Request.Context(), req.ProviderName, req.InstanceName, req.ModelName, user.ID, &apiConfig, &chatConfig, &usage)
	if err != nil {
		common.ErrorWithCode(c, errorCode, "Model request failed")
		return
	}
	// Check if it's a stream request
	if req.Stream != nil && *req.Stream {
		disableWriteDeadlineForSSE(c)
		// Set SSE headers
		c.Header("Content-Type", "text/event-stream")
		c.Header("Cache-Control", "no-cache")
		c.Header("Connection", "keep-alive")
		c.Writer.WriteHeader(http.StatusOK)
		c.Writer.Flush()

		// Create sender function that writes directly to response
		sender := func(content, reasoningContent *string) error {
			if err := c.Request.Context().Err(); err != nil {
				return err
			}
			// Check for [DONE] marker (OpenAI compatible)
			if content != nil {
				if *content == "[DONE]" {
					c.SSEvent("done", "[DONE]")
					c.Writer.Flush()
					if len(c.Errors) > 0 {
						return c.Errors.Last()
					}
					return nil
				}
				message := fmt.Sprintf("[MESSAGE]%s", *content)
				c.SSEvent("message", message)
				c.Writer.Flush()
			}

			if reasoningContent != nil {
				message := fmt.Sprintf("[REASONING]%s", *reasoningContent)
				c.SSEvent("message", message)
				c.Writer.Flush()
			}

			if len(c.Errors) > 0 {
				return c.Errors.Last()
			}
			return nil
		}

		// Stream response using sender function (best performance, no channel)
		err = bound.ChatStreamlyWithSender(c.Request.Context(), messages, nil, &usage, sender)

		if err != nil {
			c.SSEvent("error", "Model stream failed")
			c.Writer.Flush()
		}
		return
	}

	// Non-stream response
	response, err := bound.ChatWithMessages(c.Request.Context(), messages, nil, &usage)
	if err != nil {
		common.ErrorWithCode(c, common.CodeServerError, "Model request failed")
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"code":              0,
		"reasoning_content": response.ReasoningContent,
		"answer":            response.Answer,
		"usage":             response.Usage,
	})
}

// chatMessages keeps the legacy single-message API and rejects ambiguous dual input.
func (r *ChatToModelRequest) chatMessages() ([]models.Message, error) {
	messages := r.Messages
	if r.Message != nil {
		if messages != nil {
			return nil, fmt.Errorf("send either message or messages")
		}
		messages = []models.Message{{Role: "user", Content: *r.Message}}
	}
	if err := models.ValidateMessages(messages); err != nil {
		return nil, err
	}
	return messages, nil
}
