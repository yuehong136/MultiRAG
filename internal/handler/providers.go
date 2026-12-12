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
	"encoding/json"
	"fmt"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity/models"
	"multirag/internal/service"
	"net/http"
	"strings"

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

	keywords := ""
	if queryKeywords := c.Query("available"); queryKeywords != "" {
		keywords = queryKeywords
	}

	// convert keywords to small case
	keywords = strings.ToLower(keywords)
	if keywords == "true" {
		// list pool providers
		providers, err := dao.GetModelProviderManager().ListProviders()
		if err != nil {
			c.JSON(http.StatusOK, gin.H{
				"code":    common.CodeNotFound,
				"message": err.Error(),
			})
			return
		}

		for _, provider := range providers {
			delete(provider, "url_suffix")
			delete(provider, "tags")
		}

		c.JSON(http.StatusOK, gin.H{
			"code":    0,
			"message": "success",
			"data":    providers,
		})
		return
	}

	userID := c.GetString("user_id")

	// list tenant providers
	providers, errorCode, err := h.modelProviderService.ListProvidersOfTenant(userID)
	if err != nil || errorCode != common.CodeSuccess {
		c.JSON(http.StatusOK, gin.H{
			"code":    errorCode,
			"message": err.Error(),
			"data":    nil,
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

type AddProviderRequest struct {
	ProviderName string `json:"provider_name" binding:"required"`
}

func (h *ProviderHandler) AddProvider(c *gin.Context) {

	var req AddProviderRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusOK, gin.H{
			"code":    common.CodeBadRequest,
			"message": err.Error(),
			"data":    false,
		})
		return
	}

	userID := c.GetString("user_id")

	errorCode, err := h.modelProviderService.AddModelProvider(req.ProviderName, userID)
	if err != nil || errorCode != common.CodeSuccess {
		c.JSON(http.StatusOK, gin.H{
			"code":    errorCode,
			"message": err.Error(),
		})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"code":    0,
		"message": "success",
	})
}

func (h *ProviderHandler) DeleteProvider(c *gin.Context) {
	providerName := c.Param("provider_name")
	if providerName == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": "Provider name is required",
		})
		return
	}

	userID := c.GetString("user_id")

	errorCode, err := h.modelProviderService.DeleteModelProvider(userID, providerName)
	if err != nil || errorCode != common.CodeSuccess {
		c.JSON(http.StatusOK, gin.H{
			"code":    errorCode,
			"message": err.Error(),
		})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"code":    0,
		"message": "success",
	})
}

func (h *ProviderHandler) ShowProvider(c *gin.Context) {
	providerName := c.Param("provider_name")
	if providerName == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": "Provider name is required",
		})
		return
	}

	provider, err := dao.GetModelProviderManager().GetProviderByName(providerName)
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

func (h *ProviderHandler) ListModels(c *gin.Context) {
	providerName := c.Param("provider_name")
	if providerName == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": "Provider name is required",
		})
		return
	}
	models, err := dao.GetModelProviderManager().ListModels(providerName)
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

func (h *ProviderHandler) ShowModel(c *gin.Context) {
	providerName := c.Param("provider_name")
	if providerName == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": "Provider name is required",
		})
		return
	}
	modelName := strings.TrimPrefix(c.Param("model_name"), "/")
	if modelName == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": "Model name is required",
		})
		return
	}
	model, err := dao.GetModelProviderManager().GetModelByName(providerName, modelName)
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

type CreateProviderInstanceRequest struct {
	InstanceName string `json:"instance_name" binding:"required"`
	APIKey       string `json:"api_key"`
	BaseURL      string `json:"base_url"`
	Region       string `json:"region"`
}

func (h *ProviderHandler) CreateProviderInstance(c *gin.Context) {
	providerName := c.Param("provider_name")
	if providerName == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": "Provider name is required",
		})
		return
	}

	var req CreateProviderInstanceRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusOK, gin.H{
			"code":    common.CodeBadRequest,
			"message": err.Error(),
		})
		return
	}

	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		c.JSON(http.StatusUnauthorized, gin.H{"code": code, "message": message})
		return
	}
	userID := user.ID

	errorCode, err := h.modelProviderService.CreateProviderInstance(providerName, req.InstanceName, req.APIKey, userID, req.Region, req.BaseURL)
	if err != nil {
		c.JSON(http.StatusOK, gin.H{
			"code":    errorCode,
			"message": err.Error(),
		})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"code":    0,
		"message": "success",
	})
}

func (h *ProviderHandler) ListProviderInstances(c *gin.Context) {
	providerName := c.Param("provider_name")
	if providerName == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": "Provider name is required",
		})
		return
	}

	userID := c.GetString("user_id")

	instances, errorCode, err := h.modelProviderService.ListProviderInstances(providerName, userID)
	if err != nil || errorCode != common.CodeSuccess {
		c.JSON(http.StatusOK, gin.H{
			"code":    errorCode,
			"message": err.Error(),
		})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"code":    0,
		"message": "success",
		"data":    instances,
	})
}

