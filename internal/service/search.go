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
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"gorm.io/gorm"
	"maps"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/utility"
	"strings"
)

// ErrSearchWriteDenied covers missing searches and searches owned by another user.
var ErrSearchWriteDenied = errors.New("no authorization")

// SearchService search service
type SearchService struct {
	searchDAO     *dao.SearchDAO
	userTenantDAO *dao.UserTenantDAO
}

// NewSearchService create search service
func NewSearchService() *SearchService {
	return &SearchService{
		searchDAO:     dao.NewSearchDAO(),
		userTenantDAO: dao.NewUserTenantDAO(),
	}
}

// SearchWithTenantInfo search with tenant info
type SearchWithTenantInfo struct {
	*entity.Search
	Nickname     string `json:"nickname"`
	TenantAvatar string `json:"tenant_avatar,omitempty"`
}

// ListSearchAppsRequest list search apps request
type ListSearchAppsRequest struct {
	OwnerIDs []string `json:"owner_ids,omitempty"`
}

// ListSearchAppsResponse list search apps response
type ListSearchAppsResponse struct {
	SearchApps []map[string]interface{} `json:"search_apps"`
	Total      int64                    `json:"total"`
}

type SearchShareDetail struct {
	ID           string                 `json:"id"`
	Avatar       *string                `json:"avatar"`
	TenantID     string                 `json:"tenant_id"`
	Name         string                 `json:"name"`
	Description  *string                `json:"description,omitempty"`
	CreatedBy    string                 `json:"created_by"`
	SearchConfig map[string]interface{} `json:"search_config"`
	UpdateTime   *int64                 `json:"update_time,omitempty"`
}

// ListSearches list search apps with advanced filtering (equivalent to list_search_app)
func (s *SearchService) ListSearches(ctx context.Context, userID string, keywords string, page, pageSize int, orderby string, desc bool, ownerIDs []string) (*ListSearchAppsResponse, error) {
	if ownerIDs != nil {
		var err error
		ownerIDs, err = s.filterAccessibleSearchOwnerIDs(ctx, userID, ownerIDs)
		if err != nil {
			return nil, err
		}
		if len(ownerIDs) == 0 {
			return &ListSearchAppsResponse{SearchApps: []map[string]any{}}, nil
		}
	}
	searches, total, err := s.searchDAO.ListByTenantIDs(ctx, dao.DB, ownerIDs, userID, page, pageSize, orderby, desc, keywords)
	if err != nil {
		return nil, err
	}

	// Convert to response format
	searchApps := make([]map[string]interface{}, len(searches))
	for i, search := range searches {
		searchApps[i] = s.toSearchAppResponse(&search.Search)
		searchApps[i]["nickname"] = ownerDisplayName(search.Nickname, search.TenantID)
		if search.TenantAvatar != nil {
			searchApps[i]["tenant_avatar"] = *search.TenantAvatar
		}
	}

	return &ListSearchAppsResponse{
		SearchApps: searchApps,
		Total:      total,
	}, nil
}

func (s *SearchService) filterAccessibleSearchOwnerIDs(ctx context.Context, userID string, ownerIDs []string) ([]string, error) {
	tenantIDs, err := s.userTenantDAO.GetTenantIDsByUserID(ctx, dao.DB, userID)
	if err != nil {
		return nil, err
	}

	allowed := map[string]struct{}{}
	for _, tenantID := range tenantIDs {
		tenantID = strings.TrimSpace(tenantID)
		if tenantID != "" {
			allowed[tenantID] = struct{}{}
		}
	}

	filtered := make([]string, 0, len(ownerIDs))
	seen := make(map[string]struct{}, len(ownerIDs))
	for _, ownerID := range ownerIDs {
		ownerID = strings.TrimSpace(ownerID)
		if ownerID == "" {
			continue
		}
		if _, ok := allowed[ownerID]; !ok {
			continue
		}
		if _, ok := seen[ownerID]; ok {
			continue
		}
		seen[ownerID] = struct{}{}
		filtered = append(filtered, ownerID)
	}
	return filtered, nil
}

// toSearchAppResponse converts search model to response format
func (s *SearchService) toSearchAppResponse(search *entity.Search) map[string]interface{} {
	result := map[string]interface{}{
		"id":            search.ID,
		"tenant_id":     search.TenantID,
		"name":          search.Name,
		"description":   search.Description,
		"created_by":    search.CreatedBy,
		"status":        search.Status,
		"create_time":   search.CreateTime,
		"update_time":   search.UpdateTime,
		"search_config": search.SearchConfig,
	}

	if search.Avatar != nil {
		result["avatar"] = *search.Avatar
	}

	// Add joined fields from user table
	// Note: These fields are populated by the DAO query with Select clause
	// but GORM will map them to the model's embedded fields if available
	// We need to handle the extra fields manually

	return result
}

