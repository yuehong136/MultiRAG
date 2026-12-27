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

package service

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/url"
	"strings"
	"time"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
	"gorm.io/gorm/logger"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/utility"
)

const (
	mcpServerTypeSSE            = "sse"
	mcpServerTypeStreamableHTTP = "streamable-http"
	mcpServerNameLimit          = 255
)

// MCPService handles MCP server operations.
type MCPService struct {
	mcpServerDAO  *dao.MCPServerDAO
	fetchMCPTools func(context.Context, utility.FetchOptions) ([]utility.Tool, error)
}

// NewMCPService creates an MCP service.
func NewMCPService() *MCPService {
	return NewMCPServiceWithDiscovery(utility.FetchTools)
}

// NewMCPServiceWithDiscovery accepts a discovery transport. Production uses
// utility.FetchTools, which validates and pins every remote address.
func NewMCPServiceWithDiscovery(fetch func(context.Context, utility.FetchOptions) ([]utility.Tool, error)) *MCPService {
	return &MCPService{
		mcpServerDAO:  dao.NewMCPServerDAO(),
		fetchMCPTools: fetch,
	}
}

// CreateMCPServerRequest is the request payload for creating an MCP server.
type CreateMCPServerRequest struct {
	Timeout     float64         `json:"timeout,omitempty"`
	Name        string          `json:"name"`
	URL         string          `json:"url"`
	ServerType  string          `json:"server_type"`
	Description *string         `json:"description,omitempty"`
	Variables   json.RawMessage `json:"variables,omitempty"`
	Headers     json.RawMessage `json:"headers,omitempty"`
}

// CreateMCPServerResponse is the response payload for creating an MCP server.
type CreateMCPServerResponse struct {
	ID          string         `json:"id"`
	TenantID    string         `json:"tenant_id"`
	Name        string         `json:"name"`
	URL         string         `json:"url"`
	ServerType  string         `json:"server_type"`
	Description *string        `json:"description,omitempty"`
	Variables   entity.JSONMap `json:"variables"`
	Headers     entity.JSONMap `json:"headers"`
}

// CreateMCPServer creates an MCP server owned by a tenant.
func (s *MCPService) CreateMCPServer(ctx context.Context, tenantID string, req CreateMCPServerRequest) (*CreateMCPServerResponse, common.ErrorCode, error) {
	if !isValidMCPServerType(req.ServerType) {
		return nil, common.CodeDataError, errors.New("Unsupported MCP server type.")
	}

	if strings.TrimSpace(req.Name) == "" || len([]byte(req.Name)) > mcpServerNameLimit {
		return nil, common.CodeDataError, fmt.Errorf("Invalid MCP name or length is %d which is large than 255.", len([]byte(req.Name)))
	}

	if tenantID == "" {
		return nil, common.CodeAuthenticationError, errors.New("No authorization.")
	}
	parsed, err := url.Parse(req.URL)
	if err != nil || (parsed.Scheme != "https" && parsed.Scheme != "http") || parsed.Hostname() == "" || parsed.User != nil || parsed.Fragment != "" || strings.TrimSpace(req.URL) != req.URL {
		return nil, common.CodeArgumentError, errors.New("Invalid url.")
	}
	headers, err := mcpJSONMap(req.Headers)
	if err != nil {
		return nil, common.CodeArgumentError, err
	}
	variables, err := mcpJSONMap(req.Variables)
	if err != nil {
		return nil, common.CodeArgumentError, err
	}
	for key, value := range headers {
		v, ok := value.(string)
		if !ok || key == "" || strings.ContainsAny(key+v, "\r\n") {
			return nil, common.CodeArgumentError, errors.New("Invalid MCP headers.")
		}
	}
	if _, err := mcpDiscoveryTimeout(req.Timeout); err != nil {
		return nil, common.CodeDataError, err
	}
	server := &entity.MCPServer{
		ID:          utility.GenerateUUID(),
		Name:        req.Name,
		TenantID:    tenantID,
		URL:         req.URL,
		ServerType:  req.ServerType,
		Description: req.Description,
		Variables:   variables,
		Headers:     headers,
	}

	db := dao.DB.WithContext(ctx).Session(&gorm.Session{Logger: logger.Discard})
	if err := authorizeMCPManagement(db, tenantID, false); err != nil {
		return nil, mcpDiscoveryCode(err), errors.New("MCP server unavailable.")
	}
	if taken, err := s.mcpServerDAO.NameTaken(ctx, db, tenantID, server.Name, ""); err != nil {
		return nil, common.CodeServerError, errors.New("Unable to check MCP name.")
	} else if taken {
		return nil, common.CodeDataError, ErrMCPDuplicateName
	}
	if err := s.refreshMCPTools(ctx, server, nil, req.Timeout); err != nil {
		return nil, common.CodeDataError, err
	}
	err = db.Transaction(func(tx *gorm.DB) error {
		if err := authorizeMCPManagement(tx, tenantID, true); err != nil {
			return err
		}
		taken, err := s.mcpServerDAO.LockAndCheckName(ctx, tx, tenantID, server.Name, "")
		if err != nil {
			return err
		}
		if taken {
			return ErrMCPDuplicateName
		}
		return tx.Create(server).Error
	})
	if errors.Is(err, ErrMCPDuplicateName) {
		return nil, common.CodeDataError, ErrMCPDuplicateName
	}
	if err != nil {
		return nil, mcpDiscoveryCode(err), errors.New("Unable to create MCP server.")
	}

	return &CreateMCPServerResponse{
		ID:          server.ID,
		TenantID:    server.TenantID,
		Name:        server.Name,
		URL:         server.URL,
		ServerType:  server.ServerType,
		Description: server.Description,
		Variables:   entity.JSONMap{"tools": map[string]interface{}{}},
		Headers:     entity.JSONMap{},
	}, common.CodeSuccess, nil
}

