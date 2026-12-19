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

package mcp

import (
	"bytes"
	"context"
	"encoding/json"
	"strings"
	"unicode/utf8"
)

// RetrievalRequest carries all parameters for a retrieval query.
type RetrievalRequest struct {
	DatasetIDs             []string `json:"dataset_ids"`
	DocumentIDs            []string `json:"document_ids"`
	Question               string   `json:"question"`
	Page                   int      `json:"page"`
	PageSize               int      `json:"page_size"`
	SimilarityThreshold    float64  `json:"similarity_threshold"`
	VectorSimilarityWeight float64  `json:"vector_similarity_weight"`
	TopK                   int      `json:"top_k"`
	RerankID               string   `json:"rerank_id,omitempty"`
	Keyword                bool     `json:"keyword"`
	ForceRefresh           bool     `json:"force_refresh"`
}

// Server handles MCP JSON-RPC requests.
type Server struct {
	connector *ServiceConnector
	version   string
}

// NewServer creates a new MCP Server.
func NewServer(connector *ServiceConnector) *Server {
	return &Server{
		connector: connector,
		version:   "1.0.0",
	}
}

// HandleRequest dispatches a raw JSON-RPC request body and returns the
// serialized JSON-RPC response. Returns nil if the request is a
// notification (no id) and requires no response.
func (s *Server) HandleRequest(ctx context.Context, body []byte) ([]byte, bool, error) {
	var req JSONRPCRequest
	var resp JSONRPCResponse
	switch {
	case !utf8.Valid(body) || !json.Valid(body):
		resp = NewParseError()
	case !uniqueObject(body) || json.Unmarshal(body, &req) != nil || req.JSONRPC != JSONRPCVersion || req.Method == "" || !validID(req.ID):
		resp = NewInvalidRequestError(nil, "invalid envelope")
	case req.ID == nil:
		return nil, false, nil
	case len(req.Params) > 0 && req.Params[0] != '{':
		resp = NewErrorResponse(req.ID, ErrCodeInvalidParams, "Expected an object")
	default:
		switch req.Method {
		case "initialize":
			resp = s.handleInitialize(req.ID)
		case "tools/list":
			resp = s.handleListTools(req.ID)
		case "tools/call":
			resp = s.handleCallTool(ctx, req.ID, req.Params)
		case "ping":
			resp = s.handlePing(req.ID)
		default:
			resp = NewErrorResponse(req.ID, ErrCodeMethodNotFound, "Method not found")
		}
	}
	data, err := json.Marshal(resp)
	return data, true, err
}

func validID(id json.RawMessage) bool {
	if id == nil || id[0] == '"' {
		return true
	}
	var number int64
	return string(id) != "null" && json.Unmarshal(id, &number) == nil
}

func (s *Server) handleInitialize(id json.RawMessage) JSONRPCResponse {
	result := InitializeResult{
		ProtocolVersion: MCPProtocolVersion,
		Capabilities: Capabilities{
			Tools: &ToolsCapability{ListChanged: false},
		},
		ServerInfo: ServerInfo{
			Name:    ServerName,
			Version: s.version,
		},
	}
	return NewSuccessResponse(id, result)
}

func (s *Server) handlePing(id json.RawMessage) JSONRPCResponse {
	return NewSuccessResponse(id, struct{}{})
}