func (h *ProviderHandler) ShowProviderInstance(c *gin.Context) {
	providerName := c.Param("provider_name")
	if providerName == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": "Provider name is required",
		})
		return
	}

	instanceName := c.Param("instance_name")
	if instanceName == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": "Instance name is required",
		})
		return
	}

	userID := c.GetString("user_id")

	// Get tenant ID from user
	instance, errorCode, err := h.modelProviderService.ShowProviderInstance(providerName, instanceName, userID)
	if err != nil || errorCode != common.CodeSuccess {
		c.JSON(http.StatusOK, gin.H{
			"code":    errorCode,
			"message": err.Error(),
		})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"code":    0,
		"message": "success",
		"data":    instance,
	})
}

func (h *ProviderHandler) ShowInstanceBalance(c *gin.Context) {
	providerName := c.Param("provider_name")
	if providerName == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": "Provider name is required",
		})
		return
	}

	instanceName := c.Param("instance_name")
	if instanceName == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": "Instance name is required",
		})
		return
	}

	userID := c.GetString("user_id")

	balance, errorCode, err := h.modelProviderService.ShowInstanceBalance(c.Request.Context(), providerName, instanceName, userID)
	if err != nil || errorCode != common.CodeSuccess {
		message := "Unable to read provider balance"
		if err != nil && errorCode != common.CodeServerError {
			message = err.Error()
		}
		c.JSON(http.StatusOK, gin.H{"code": errorCode, "message": message})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"code":    0,
		"message": "success",
		"data":    balance,
	})
}

// CheckConnection validates submitted credentials without creating an instance.
func (h *ProviderHandler) CheckConnection(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		jsonError(c, code, message)
		return
	}
	var req service.CheckConnectionRequest
	if err := bindObjectJSON(c, &req); err != nil {
		jsonError(c, common.CodeArgumentError, "Invalid provider check payload.")
		return
	}
	code, err := h.modelProviderService.CheckConnection(c.Request.Context(), c.Param("provider_name"), user.ID, req)
	if err != nil {
		jsonError(c, code, err.Error())
		return
	}
	jsonResponse(c, common.CodeSuccess, nil, "success")
}

func (h *ProviderHandler) CheckInstanceConnection(c *gin.Context) {
	providerName := c.Param("provider_name")
	if providerName == "" {
		jsonError(c, common.CodeArgumentError, "Provider name is required")
		return
	}
	instanceName := c.Param("instance_name")
	if instanceName == "" {
		jsonError(c, common.CodeArgumentError, "Instance name is required")
		return
	}
	user, errorCode, errorMessage := GetUser(c)
	if errorCode != common.CodeSuccess {
		jsonError(c, errorCode, errorMessage)
		return
	}
	if errorCode, err := h.modelProviderService.CheckProviderConnection(providerName, instanceName, user.ID); err != nil {
		jsonError(c, errorCode, "Provider connection failed")
		return
	}
	jsonResponse(c, common.CodeSuccess, nil, "success")
}

type AlterProviderInstanceRequest struct {
	InstanceName string  `json:"instance_name"`
	APIKey       *string `json:"api_key"`
}

func (h *ProviderHandler) AlterProviderInstance(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		c.JSON(http.StatusUnauthorized, gin.H{"code": code, "message": message})
		return
	}
	fields, err := objectRequest(c)
	if err != nil || len(fields) == 0 {
		jsonError(c, common.CodeBadRequest, "Invalid instance changes")
		return
	}
	var req AlterProviderInstanceRequest
	for field, raw := range fields {
		var value *string
		if json.Unmarshal(raw, &value) != nil || value == nil {
			jsonError(c, common.CodeBadRequest, "Invalid instance field")
			return
		}
		switch field {
		case "instance_name":
			if *value == "" {
				jsonError(c, common.CodeBadRequest, "Empty instance name")
				return
			}
			req.InstanceName = *value
		case "api_key":
			req.APIKey = value
		default:
			jsonError(c, common.CodeBadRequest, "Unexpected instance field")
			return
		}
	}
	code, err = h.modelProviderService.AlterProviderInstance(user.ID, c.Param("provider_name"), c.Param("instance_name"), req.InstanceName, req.APIKey)
	if err != nil {
		jsonError(c, code, "Unable to update provider instance")
		return
	}
	jsonResponse(c, common.CodeSuccess, nil, "success")
}

type DropProviderInstanceRequest struct {
	Instances []string `json:"instances" binding:"required"`
}

func (h *ProviderHandler) DropProviderInstance(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		c.JSON(http.StatusUnauthorized, gin.H{"code": code, "message": message})
		return
	}
	var req DropProviderInstanceRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		jsonError(c, common.CodeBadRequest, "Invalid instance deletion request")
		return
	}
	code, err := h.modelProviderService.DropProviderInstances(c.Param("provider_name"), user.ID, req.Instances)
	if err != nil {
		message := err.Error()
		if code == common.CodeServerError {
			message = "Unable to delete provider instances"
		}
		jsonError(c, code, message)
		return
	}
	jsonResponse(c, common.CodeSuccess, nil, "success")
}