func isValidMCPServerType(serverType string) bool {
	return serverType == mcpServerTypeSSE || serverType == mcpServerTypeStreamableHTTP
}

func mcpJSONMap(raw json.RawMessage) (entity.JSONMap, error) {
	raw = bytes.TrimSpace(raw)
	if len(raw) == 0 {
		return entity.JSONMap{}, nil
	}
	var text string
	if json.Unmarshal(raw, &text) == nil {
		raw = []byte(text)
	}
	var value entity.JSONMap
	if json.Unmarshal(raw, &value) != nil || value == nil {
		return nil, errors.New("MCP settings must be JSON objects.")
	}
	return value, nil
}

// DeleteMCPServer refuses deletion while a saved canvas or version references it.
// MCP configuration is SQL-only; it does not own remote server data or storage objects.
func (s *MCPService) DeleteMCPServer(ctx context.Context, tenantID, mcpID string) (bool, common.ErrorCode, error) {
	if tenantID == "" {
		return false, common.CodeAuthenticationError, errors.New("No authorization.")
	}
	if strings.TrimSpace(mcpID) == "" {
		return false, common.CodeArgumentError, errors.New("mcp_id is required")
	}
	code := common.CodeServerError
	err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var tenant entity.Tenant
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ?", tenantID).Take(&tenant).Error; err != nil {
			return err
		}
		var row entity.MCPServer
		if err := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ? AND tenant_id = ?", mcpID, tenantID).Take(&row).Error; err != nil {
			if errors.Is(err, gorm.ErrRecordNotFound) {
				code = common.CodeDataError
			}
			return err
		}
		for _, table := range []string{"t_ai_user_canvases", "t_ai_user_canvas_version"} {
			var count int64
			// JSONPath variables keep user input out of SQL and match exact mcp_id values.
			err := tx.Table(table).Where("jsonb_path_exists(dsl, CAST(? AS jsonpath), jsonb_build_object('id', CAST(? AS text)))", "$.**.mcp_id ? (@ == $id)", mcpID).Count(&count).Error
			if err != nil {
				return err
			}
			if count != 0 {
				code = common.CodeOperatingError
				return errors.New("MCP server is referenced by a saved agent.")
			}
		}
		result := tx.Where("id = ? AND tenant_id = ?", mcpID, tenantID).Delete(&entity.MCPServer{})
		if result.Error != nil {
			return result.Error
		}
		if result.RowsAffected != 1 {
			code = common.CodeDataError
			return gorm.ErrRecordNotFound
		}
		return nil
	})
	if err != nil {
		if code == common.CodeOperatingError {
			return false, code, errors.New("MCP server is referenced by a saved agent.")
		}
		return false, code, errors.New("Unable to delete MCP server.")
	}
	return true, common.CodeSuccess, nil
}

// MCPServerListItem exposes display data, never saved credentials.
type MCPServerListItem struct {
	ID          string         `json:"id"`
	Name        string         `json:"name"`
	ServerType  string         `json:"server_type"`
	URL         string         `json:"url"`
	Description *string        `json:"description"`
	Variables   entity.JSONMap `json:"variables"`
	CreateDate  *time.Time     `json:"create_date"`
	UpdateDate  *time.Time     `json:"update_date"`
}

type ListMCPServersResponse struct {
	MCPServers []MCPServerListItem `json:"mcp_servers"`
	Total      int64               `json:"total"`
}

