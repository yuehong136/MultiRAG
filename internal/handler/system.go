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
	"multirag/internal/common"
	"net/http"
	"strings"

	"github.com/gin-gonic/gin"

	"multirag/internal/service"
)

// SystemHandler system handler
type SystemHandler struct {
	systemService *service.SystemService
}

// NewSystemHandler create system handler
func NewSystemHandler(systemService *service.SystemService) *SystemHandler {
	return &SystemHandler{
		systemService: systemService,
	}
}

// Ping health check endpoint
// @Summary Ping
// @Description Simple ping endpoint
// @Tags system
// @Produce plain
// @Success 200 {string} string "pong"
// @Router /v1/system/ping [get]
func (h *SystemHandler) Ping(c *gin.Context) {
	c.String(http.StatusOK, "pong")
}

// Health health check
func (h *SystemHandler) Health(c *gin.Context) {
	c.JSON(200, gin.H{
		"status": "ok",
	})
}

// GetConfig get system configuration
// @Summary Get System Configuration
// @Description Get system configuration including register enabled status
// @Tags system
// @Accept json
// @Produce json
// @Success 200 {object} map[string]interface{}
// @Router /v1/system/config [get]
func (h *SystemHandler) GetConfig(c *gin.Context) {
	config, err := h.systemService.GetConfig()
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{
			"code":    500,
			"message": "Failed to get system configuration",
		})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"code":    0,
		"message": "success",
		"data":    config,
	})
}

// GetConfigs get all system configurations
// @Summary Get All System Configurations
// @Description Get all system configurations from globalConfig
// @Tags system
// @Accept json
// @Produce json
// @Success 200 {object} config.Config
// @Router /v1/system/configs [get]
func (h *SystemHandler) GetConfigs(c *gin.Context) {
	_, code, message := GetUser(c)
	if code != common.CodeSuccess {
		jsonError(c, code, message)
		return
	}
	config, err := h.systemService.GetPublicConfigs()
	if err != nil {
		jsonError(c, common.CodeServerError, "Configuration unavailable.")
		return
	}
	jsonResponse(c, common.CodeSuccess, config, "success")
}

// GetVersion get MultiRAG version
// @Summary Get MultiRAG Version
// @Description Get the current version of the application
// @Tags system
// @Accept json
// @Produce json
// @Security ApiKeyAuth
// @Success 200 {object} map[string]interface{}
// @Router /v1/system/version [get]
func (h *SystemHandler) GetVersion(c *gin.Context) {
	version, err := h.systemService.GetVersion()
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{
			"code":    500,
			"message": "Failed to get version",
		})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"code":    0,
		"message": "success",
		"data":    version.Version,
	})
}

// GetLogLevel returns the current log level
func (h *SystemHandler) GetLogLevel(c *gin.Context) {
	_, code, message := GetUser(c)
	if code != common.CodeSuccess {
		jsonError(c, code, message)
		return
	}
	level := common.GetLevel()
	c.JSON(http.StatusOK, gin.H{
		"code":    0,
		"message": "success",
		"data":    gin.H{"level": level},
	})
}

// SetLogLevelRequest set log level request
type SetLogLevelRequest struct {
	Level   string `json:"level" binding:"required"`
	PkgName string `json:"pkg_name"` // Accepted but ignored. Go has one global level.
}

// SetLogLevel sets the log level at runtime
func (h *SystemHandler) SetLogLevel(c *gin.Context) {
	_, code, message := GetUser(c)
	if code != common.CodeSuccess {
		jsonError(c, code, message)
		return
	}
	var req SetLogLevelRequest
	if err := bindObjectJSON(c, &req); err != nil || req.Level == "" {
		c.JSON(http.StatusOK, gin.H{
			"code":    common.CodeDataError,
			"message": "level is required",
		})
		return
	}

	if err := common.SetLevel(req.Level); err != nil {
		c.JSON(http.StatusOK, gin.H{
			"code":    common.CodeDataError,
			"message": "Invalid log level",
		})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"code":    0,
		"message": "success",
		"data":    gin.H{"level": req.Level},
	})
}

// Healthz returns failure status whenever any required dependency fails.
func (h *SystemHandler) Healthz(c *gin.Context) {
	result, ok := h.systemService.Healthz(c.Request.Context())
	status := http.StatusOK
	if !ok {
		status = http.StatusInternalServerError
	}
	c.JSON(status, result)
}

func (h *SystemHandler) GetStatus(c *gin.Context) {
	_, code, message := GetUser(c)
	if code != common.CodeSuccess {
		jsonError(c, code, message)
		return
	}
	jsonResponse(c, common.CodeSuccess, h.systemService.GetStatus(c.Request.Context()), "success")
}

// ListVariables returns typed settings only through the administrator group.
func (h *SystemHandler) ListVariables(c *gin.Context) {
	if c.Request.ContentLength != 0 || len(c.Request.TransferEncoding) > 0 || c.Request.URL.RawQuery != "" {
		jsonError(c, common.CodeBadRequest, "Invalid variable list request")
		return
	}
	rows, err := h.systemService.ListAllVariables()
	if err != nil {
		jsonError(c, common.CodeServerError, "Failed to read settings")
		return
	}
	jsonResponse(c, common.CodeSuccess, rows, "success")
}

type SetVariableHTTPRequest struct {
	VarName  string  `json:"var_name" binding:"required"`
	VarValue *string `json:"var_value" binding:"required"`
}

func (h *SystemHandler) SetVariable(c *gin.Context) {
	var req SetVariableHTTPRequest
	if err := bindObjectJSON(c, &req); err != nil || req.VarValue == nil || strings.TrimSpace(req.VarName) == "" {
		jsonError(c, common.CodeBadRequest, "Variable name and value required")
		return
	}
	if err := h.systemService.SetVariable(req.VarName, *req.VarValue); err != nil {
		jsonError(c, common.CodeDataError, "Failed to set variable")
		return
	}
	jsonResponse(c, common.CodeSuccess, nil, "success")
}

func (h *SystemHandler) ShowVariable(c *gin.Context) {
	name, err := common.DecodeFromBase64(strings.TrimPrefix(c.Param("var_name"), "/"))
	if err != nil || strings.TrimSpace(name) == "" || c.Request.ContentLength != 0 || len(c.Request.TransferEncoding) > 0 || c.Request.URL.RawQuery != "" {
		jsonError(c, common.CodeBadRequest, "Invalid variable selector")
		return
	}
	rows, err := h.systemService.ShowVariable(name)
	if err != nil {
		jsonError(c, common.CodeDataError, "Failed to read variable")
		return
	}
	jsonResponse(c, common.CodeSuccess, rows, "success")
}

func (h *SystemHandler) ListEnvironments(c *gin.Context) {
	rows, err := h.systemService.ListEnvironments()
	if err != nil {
		jsonError(c, common.CodeServerError, "Failed to read environments")
		return
	}
	jsonResponse(c, common.CodeSuccess, rows, "success")
}