func (h *ProviderHandler) ListInstanceModels(c *gin.Context) {
	providerName := c.Param("provider_name")
	if providerName == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": "Provider name is required",
		})
		return
	}
	instanceName := c.Param("instance_name")
	if instanceName == "" {
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    400,
			"message": "Instance name is required",
		})
		return
	}
	if strings.EqualFold(c.Query("supported"), "true") {
		models, err := h.modelProviderService.ListSupportedModels(c.Request.Context(), providerName, instanceName, c.GetString("user_id"))
		if err != nil {
			c.JSON(http.StatusOK, gin.H{"code": common.CodeServerError, "message": "Provider model listing failed"})
			return
		}
		c.JSON(http.StatusOK, gin.H{"code": 0, "message": "success", "data": models})
		return
	}
	models, err := h.modelProviderService.ListInstanceModels(providerName, instanceName, c.GetString("user_id"))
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
		c.JSON(http.StatusUnauthorized, gin.H{"code": code, "message": message})
		return
	}
	var req AlterModelRequest
	fields, err := objectRequest(c)
	for key, value := range fields {
		if string(value) == "null" || (key != "model_id" && key != "model_type" && key != "max_tokens" && key != "extra" && key != "status") {
			c.JSON(400, gin.H{"code": common.CodeBadRequest, "message": "Invalid model field"})
			return
		}
	}
	data, _ := json.Marshal(fields)
	if err != nil || json.Unmarshal(data, &req) != nil {
		c.JSON(http.StatusBadRequest, gin.H{"code": common.CodeBadRequest, "message": "Invalid model status request"})
		return
	}
	name := strings.TrimSpace(strings.TrimPrefix(c.Param("model_name"), "/"))
	id, status := strings.TrimSpace(req.ModelID), strings.TrimSpace(req.Status)
	if name == "" && id == "" {
		c.JSON(http.StatusBadRequest, gin.H{"code": common.CodeBadRequest, "message": "model_name or model_id is required"})
		return
	}
	if _, present := fields["status"]; present && status != "active" && status != "inactive" {
		c.JSON(http.StatusBadRequest, gin.H{"code": common.CodeBadRequest, "message": "Status must be active or inactive"})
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
	code, err = h.modelProviderService.AlterModel(c.Param("provider_name"), c.Param("instance_name"), name, user.ID, id, changes)
	if err != nil {
		message = err.Error()
		if code == common.CodeServerError {
			message = "Unable to update model status"
		}
		jsonError(c, code, message)
		return
	}
	jsonResponse(c, common.CodeSuccess, nil, "success")
}

type DropInstanceModelRequest struct {
	ModelIDs []string `json:"model_ids"`
	Models   []string `json:"models"`
}

func (h *ProviderHandler) DropInstanceModels(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		c.JSON(http.StatusUnauthorized, gin.H{"code": code, "message": message})
		return
	}
	var req DropInstanceModelRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		jsonError(c, common.CodeBadRequest, "Invalid model deletion request")
		return
	}
	if len(req.ModelIDs) == 0 && len(req.Models) == 0 {
		c.JSON(http.StatusBadRequest, gin.H{"code": common.CodeBadRequest, "message": "model_ids or models is required"})
		return
	}
	code, err := h.modelProviderService.DropInstanceModels(c.Param("provider_name"), c.Param("instance_name"), user.ID, req.ModelIDs, req.Models)
	if err != nil {
		message := err.Error()
		if code == common.CodeServerError {
			message = "Unable to delete instance models"
		}
		jsonError(c, code, message)
		return
	}
	jsonResponse(c, common.CodeSuccess, nil, "success")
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
		c.JSON(http.StatusBadRequest, gin.H{
			"code":    common.CodeBadRequest,
			"message": "Provider, instance, model and message are required",
		})
		return
	}
	messages, err := req.chatMessages()
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"code": common.CodeBadRequest, "message": err.Error()})
		return
	}

	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		c.JSON(http.StatusUnauthorized, gin.H{"code": code, "message": message})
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

	bound, errorCode, err := h.modelProviderService.PrepareUserChatModel(req.ProviderName, req.InstanceName, req.ModelName, user.ID, &apiConfig, &chatConfig)
	if err != nil {
		c.JSON(http.StatusOK, gin.H{"code": errorCode, "message": "Model request failed"})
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
		err := bound.ChatStreamlyWithSender(messages, nil, sender)

		if err != nil {
			c.SSEvent("error", "Model stream failed")
			c.Writer.Flush()
		}
		return
	}

	// Non-stream response
	response, err := bound.ChatWithMessages(messages, nil)
	if err != nil {
		c.JSON(http.StatusOK, gin.H{
			"code":    common.CodeServerError,
			"message": "Model request failed",
		})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"code":              0,
		"reasoning_content": response.ReasoningContent,
		"answer":            response.Answer,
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
