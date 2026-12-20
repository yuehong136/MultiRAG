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
	"io"
	"net/http"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"
	"multirag/internal/mcp"
)

// MCPServerHandler serves stateless JSON-RPC behind AuthMiddleware.
type MCPServerHandler struct {
	datasets, chats mcp.ListFunc
	retrieve        mcp.RetrievalFunc
}

func NewMCPServerHandler(datasets, chats mcp.ListFunc, retrieve mcp.RetrievalFunc) *MCPServerHandler {
	return &MCPServerHandler{datasets: datasets, chats: chats, retrieve: retrieve}
}

// HandleMCP is the Gin handler for the MCP endpoint. It reads the JSON-RPC
// request body, creates a connector for the authenticated user, and returns
// the JSON-RPC response. The endpoint is placed behind AuthMiddleware
// so the user is already resolved from the Authorization header.
//
// @Summary MCP Endpoint (JSON-RPC over HTTP)
// @Tags mcp
// @Accept json
// @Produce json
// @Router /api/v1/mcp [post]
func (h *MCPServerHandler) HandleMCP(c *gin.Context) {
	c.Header("Cache-Control", "no-store")
	user, errorCode, _ := GetUser(c)
	if user == nil || user.ID == "" || errorCode != common.CodeSuccess {
		common.ResponseWithCodeData(c, common.CodeUnauthorized, nil, "Authorization required")
		return
	}

	const maxMCPBodyBytes = 1 << 20 // 1 MiB
	c.Request.Body = http.MaxBytesReader(c.Writer, c.Request.Body, maxMCPBodyBytes)
	body, err := io.ReadAll(c.Request.Body)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusBadRequest, common.CodeBadRequest, nil, "Failed to read request body")
		return
	}

	// Create a connector for this user. Each request gets its own connector
	// so that user context is always correct.
	connector := mcp.NewServiceConnector(
		user.ID,
		h.datasets,
		h.chats,
		h.retrieve,
	)

	server := mcp.NewServer(connector)
	respBody, hasResponse, err := server.HandleRequest(c.Request.Context(), body)
	if err != nil {
		common.ResponseWithHttpCodeData(c, http.StatusInternalServerError, common.CodeServerError, nil, "MCP server error")
		return
	}

	if !hasResponse {
		// Notification — no response per JSON-RPC spec.
		c.Status(http.StatusAccepted)
		return
	}

	// The MCP protocol uses application/json with JSON-RPC responses.
	c.Data(http.StatusOK, "application/json", respBody)
}
