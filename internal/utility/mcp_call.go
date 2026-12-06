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

// Phase 3.7: MCP tools/call implementation. The mcp_client.go
// file handles tools/list discovery; this file adds the
// tools/call invocation path so the MCPToolAdapter can return
// real results instead of "not yet implemented" errors.
//
// The implementation focuses on the streamable-HTTP transport
// (spec 2025-03-26) because that is the dominant transport for
// modern MCP servers. The legacy SSE transport's session
// lifecycle is more complex; deferring it matches the rest of
// the package's "loud-fail with a clear error" pattern.

package utility

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"time"
)

// CallOptions controls a single Streamable HTTP tools/call invocation.
type CallOptions struct {
	URL        string
	ServerType string
	Headers    map[string]string
	Variables  map[string]string
	ToolName   string
	Arguments  json.RawMessage
	Timeout    time.Duration
}

// CallResult preserves the content blocks and the protocol's tool-error bit.
type CallResult struct {
	Text    string           `json:"text"`
	Content []map[string]any `json:"content"`
	IsError bool             `json:"is_error"`
}

// CallTool invokes one tool using the same pinned transport as discovery.
func CallTool(ctx context.Context, opts CallOptions) (*CallResult, error) {
	if opts.ToolName == "" || len(opts.ToolName) > 128 || strings.TrimSpace(opts.ToolName) != opts.ToolName {
		return nil, errors.New("invalid MCP tool name")
	}
	if opts.ServerType != "" && opts.ServerType != TransportStreamableHTTP {
		return nil, errors.New("MCP tools/call requires Streamable HTTP")
	}
	if opts.Timeout <= 0 {
		opts.Timeout = 10 * time.Second
	}
	if opts.Timeout > 60*time.Second {
		opts.Timeout = 60 * time.Second
	}
	ctx, cancel := context.WithTimeout(ctx, opts.Timeout)
	defer cancel()
	headers, err := renderMCPHeaders(opts.Headers, opts.Variables)
	if err != nil {
		return nil, err
	}
	host, ip, err := AssertURLSafe(ctx, opts.URL)
	if err != nil {
		return nil, err
	}
	client := PinnedHTTPClient(host, ip, opts.Timeout)
	defer client.CloseIdleConnections()
	return callToolStreamableHTTP(ctx, opts.URL, headers, client, opts.ToolName, opts.Arguments)
}

func callToolStreamableHTTP(ctx context.Context, endpoint string, headers http.Header, client *http.Client, toolName string, args json.RawMessage) (*CallResult, error) {
	if len(args) == 0 {
		args = json.RawMessage("{}")
	}
	var object map[string]json.RawMessage
	if len(args) > mcpMaxResponse || json.Unmarshal(args, &object) != nil || object == nil {
		return nil, errors.New("MCP tool arguments must be a JSON object")
	}

	id := 0
	initial, session, err := mcpStreamableSend(ctx, client, endpoint, "", "", headers, mcpRequest{
		JSONRPC: "2.0", ID: &id, Method: "initialize",
		Params: map[string]any{"protocolVersion": mcpProtocolVersion, "capabilities": map[string]any{}, "clientInfo": map[string]string{"name": "multirag-go", "version": "1.0.0"}},
	})
	var protocol string
	defer func() {
		if session == "" {
			return
		}
		closeCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), time.Second)
		defer cancel()
		req, err := http.NewRequestWithContext(closeCtx, http.MethodDelete, endpoint, nil)
		if err != nil {
			return
		}
		req.Header = headers.Clone()
		req.Header.Set("Mcp-Session-Id", session)
		if protocol != "" {
			req.Header.Set("Mcp-Protocol-Version", protocol)
		}
		if res, err := client.Do(req); err == nil {
			res.Body.Close()
		}
	}()
	if err != nil {
		return nil, err
	}
	var init struct {
		ProtocolVersion string         `json:"protocolVersion"`
		Capabilities    map[string]any `json:"capabilities"`
		ServerInfo      struct {
			Name    string `json:"name"`
			Version string `json:"version"`
		} `json:"serverInfo"`
	}
	if json.Unmarshal(initial, &init) != nil || init.Capabilities == nil ||
		strings.TrimSpace(init.ServerInfo.Name) == "" || strings.TrimSpace(init.ServerInfo.Version) == "" {
		return nil, ErrMCPProtocol
	}
	switch init.ProtocolVersion {
	case "2024-11-05", "2025-03-26", "2025-06-18":
		protocol = init.ProtocolVersion
	default:
		return nil, ErrMCPProtocol
	}

	_, nextSession, err := mcpStreamableSend(ctx, client, endpoint, session, protocol, headers,
		mcpRequest{JSONRPC: "2.0", Method: "notifications/initialized"})
	if err != nil {
		return nil, err
	}
	if nextSession != "" && nextSession != session {
		return nil, ErrMCPProtocol
	}
	id = 2
	raw, nextSession, err := mcpStreamableSend(ctx, client, endpoint, session, protocol, headers, mcpRequest{
		JSONRPC: "2.0", ID: &id, Method: "tools/call",
		Params: map[string]any{"name": toolName, "arguments": args},
	})
	if err != nil {
		return nil, err
	}
	if nextSession != "" && nextSession != session {
		return nil, ErrMCPProtocol
	}
	return parseCallResult(raw)
}

// parseCallResult preserves order and joins text blocks for text-only consumers.
func parseCallResult(raw json.RawMessage) (*CallResult, error) {
	var envelope struct {
		Content []map[string]any `json:"content"`
		IsError bool             `json:"isError"`
	}
	if json.Unmarshal(raw, &envelope) != nil || envelope.Content == nil {
		return nil, ErrMCPProtocol
	}
	var parts []string
	for _, block := range envelope.Content {
		if block["type"] == "text" {
			text, ok := block["text"].(string)
			if !ok {
				return nil, ErrMCPProtocol
			}
			parts = append(parts, text)
		}
	}
	return &CallResult{Text: strings.Join(parts, "\n"), Content: envelope.Content, IsError: envelope.IsError}, nil
}