func (s *Server) handleListTools(id json.RawMessage) JSONRPCResponse {
	tools := []Tool{
		{
			Name:        "multirag_retrieval",
			Description: "Retrieve chunks from selected datasets or all accessible datasets. Use list_datasets to choose a single embedding model group.",
			InputSchema: InputSchema{
				Type: "object",
				Properties: map[string]Property{
					"dataset_ids": {
						Type:        "array",
						Description: "Optional array of dataset IDs to search. If not provided or empty, all datasets will be searched.",
						Items:       &Items{Type: "string"},
					},
					"document_ids": {
						Type:        "array",
						Description: "Optional array of document IDs to search within.",
						Items:       &Items{Type: "string"},
					},
					"question": {
						Type:        "string",
						Description: "The question or query to search for.",
					},
					"page": {
						Type:        "integer",
						Description: "Page number for pagination",
						Default:     1,
						Minimum:     float64Ptr(1),
					},
					"page_size": {
						Type:        "integer",
						Description: "Number of results to return per page (default: 10, max recommended: 50 to avoid token limits)",
						Default:     10,
						Minimum:     float64Ptr(1),
						Maximum:     float64Ptr(100),
					},
					"similarity_threshold": {
						Type:        "number",
						Description: "Minimum similarity threshold for results",
						Default:     0.2,
						Minimum:     float64Ptr(0),
						Maximum:     float64Ptr(1),
					},
					"vector_similarity_weight": {
						Type:        "number",
						Description: "Weight for vector similarity vs term similarity",
						Default:     0.3,
						Minimum:     float64Ptr(0),
						Maximum:     float64Ptr(1),
					},
					"keyword": {
						Type:        "boolean",
						Description: "Enable keyword-based search",
						Default:     false,
					},
					"top_k": {
						Type:        "integer",
						Description: "Maximum results to consider before ranking",
						Default:     1024,
						Minimum:     float64Ptr(1),
						Maximum:     float64Ptr(1024),
					},
					"rerank_id": {
						Type:        "string",
						Description: "Optional reranking model identifier",
					},
					"force_refresh": {
						Type:        "boolean",
						Description: "Request fresh metadata. The embedded server always reads current data.",
						Default:     false,
					},
				},
				Required: []string{"question"},
			},
		},
		{
			Name:        "list_datasets",
			Description: "List accessible datasets and their embedding models.",
			InputSchema: InputSchema{
				Type: "object",
				Properties: map[string]Property{
					"page": {
						Type:        "integer",
						Description: "Page number",
						Default:     1,
						Minimum:     float64Ptr(1),
					},
					"page_size": {
						Type:        "integer",
						Description: "Results per page",
						Default:     100,
						Minimum:     float64Ptr(1),
						Maximum:     float64Ptr(100),
					},
				},
			},
		},
		{
			Name:        "list_chats",
			Description: "List accessible chat assistants.",
			InputSchema: InputSchema{
				Type: "object",
				Properties: map[string]Property{
					"page": {
						Type:        "integer",
						Description: "Page number",
						Default:     1,
						Minimum:     float64Ptr(1),
					},
					"page_size": {
						Type:        "integer",
						Description: "Results per page",
						Default:     30,
						Minimum:     float64Ptr(1),
						Maximum:     float64Ptr(100),
					},
				},
			},
		},
	}

	return NewSuccessResponse(id, ListToolsResult{Tools: tools})
}

type pagination struct {
	Page     int `json:"page"`
	PageSize int `json:"page_size"`
}

func validPage(page, size int) bool {
	return page >= 1 && page <= 1_000_000 && size >= 1 && size <= 100
}

// JSON permits readers to choose different values for repeated keys.
// Check each request object before binding any selection filters.
func uniqueObject(raw []byte) bool {
	d := json.NewDecoder(bytes.NewReader(raw))
	if token, err := d.Token(); err != nil || token != json.Delim('{') {
		return false
	}
	seen := map[string]bool{}
	for d.More() {
		token, err := d.Token()
		key, ok := token.(string)
		if err != nil || !ok || seen[key] || strings.ToLower(key) != key {
			return false
		}
		seen[key] = true
		var value json.RawMessage
		if d.Decode(&value) != nil || string(value) == "null" {
			return false
		}
	}
	return true
}

func decodeArgs(raw json.RawMessage, dest any) bool {
	if raw == nil {
		return true
	}
	if !uniqueObject(raw) {
		return false
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	return dec.Decode(dest) == nil
}

func validIDs(ids []string) bool {
	for _, id := range ids {
		if id == "" || strings.TrimSpace(id) != id {
			return false
		}
	}
	return true
}

func (s *Server) handleCallTool(ctx context.Context, id, rawParams json.RawMessage) JSONRPCResponse {
	invalid := NewErrorResponse(id, ErrCodeInvalidParams, "Invalid tool arguments")
	var params CallToolParams
	if !uniqueObject(rawParams) || json.Unmarshal(rawParams, &params) != nil || params.Name == "" {
		return invalid
	}
	var result string
	var err error
	switch params.Name {
	case "multirag_retrieval":
		req := RetrievalRequest{Page: 1, PageSize: 10, SimilarityThreshold: 0.2, VectorSimilarityWeight: 0.3, TopK: 1024}
		if !decodeArgs(params.Arguments, &req) || strings.TrimSpace(req.Question) == "" ||
			!validIDs(req.DatasetIDs) || !validIDs(req.DocumentIDs) || !validPage(req.Page, req.PageSize) ||
			req.TopK < 1 || req.TopK > 1024 || req.SimilarityThreshold < 0 || req.SimilarityThreshold > 1 ||
			req.VectorSimilarityWeight < 0 || req.VectorSimilarityWeight > 1 {
			return invalid
		}
		result, err = s.connector.Retrieval(ctx, req)
	case "list_datasets", "list_chats":
		page := pagination{Page: 1, PageSize: 100}
		if params.Name == "list_chats" {
			page.PageSize = 30
		}
		if !decodeArgs(params.Arguments, &page) || !validPage(page.Page, page.PageSize) {
			return invalid
		}
		result, err = s.connector.List(ctx, params.Name, page.Page, page.PageSize)
	default:
		return NewErrorResponse(id, ErrCodeMethodNotFound, "Unknown tool")
	}
	if err != nil {
		return NewSuccessResponse(id, NewErrorResult("Tool request failed"))
	}
	return NewSuccessResponse(id, NewTextResult(result))
}