// CreateSearchResponse create search response
// Reference: api/apps/restful_apis/search_api.py::create_search - returns {"search_id": req["id"]}
type CreateSearchResponse struct {
	SearchID string `json:"search_id"` // UUID format
}

var ErrSearchGeneration = errors.New("invalid search generation configuration")

func mergeSearchConfig(current entity.JSONMap, patch map[string]any) (entity.JSONMap, error) {
	merged := make(entity.JSONMap, len(current)+len(patch))
	maps.Copy(merged, current)
	maps.Copy(merged, patch)
	raw, changed := patch["llm_setting"]
	if !changed {
		if current != nil {
			return merged, nil
		}
		raw = map[string]any{}
	}
	settings, err := searchSettings(raw, current["llm_setting"])
	if err != nil {
		return nil, ErrSearchGeneration
	}
	merged["llm_setting"] = settings
	return merged, nil
}

// CreateSearch creates a new search app
// Reference: api/apps/restful_apis/search_api.py::create_search
// Python implementation steps:
// 1. Get JSON request body with name (required) and description (optional)
// 2. Validate name is string, non-empty, and max 255 bytes
// 3. Generate unique name using duplicate_name(SearchService.query, name, tenant_id)
// 4. Generate UUID for search ID
// 5. Set fields: id, name, description, tenant_id, created_by
// 6. Save to database within DB.atomic() transaction
// 7. Return {search_id: id} on success
func (s *SearchService) CreateSearch(ctx context.Context, userID string, name string, description *string, config map[string]any) (*CreateSearchResponse, error) {
	if err := common.ValidateName(name); err != nil {
		return nil, err
	}
	name = strings.TrimSpace(name)
	// Generate UUID for search ID (same as Python get_uuid())
	searchID := utility.GenerateUUID()

	// Generate unique name (same as Python duplicate_name)
	var lookupErr error
	uniqueName, err := common.DuplicateName(func(name string, tid string) bool {
		existing, queryErr := s.searchDAO.GetByNameAndTenant(ctx, dao.DB, name, tid)
		if queryErr != nil {
			lookupErr = queryErr
			return false
		}
		return len(existing) > 0
	}, name, userID)
	if lookupErr != nil {
		return nil, fmt.Errorf("failed to check search name: %w", lookupErr)
	}
	if err != nil {
		return nil, err
	}

	merged, err := mergeSearchConfig(nil, config)
	if err != nil {
		return nil, err
	}

	// Create search entity
	search := &entity.Search{
		ID:           searchID,
		TenantID:     userID,
		Name:         uniqueName,
		CreatedBy:    userID,
		SearchConfig: merged,
	}

	if description != nil {
		search.Description = description
	}

	// Set default status ("1" = valid/active, same as Python StatusEnum.VALID.value)
	status := "1"
	search.Status = &status

	// Save to database
	if err := s.searchDAO.Create(ctx, dao.DB, search); err != nil {
		return nil, fmt.Errorf("failed to create search: %w", err)
	}

	return &CreateSearchResponse{
		SearchID: searchID,
	}, nil
}

func (s *SearchService) GetSearchDetail(ctx context.Context, userID string, searchID string) (*entity.Search, error) {
	// Step 1: Get user tenants (same as Python UserTenantService.query(user_id=current_user.id))
	tenants, err := s.userTenantDAO.GetActiveByUserID(ctx, dao.DB, userID)
	if err != nil {
		return nil, fmt.Errorf("failed to get user tenants: %w", err)
	}

	// Step 2: Check if user has permission to access this search
	// Python: for tenant in tenants: if SearchService.query(tenant_id=tenant.tenant_id, id=search_id): break
	hasPermission := false
	for _, tenant := range tenants {
		searches, err := s.searchDAO.QueryByTenantIDAndID(ctx, dao.DB, tenant.TenantID, searchID)
		if err != nil {
			return nil, err
		}
		if len(searches) > 0 {
			hasPermission = true
			break
		}
	}

	if !hasPermission {
		return nil, fmt.Errorf("has no permission for this operation")
	}

	// Step 3: Get search detail (same as Python SearchService.get_detail(search_id))
	search, err := s.searchDAO.GetByID(ctx, dao.DB, searchID)
	if err != nil {
		return nil, fmt.Errorf("can't find this Search App")
	}

	return search, nil
}

