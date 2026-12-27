package service

import (
	"context"
	"encoding/json"
	"errors"
	"maps"
	"net/url"
	"reflect"
	"strconv"
	"strings"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
	"gorm.io/gorm/logger"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
)

type UpdateMCPServerRequest struct {
	Timeout     json.RawMessage `json:"timeout"`
	Name        *string         `json:"name"`
	URL         *string         `json:"url"`
	ServerType  *string         `json:"server_type"`
	Description json.RawMessage `json:"description"`
	Headers     json.RawMessage `json:"headers"`
	Variables   json.RawMessage `json:"variables"`
}

func (s *MCPService) UpdateMCPServer(ctx context.Context, userID, id string, req UpdateMCPServerRequest) (*MCPServerListItem, common.ErrorCode, error) {
	updates := map[string]any{}
	if strings.TrimSpace(id) == "" {
		return nil, common.CodeArgumentError, errors.New("MCP ID is required.")
	}
	if req.Name != nil {
		if strings.TrimSpace(*req.Name) == "" || len([]byte(*req.Name)) > mcpServerNameLimit {
			return nil, common.CodeArgumentError, errors.New("Invalid MCP name.")
		}
		updates["name"] = *req.Name
	}
	if req.URL != nil {
		endpoint, err := url.Parse(*req.URL)
		if err != nil || (endpoint.Scheme != "http" && endpoint.Scheme != "https") || endpoint.Hostname() == "" || endpoint.User != nil || endpoint.Fragment != "" || strings.TrimSpace(*req.URL) != *req.URL {
			return nil, common.CodeArgumentError, errors.New("Invalid MCP endpoint.")
		}
		updates["url"] = *req.URL
	}
	if req.ServerType != nil {
		if !isValidMCPServerType(*req.ServerType) {
			return nil, common.CodeArgumentError, errors.New("Unsupported MCP server type.")
		}
		updates["server_type"] = *req.ServerType
	}
	if req.Description != nil {
		var desc *string
		if json.Unmarshal(req.Description, &desc) != nil {
			return nil, common.CodeArgumentError, errors.New("Invalid MCP description.")
		}
		updates["description"] = desc
	}
	for key, raw := range map[string]json.RawMessage{"headers": req.Headers, "variables": req.Variables} {
		if raw == nil {
			continue
		}
		var value entity.JSONMap
		if json.Unmarshal(raw, &value) != nil || value == nil {
			return nil, common.CodeArgumentError, errors.New("MCP settings must be JSON objects.")
		}
		if key == "headers" {
			for name, item := range value {
				text, ok := item.(string)
				if !ok || name == "" || strings.ContainsAny(name+text, "\r\n") {
					return nil, common.CodeArgumentError, errors.New("Invalid MCP headers.")
				}
			}
		} else {
			delete(value, "tools")
		}
		updates[key] = value
	}
	seconds, err := mcpEditTimeout(req.Timeout)
	if err != nil {
		return nil, common.CodeDataError, err
	}
	db := dao.DB.WithContext(ctx).Session(&gorm.Session{Logger: logger.Discard})
	var previous *entity.MCPServer
	if req.URL != nil || req.ServerType != nil || req.Headers != nil || req.Variables != nil {
		// Run discovery outside the write transaction and recheck ownership and
		// the connection snapshot under lock before publishing the refreshed tools.
		if err := authorizeMCPManagement(db, userID, false); err != nil {
			return nil, mcpDiscoveryCode(err), errors.New("MCP server unavailable.")
		}
		previous, err = s.mcpServerDAO.GetByIDAndTenant(ctx, db, id, userID)
		if err != nil {
			return nil, mcpDiscoveryCode(err), errors.New("MCP server unavailable.")
		}
		if req.Name != nil {
			if taken, err := s.mcpServerDAO.NameTaken(ctx, db, userID, *req.Name, id); err != nil {
				return nil, common.CodeServerError, errors.New("Unable to check MCP name.")
			} else if taken {
				return nil, common.CodeArgumentError, ErrMCPDuplicateName
			}
		}
		candidate := *previous
		candidate.Variables = maps.Clone(previous.Variables)
		if req.URL != nil {
			candidate.URL = *req.URL
			if !canReuseMCPSettings(previous, req) {
				return nil, common.CodeArgumentError, errors.New("Provide new MCP settings when changing origin.")
			}
		}
		if req.ServerType != nil {
			candidate.ServerType = *req.ServerType
		}
		if req.Headers != nil {
			candidate.Headers = updates["headers"].(entity.JSONMap)
		}
		if req.Variables != nil {
			candidate.Variables = updates["variables"].(entity.JSONMap)
		}
		if err := s.refreshMCPTools(ctx, &candidate, previous.Variables, seconds); err != nil {
			return nil, common.CodeDataError, err
		}
		updates["variables"] = candidate.Variables
	}
	var row entity.MCPServer
	err = db.Transaction(func(tx *gorm.DB) error {
		if err := authorizeMCPManagement(tx, userID, true); err != nil {
			return err
		}
		q := tx.Clauses(clause.Locking{Strength: "UPDATE"}).Where("id = ? AND tenant_id = ?", id, userID)
		if previous == nil {
			q = q.Select("id")
		}
		if err := q.Take(&row).Error; err != nil {
			return err
		}
		if previous != nil && (row.URL != previous.URL || row.ServerType != previous.ServerType || !reflect.DeepEqual(row.Headers, previous.Headers) || !reflect.DeepEqual(row.Variables, previous.Variables)) {
			return errMCPConnectionChanged
		}
		if req.Name != nil {
			taken, err := s.mcpServerDAO.LockAndCheckName(ctx, tx, userID, *req.Name, id)
			if err != nil {
				return err
			}
			if taken {
				return ErrMCPDuplicateName
			}
		}
		if len(updates) > 0 {
			if err := tx.Model(&entity.MCPServer{}).Where("id = ? AND tenant_id = ?", id, userID).Updates(updates).Error; err != nil {
				return err
			}
		}
		return tx.Select("id", "name", "url", "tenant_id", "server_type", "description", "create_date", "update_date").Where("id = ? AND tenant_id = ?", id, userID).Take(&row).Error
	})
	if errors.Is(err, errTenantMemberDenied) || errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeForbidden, errors.New("MCP server unavailable.")
	}
	if errors.Is(err, errMCPConnectionChanged) {
		return nil, common.CodeDataError, err
	}
	if errors.Is(err, ErrMCPDuplicateName) {
		return nil, common.CodeArgumentError, ErrMCPDuplicateName
	}
	if err != nil {
		return nil, common.CodeServerError, errors.New("Unable to update MCP server.")
	}
	endpoint, err := url.Parse(row.URL)
	if err != nil {
		return nil, common.CodeServerError, errors.New("Invalid saved MCP endpoint.")
	}
	endpoint.RawQuery = ""
	endpoint.Fragment = ""
	endpoint.User = nil
	return &MCPServerListItem{ID: row.ID, Name: row.Name, URL: endpoint.String(), ServerType: row.ServerType, Description: row.Description, Variables: entity.JSONMap{"tools": map[string]any{}}, CreateDate: row.CreateDate, UpdateDate: row.UpdateDate}, common.CodeSuccess, nil
}