// ListMCPServers is a management operation guarded by active tenant ownership.
func (s *MCPService) ListMCPServers(ctx context.Context, userID, tenantID string, opts dao.MCPListQuery) (*ListMCPServersResponse, common.ErrorCode, error) {
	if opts.Page < 0 || opts.PageSize < 0 || opts.PageSize > 100 || (opts.PageSize > 0 && opts.Page > math.MaxInt/opts.PageSize) {
		return nil, common.CodeArgumentError, errors.New("Invalid MCP pagination.")
	}
	if _, err := dao.MCPServerOrderColumn(opts.OrderBy); err != nil {
		return nil, common.CodeArgumentError, err
	}
	result := &ListMCPServersResponse{MCPServers: []MCPServerListItem{}}
	err := dao.DB.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		if err := verifyTenantOwner(tx, userID, tenantID); err != nil {
			return err
		}
		var activeTenant int64
		if err := tx.Model(&entity.Tenant{}).Where("id = ? AND status = ?", tenantID, "1").Count(&activeTenant).Error; err != nil {
			return err
		}
		if activeTenant != 1 {
			return errTenantMemberDenied
		}
		rows, total, err := s.mcpServerDAO.ListMCPServers(ctx, tx, tenantID, opts)
		if err != nil {
			return err
		}
		result.Total = total
		for _, row := range rows {
			// Go management currently creates only empty tool metadata. Arbitrary
			// saved tools may embed credentials and are not a trusted display DTO.
			variables := entity.JSONMap{"tools": map[string]any{}}
			// Connection URL query parameters may contain tokens.
			endpoint, err := url.Parse(row.URL)
			if err != nil {
				return errors.New("Invalid saved MCP endpoint.")
			}
			endpoint.User, endpoint.RawQuery, endpoint.Fragment = nil, "", ""
			result.MCPServers = append(result.MCPServers, MCPServerListItem{ID: row.ID, Name: row.Name, ServerType: row.ServerType, URL: endpoint.String(), Description: row.Description, Variables: variables, CreateDate: row.CreateDate, UpdateDate: row.UpdateDate})
		}
		return nil
	})
	if err != nil {
		if errors.Is(err, errTenantMemberDenied) {
			return nil, common.CodeAuthenticationError, errTenantMemberDenied
		}
		return nil, common.CodeServerError, errors.New("Unable to list MCP servers.")
	}
	return result, common.CodeSuccess, nil
}

type ExportMCPServer struct {
	Type               string      `json:"type"`
	URL                string      `json:"url"`
	Name               string      `json:"name"`
	AuthorizationToken interface{} `json:"authorization_token"`
	Tools              interface{} `json:"tools"`
}

type ExportMCPServerResponse struct {
	MCPServers map[string]ExportMCPServer `json:"mcpServers"`
}

func (s *MCPService) GetMCPServer(ctx context.Context, tenantID, mcpID string) (*entity.MCPServer, common.ErrorCode, error) {
	var row *entity.MCPServer
	err := dao.DB.WithContext(ctx).Session(&gorm.Session{Logger: logger.Discard}).Transaction(func(tx *gorm.DB) error {
		if err := authorizeMCPManagement(tx, tenantID, false); err != nil {
			return err
		}
		var err error
		row, err = s.mcpServerDAO.GetByIDAndTenant(ctx, tx, mcpID, tenantID)
		return err
	}, &sql.TxOptions{Isolation: sql.LevelRepeatableRead, ReadOnly: true})
	if errors.Is(err, gorm.ErrRecordNotFound) || errors.Is(err, errTenantMemberDenied) {
		return nil, common.CodeDataError, fmt.Errorf("Cannot find MCP server %s for user %s", mcpID, tenantID)
	}
	if err != nil {
		return nil, common.CodeServerError, errors.New("Unable to read MCP server.")
	}
	return row, common.CodeSuccess, nil
}
func (s *MCPService) ExportMCPServer(ctx context.Context, userID, mcpID string) (*ExportMCPServerResponse, common.ErrorCode, error) {
	server, code, err := s.GetMCPServer(ctx, userID, mcpID)
	if err != nil {
		return nil, code, err
	}
	return newExportMCPServerResponse(server), common.CodeSuccess, nil
}

func newExportMCPServerResponse(server *entity.MCPServer) *ExportMCPServerResponse {
	vars := server.Variables
	if vars == nil {
		vars = entity.JSONMap{}
	}

	token := interface{}("")
	if value, ok := vars["authorization_token"]; ok {
		token = value
	}
	tools := vars["tools"]
	if tools == nil {
		tools = map[string]interface{}{}
	}
	return &ExportMCPServerResponse{
		MCPServers: map[string]ExportMCPServer{
			server.Name: {
				Type:               server.ServerType,
				URL:                server.URL,
				Name:               server.Name,
				AuthorizationToken: token,
				Tools:              tools,
			},
		},
	}
}