// GetSearchShareDetail returns the joined share-detail payload for public
// searchbot pages after verifying the caller can access the search app.
func (s *SearchService) GetSearchShareDetail(ctx context.Context, userID, searchID string) (*SearchShareDetail, error) {
	search, err := s.GetSearchDetail(ctx, userID, searchID)
	if err != nil {
		return nil, err
	}

	detail, err := s.searchDAO.GetDetailByID(ctx, dao.DB, searchID)
	if err != nil {
		return nil, err
	}
	if detail == nil || search.TenantID != detail.TenantID {
		return nil, fmt.Errorf("can't find this Search App")
	}

	// Search configurations can also contain provider credentials and dataset internals.
	config := make(map[string]interface{})
	for _, key := range []string{"summary", "related_search", "use_kg", "web_search", "query_mindmap", "use_rerank"} {
		if value, ok := detail.SearchConfig[key].(bool); ok {
			config[key] = value
		}
	}
	return &SearchShareDetail{
		ID:           detail.ID,
		Avatar:       detail.Avatar,
		TenantID:     detail.TenantID,
		Name:         detail.Name,
		Description:  detail.Description,
		CreatedBy:    detail.CreatedBy,
		SearchConfig: config,
		UpdateTime:   detail.UpdateTime,
	}, nil
}

// DeleteSearch deletes a search app by ID
func (s *SearchService) DeleteSearch(ctx context.Context, userID string, searchID string) error {
	// Step 1: Check deletion permission (same as Python SearchService.accessible4deletion)
	// Python: cls.model.select().where(cls.model.id == search_id, cls.model.created_by == user_id, cls.model.status == StatusEnum.VALID.value).first()

	status, err := s.searchDAO.Accessible4Deletion(ctx, dao.DB, searchID, userID)
	if err != nil {
		return fmt.Errorf("failed to check deletion permission: %w", err)
	}

	if !status {
		return ErrSearchWriteDenied
	}

	// Step 2: Execute delete (same as Python SearchService.delete_by_id)
	// Python: cls.model.delete().where(cls.model.id == pid).execute()
	if err = s.searchDAO.DeleteByID(ctx, dao.DB, userID, searchID); err != nil {
		return fmt.Errorf("failed to delete search App %s: %w", searchID, err)
	}

	return nil
}

// UpdateSearchRequest update search request
// Reference: api/apps/restful_apis/search_api.py::update
// Required fields: name, search_config
// Optional fields: description
// Immutable fields: search_id, tenant_id, created_by, update_time, id (will be removed)
type UpdateSearchRequest struct {
	Name         string                 `json:"name" binding:"required"`
	Description  *string                `json:"description,omitempty"`
	SearchConfig map[string]interface{} `json:"search_config" binding:"required"`
	Avatar       *string                `json:"avatar,omitempty"`
}

func (s *SearchService) UpdateSearch(ctx context.Context, userID string, searchID string, req *UpdateSearchRequest) (*entity.Search, error) {
	// Step 1: Check update permission (same as delete - uses accessible4deletion)
	// Only creator can update

	status, err := s.searchDAO.Accessible4Deletion(ctx, dao.DB, searchID, userID)
	if err != nil {
		return nil, fmt.Errorf("failed to check deletion permission: %w", err)
	}

	if !status {
		return nil, ErrSearchWriteDenied
	}

	// Step 2: Get existing search
	// Python: search_app = SearchService.query(tenant_id=current_user.id, id=search_id)[0]
	search, err := s.searchDAO.GetByTenantIDAndID(ctx, dao.DB, userID, searchID)
	if err != nil {
		return nil, fmt.Errorf("cannot find search %s", searchID)
	}

	// Step 3: Check for duplicate name (if name changed)
	// Python: if req["name"].lower() != search_app.name.lower() and len(SearchService.query(...)) >= 1
	if req == nil {
		return nil, errors.New("search update is required")
	}
	if err := common.ValidateName(req.Name); err != nil {
		return nil, err
	}
	trimmedName := strings.TrimSpace(req.Name)
	if search.Name != trimmedName {
		existing, err := s.searchDAO.GetByNameAndTenant(ctx, dao.DB, trimmedName, userID)
		if err != nil {
			return nil, fmt.Errorf("failed to check search name: %w", err)
		}
		if len(existing) > 0 {
			return nil, fmt.Errorf("duplicated search name")
		}
	}

	mergedConfig, err := mergeSearchConfig(search.SearchConfig, req.SearchConfig)
	if err != nil {
		return nil, err
	}

	// Step 5: Prepare updates (excluding immutable fields)
	// Python removes: search_id, tenant_id, created_by, update_time, id
	updates := map[string]interface{}{
		"name":          trimmedName,
		"search_config": mergedConfig,
	}

	if req.Description != nil {
		updates["description"] = *req.Description
	}
	if req.Avatar != nil {
		updates["avatar"] = *req.Avatar
	}

	// Step 6: Execute update
	// Python: SearchService.update_by_id(search_id, req)
	if err = s.searchDAO.UpdateByID(ctx, dao.DB, searchID, updates); err != nil {
		return nil, fmt.Errorf("failed to update search: %w", err)
	}

	// Step 7: Fetch updated search
	// Python: e, updated_search = SearchService.get_by_id(search_id)
	updatedSearch, err := s.searchDAO.GetByID(ctx, dao.DB, searchID)
	if err != nil {
		return nil, fmt.Errorf("failed to fetch updated search: %w", err)
	}

	return updatedSearch, nil
}