var ErrMCPDuplicateName = errors.New("Duplicated MCP server name.")

var errMCPConnectionChanged = errors.New("MCP settings changed during discovery. Retry the update.")

func mcpEditTimeout(raw json.RawMessage) (float64, error) {
	if len(raw) == 0 {
		return 0, nil
	}
	var seconds float64
	if err := json.Unmarshal(raw, &seconds); err != nil {
		var text string
		if json.Unmarshal(raw, &text) != nil {
			return 0, errors.New("Invalid MCP timeout.")
		}
		seconds, err = strconv.ParseFloat(strings.TrimSpace(text), 64)
		if err != nil {
			return 0, errors.New("Invalid MCP timeout.")
		}
	}
	_, err := mcpDiscoveryTimeout(seconds)
	return seconds, err
}

func canReuseMCPSettings(previous *entity.MCPServer, req UpdateMCPServerRequest) bool {
	oldURL, err := url.Parse(previous.URL)
	if err != nil {
		return false
	}
	newURL, err := url.Parse(*req.URL)
	if err != nil {
		return false
	}
	if oldURL.Scheme == newURL.Scheme && strings.EqualFold(oldURL.Host, newURL.Host) {
		return true
	}
	if req.Headers == nil && len(previous.Headers) > 0 {
		return false
	}
	if req.Variables == nil {
		for key := range previous.Variables {
			if key != "tools" {
				return false
			}
		}
	}
	return true
}
