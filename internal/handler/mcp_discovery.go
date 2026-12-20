package handler

import (
	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/service"
	"net/url"
	"strconv"
	"strings"
)

// ImportMCPServers imports JSON configuration with per-entry atomic results.
func (h *MCPHandler) ImportMCPServers(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	var req service.ImportMCPRequest
	if bindObjectJSON(c, &req) != nil || req.Servers == nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid MCP import payload.")
		return
	}
	results, code, err := h.mcpService.ImportMCPServers(c.Request.Context(), user.ID, req)
	if err != nil {
		// Earlier successful entries have committed under the per-entry import
		// contract; retain their receipts even when later work is cancelled.
		if len(results) > 0 {
			common.ResponseWithCodeData(c, code, gin.H{"results": results}, err.Error())
		} else {
			common.ResponseWithCodeData(c, code, nil, err.Error())
		}
		return
	}
	common.ResponseWithCodeData(c, code, gin.H{"results": results}, "success")
}

// TestMCPServer uses unsaved body settings and never stores credentials.
func (h *MCPHandler) TestMCPServer(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	var req service.MCPDiscoveryRequest
	if bindObjectJSON(c, &req) != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid MCP discovery payload.")
		return
	}
	tools, code, err := h.mcpService.TestMCPServer(c.Request.Context(), user.ID, req)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.ResponseWithCodeData(c, code, tools, "success")
}

// GetMCPServerTools discovers tools only from an authorized saved configuration.
func (h *MCPHandler) GetMCPServerTools(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	query, err := url.ParseQuery(c.Request.URL.RawQuery)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid MCP query.")
		return
	}
	seconds := float64(0)
	if raw, ok := query["timeout"]; ok {
		if len(raw) != 1 || raw[0] == "" || strings.TrimSpace(raw[0]) != raw[0] {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid MCP timeout.")
			return
		}
		seconds, err = strconv.ParseFloat(raw[0], 64)
	}
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid MCP query.")
		return
	}
	tools, code, err := h.mcpService.GetMCPServerTools(c.Request.Context(), user.ID, c.Param("mcp_id"), seconds)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.ResponseWithCodeData(c, code, tools, "success")
}