// GetDetail gets search details by ID including search_config
func (s *SearchService) GetDetail(ctx context.Context, searchID string) (map[string]interface{}, error) {
	search, err := s.searchDAO.GetByID(ctx, dao.DB, searchID)

	if err != nil {
		return nil, err
	}

	result := map[string]interface{}{
		"id":            search.ID,
		"tenant_id":     search.TenantID,
		"name":          search.Name,
		"description":   search.Description,
		"created_by":    search.CreatedBy,
		"status":        search.Status,
		"create_time":   search.CreateTime,
		"update_time":   search.UpdateTime,
		"search_config": search.SearchConfig,
	}

	if search.Avatar != nil {
		result["avatar"] = *search.Avatar
	}

	return result, nil
}

// SearchCompletionsRequest takes its search ID exclusively from the route.
type SearchCompletionsRequest struct {
	Question          string          `json:"question"`
	KBIDs             []string        `json:"kb_ids,omitempty"`
	ReferenceMetadata json.RawMessage `json:"reference_metadata,omitempty"`
}

// SearchCompletionPlan keeps the authorized configuration together with the
// selected datasets, including an explicitly empty saved selection.
type SearchCompletionPlan struct {
	UserID  string
	Request AskRequest
}

func (s *SearchService) PrepareCompletion(ctx context.Context, userID, searchID string, req *SearchCompletionsRequest) (*SearchCompletionPlan, error) {
	if req == nil || strings.TrimSpace(req.Question) == "" || searchID == "" || searchID != strings.TrimSpace(searchID) {
		return nil, ErrRetrievalArgument
	}
	search, config, err := readableRetrievalConfig(ctx, userID, searchID)
	if err != nil {
		return nil, err
	}
	if search.CreatedBy != userID {
		return nil, ErrSearchbotAccessDenied
	}
	ids := req.KBIDs
	if saved, ok := config["kb_ids"]; ok {
		ids = nil // Never overwrite the caller's slice when decoding the saved selection.
		raw, err := json.Marshal(saved)
		if err != nil || json.Unmarshal(raw, &ids) != nil {
			return nil, ErrRetrievalArgument
		}
	}
	plan := &SearchCompletionPlan{UserID: userID, Request: AskRequest{Question: strings.TrimSpace(req.Question), KBIDs: ids, SearchID: searchID,
		prepared: &answerRetrievalOptions{search: search, config: config}}}
	if err := ValidateAskRequest(&plan.Request); err != nil {
		return nil, err
	}
	if id, err := (&dao.KnowledgebaseDAO{}).FirstUnreadableID(ctx, dao.DB, plan.Request.KBIDs, userID); err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			if id == "" {
				return nil, ErrRetrievalArgument
			}
			return nil, &SearchDatasetError{ID: id}
		}
		return nil, err
	}
	return plan, nil
}

// MindMapConfig checks current membership before selecting the model owner.
func (s *SearchService) MindMapConfig(ctx context.Context, actor, id string) (string, map[string]any, error) {
	if id == "" {
		return actor, map[string]any{}, nil
	}
	row, cfg, err := readableRetrievalConfig(ctx, actor, id)
	if err != nil {
		return "", nil, err
	}
	if value, exists := cfg["chat_id"]; exists && value == nil {
		return "", nil, ErrSearchbotArgument
	}
	if _, err := searchbotSelector(cfg["chat_id"]); err != nil {
		return "", nil, err
	}
	return row.TenantID, cfg, nil
}

// SearchDatasetError is returned only after the caller owns the search.
type SearchDatasetError struct{ ID string }

func (e *SearchDatasetError) Error() string { return "You don't own the dataset " + e.ID }
func (e *SearchDatasetError) Unwrap() error { return ErrSearchbotAccessDenied }
