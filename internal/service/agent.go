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
	"encoding/json"
	"errors"
	"fmt"
	"multirag/internal/agent/runtime"
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode"
	"unicode/utf8"

	"golang.org/x/text/cases"
	"golang.org/x/text/language"
	"gorm.io/gorm"
	"multirag/internal/agent/canvas"
	"multirag/internal/agent/dsl"
	"multirag/internal/agent/sandbox"
	agenttool "multirag/internal/agent/tool"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
	"multirag/internal/utility"
)

// AgentService agent service
type AgentService struct {
	memoryService *MemoryService
	canvasDAO     *dao.UserCanvasDAO
	userDAO       *dao.UserDAO
	versionDAO    *dao.UserCanvasVersionDAO
	userTenantDAO *dao.UserTenantDAO
	runClient     agentRedisProvider
	modelResolver agentModelResolver
	runID         func() string
}

var agentSandboxOnce sync.Once

// NewAgentService creates the service and installs the configured sandbox adapter.
func NewAgentService() *AgentService {
	agentSandboxOnce.Do(func() {
		if stub, ok := agenttool.GetSandboxClient().(interface{ IsStubSandboxClient() bool }); ok && stub.IsStubSandboxClient() {
			agenttool.SetSandboxClient(sandbox.NewManagerClient())
		}
	})
	return &AgentService{
		canvasDAO:     dao.NewUserCanvasDAO(),
		userDAO:       dao.NewUserDAO(),
		versionDAO:    dao.NewUserCanvasVersionDAO(),
		userTenantDAO: dao.NewUserTenantDAO(),
		runClient:     agentRedisClient,
		modelResolver: resolveAgentModel,
		runID:         utility.GenerateToken,
	}
}

// ListTemplates returns the full system catalogue for an authenticated caller.
func (s *AgentService) ListTemplates(ctx context.Context, userID string) ([]*entity.CanvasTemplate, common.ErrorCode, error) {
	if userID == "" {
		return nil, common.CodeAuthenticationError, fmt.Errorf("No authorization.")
	}
	rows, err := dao.NewCanvasTemplateDAO().GetAll(ctx, dao.DB)
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("Unable to list agent templates.")
	}
	return rows, common.CodeSuccess, nil
}

// normalizeAgentTags preserves first spelling and order within Unicode limits.
// The accepted types match the production Python string/list-of-strings contract.
func normalizeAgentTags(raw any) (string, error) {
	var tags []string
	switch value := raw.(type) {
	case string:
		tags = strings.Split(value, ",")
	case []string:
		tags = make([]string, len(value))
		for i, tag := range value {
			tags[i] = strings.ReplaceAll(tag, ",", " ")
		}
	default:
		return "", fmt.Errorf("tags must be a string or array of strings")
	}
	result := []string{}
	seen := map[string]bool{}
	used := 0
	lower := cases.Lower(language.Und)
	for _, tag := range tags {
		runes := []rune(strings.TrimFunc(tag, func(r rune) bool { return unicode.IsSpace(r) || (r >= 0x1c && r <= 0x1f) }))
		if len(runes) > 64 {
			runes = runes[:64]
		}
		tag = string(runes)
		key := lower.String(tag)
		if tag == "" || seen[key] {
			continue
		}
		extra := len(runes)
		if len(result) > 0 {
			extra++
		}
		if used+extra > 512 {
			break
		}
		seen[key] = true
		result = append(result, tag)
		used += extra
	}
	return strings.Join(result, ","), nil
}

// UpdateAgentTags manages only the caller's canvas, regardless of team read access.
func (s *AgentService) UpdateAgentTags(ctx context.Context, userID, canvasID string, tags any) (bool, common.ErrorCode, error) {
	if userID == "" {
		return false, common.CodeAuthenticationError, fmt.Errorf("No authorization.")
	}
	if canvasID == "" {
		return false, common.CodeArgumentError, fmt.Errorf("agent_id is required")
	}
	normalized, err := normalizeAgentTags(tags)
	if err != nil {
		return false, common.CodeArgumentError, err
	}
	err = s.canvasDAO.UpdateTagsOwned(ctx, dao.DB, userID, canvasID, normalized)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return false, common.CodeOperatingError, fmt.Errorf("agent not found or no permission")
	}
	if err != nil {
		return false, common.CodeServerError, fmt.Errorf("Unable to update agent tags.")
	}
	return true, common.CodeSuccess, nil
}

// AgentItem is one entry in the list response.
type AgentItem struct {
	Type          string  `json:"type"`
	Name          *string `json:"name,omitempty"`
	Scope         *string `json:"scope,omitempty"`
	TemplateCount *int    `json:"template_count,omitempty"`
	Description   *string `json:"description,omitempty"`
	UserID        string  `json:"user_id"`
	TenantID      string  `json:"tenant_id"`
	Nickname      string  `json:"nickname"`
	TenantAvatar  *string `json:"tenant_avatar,omitempty"`
	Tags          string  `json:"tags"`

	ID             string  `json:"id"`
	Avatar         *string `json:"avatar,omitempty"`
	Title          *string `json:"title,omitempty"`
	Permission     string  `json:"permission"`
	CanvasType     *string `json:"canvas_type,omitempty"`
	CanvasCategory string  `json:"canvas_category"`
	CreateTime     *int64  `json:"create_time,omitempty"`
	UpdateTime     *int64  `json:"update_time,omitempty"`
	ReleaseTime    *int64  `json:"release_time,omitempty"`
}

// ListAgentsResponse is the response body for GET /api/v1/agents.
type ListAgentsResponse struct {
	Canvas []*AgentItem `json:"canvas"`
	Total  int64        `json:"total"`
}

type AgentTagCount struct {
	Tag   string `json:"tag"`
	Count int    `json:"count"`
}

func toAgentItem(c *dao.UserCanvasListItem) *AgentItem {
	nickname := ""
	if c.Nickname != nil {
		nickname = *c.Nickname
	}
	if nickname == "" {
		nickname = c.TenantID
	}

	return &AgentItem{
		Type:           c.Type,
		Name:           c.Name,
		Scope:          c.Scope,
		TemplateCount:  c.TemplateCount,
		Description:    c.Description,
		UserID:         c.UserID,
		TenantID:       c.TenantID,
		Nickname:       nickname,
		TenantAvatar:   c.TenantAvatar,
		Tags:           c.Tags,
		ID:             c.ID,
		Avatar:         c.Avatar,
		Title:          c.Title,
		Permission:     c.Permission,
		CanvasType:     c.CanvasType,
		CanvasCategory: c.CanvasCategory,
		CreateTime:     c.CreateTime,
		UpdateTime:     c.UpdateTime,
	}
}

func catalogCategories(raw string) ([]string, error) {
	if raw == "" {
		return nil, nil
	}
	categories := []string{}
	for _, part := range strings.Split(raw, ",") {
		value := strings.TrimSpace(part)
		switch value {
		case "agent_canvas", "dataflow_canvas", dao.CompilationGroupCategory:
			if !slices.Contains(categories, value) {
				categories = append(categories, value)
			}
		default:
			return nil, fmt.Errorf("invalid canvas_category")
		}
	}
	return categories, nil
}

// ListAgents returns agent canvases visible to userID.
// Mirrors Python agent_api.list_agents — validates owner_ids against joined tenants,
// then delegates to the DAO.
func (s *AgentService) ListAgents(
	ctx context.Context,
	userID string,
	keywords string,
	page, pageSize int,
	orderBy string,
	desc bool,
	ownerIDs []string,
	canvasCategory, canvasType string,
	tags []string,
) (*ListAgentsResponse, common.ErrorCode, error) {
	if userID == "" {
		return nil, common.CodeAuthenticationError, fmt.Errorf("No authorization.")
	}
	if err := common.ValidatePagination(&page, &pageSize, nil); err != nil {
		return nil, common.CodeArgumentError, err
	}
	switch orderBy {
	case "create_time", "update_time", "title", "id":
	default:
		return nil, common.CodeArgumentError, fmt.Errorf("invalid orderby")
	}
	if utf8.RuneCountInString(canvasType) > 32 {
		return nil, common.CodeArgumentError, fmt.Errorf("invalid canvas_type")
	}
	categories, err := catalogCategories(canvasCategory)
	if err != nil {
		return nil, common.CodeArgumentError, err
	}
	// Build the set of tenant IDs the user is authorized to query.
	memberships, err := s.userTenantDAO.GetActiveByUserID(ctx, dao.DB, userID)
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("Unable to read tenant memberships.")
	}
	authorized := make(map[string]struct{}, len(memberships)+1)
	for _, membership := range memberships {
		authorized[membership.TenantID] = struct{}{}
	}
	authorized[userID] = struct{}{}

	var effectiveOwnerIDs []string
	if ownerIDs != nil {
		for _, id := range ownerIDs {
			if _, ok := authorized[id]; !ok {
				return nil, common.CodeOperatingError, fmt.Errorf("only authorized owner_ids can be queried")
			}
		}
		effectiveOwnerIDs = append([]string{}, ownerIDs...)
	} else {
		effectiveOwnerIDs = make([]string, 0, len(authorized))
		for id := range authorized {
			effectiveOwnerIDs = append(effectiveOwnerIDs, id)
		}
	}

	sort.Strings(effectiveOwnerIDs)
	canvases, total, err := s.canvasDAO.ListByTenantIDs(
		ctx, dao.DB,
		effectiveOwnerIDs,
		userID,
		page,
		pageSize,
		orderBy,
		desc,
		keywords,
		categories,
		canvasType,
		tags,
	)
	if errors.Is(err, dao.ErrCompilationGroupsUnavailable) {
		return nil, common.CodeServerError, err
	}
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("Unable to list agents.")
	}

	canvasIDs := make([]string, 0, len(canvases))
	for _, c := range canvases {
		if c.Type == "agent" {
			canvasIDs = append(canvasIDs, c.ID)
		}
	}
	releaseTimes, err := s.versionDAO.GetLatestReleaseTimes(ctx, dao.DB, canvasIDs)
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("Unable to read agent release times.")
	}
	items := make([]*AgentItem, len(canvases))
	for i, c := range canvases {
		items[i] = toAgentItem(c)
		if stamp, ok := releaseTimes[c.ID]; c.Type == "agent" && ok {
			items[i].ReleaseTime = &stamp
		}
	}
	return &ListAgentsResponse{Canvas: items, Total: total}, common.CodeSuccess, nil
}

// requireCanvasAccess binds the path canvas to an active owner and accepted TEAM membership.
// Loading authorization with the request context keeps cancellation and DB failures distinct.
func (s *AgentService) requireCanvasAccess(ctx context.Context, userID, canvasID string) (*entity.UserCanvas, common.ErrorCode, error) {
	if userID == "" {
		return nil, common.CodeAuthenticationError, fmt.Errorf("No authorization.")
	}
	if canvasID == "" {
		return nil, common.CodeArgumentError, fmt.Errorf("agent_id is required")
	}
	canvas, err := s.versionDAO.AccessibleCanvas(ctx, dao.DB, userID, canvasID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeOperatingError, fmt.Errorf("agent not found or no permission")
	}
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("Unable to read agent access.")
	}
	return canvas, common.CodeSuccess, nil
}

// ListVersions returns summaries only, including the published flag used by consumers.
func (s *AgentService) ListVersions(ctx context.Context, userID, canvasID string) ([]*dao.AgentVersionSummary, common.ErrorCode, error) {
	if _, code, err := s.requireCanvasAccess(ctx, userID, canvasID); err != nil {
		return nil, code, err
	}
	versions, err := s.versionDAO.ListByCanvasID(ctx, dao.DB, canvasID)
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("Unable to list agent versions.")
	}
	return versions, common.CodeSuccess, nil
}

// GetVersion scopes the SQL lookup by both version and its authorized path canvas.
func (s *AgentService) GetVersion(ctx context.Context, userID, canvasID, versionID string) (*entity.UserCanvasVersion, common.ErrorCode, error) {
	if versionID == "" {
		return nil, common.CodeArgumentError, fmt.Errorf("version_id is required")
	}
	if _, code, err := s.requireCanvasAccess(ctx, userID, canvasID); err != nil {
		return nil, code, err
	}
	version, err := s.versionDAO.GetByCanvasID(ctx, dao.DB, canvasID, versionID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeNotFound, fmt.Errorf("Version not found.")
	}
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("Unable to read agent version.")
	}
	version.DSL = dsl.NormalizeForCanvas(version.DSL)
	return version, common.CodeSuccess, nil
}

// AuthorizeUpload allows handlers to reject access before parsing multipart data.
func (s *AgentService) AuthorizeUpload(ctx context.Context, userID, canvasID string) (*entity.UserCanvas, common.ErrorCode, error) {
	return s.requireCanvasAccess(ctx, userID, canvasID)
}

// ListAgentSessionsRequest carries filters separately from the authenticated actor.
type ListAgentSessionsRequest struct {
	SessionID, UserID, Keywords, FromDate, ToDate, OrderBy string
	Page, PageSize                                         int
	Desc, IncludeDSL                                       bool
}

type ListAgentSessionsResponse struct {
	Sessions []map[string]any
	Total    int64
}

func parseAgentSessionDate(value string, isEnd bool) (*time.Time, error) {
	if value == "" {
		return nil, nil
	}
	var parsed time.Time
	var err error
	switch {
	case len(value) == 10:
		parsed, err = time.ParseInLocation("2006-01-02", value, time.Local)
		if err == nil && isEnd {
			parsed = parsed.AddDate(0, 0, 1).Add(-time.Nanosecond)
		}
	case strings.Contains(value, "T"):
		parsed, err = common.ParseISO8601(value)
	default:
		parsed, err = time.ParseInLocation("2006-01-02 15:04:05", value, time.Local)
	}
	if err != nil {
		return nil, fmt.Errorf("invalid session date")
	}
	// Python query dates use naive local wall times; pgx needs local components
	// when binding a timestamp-without-time-zone column.
	parsed = parsed.Local()
	return &parsed, nil
}

func decodeAgentSessionJSON(raw json.RawMessage) (any, error) {
	if len(raw) == 0 {
		return nil, nil
	}
	var value any
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	if err := decoder.Decode(&value); err != nil {
		return nil, err
	}
	return value, nil
}

// firstAgentChunkValue respects field presence, including explicit null, 0 and empty text.
func firstAgentChunkValue(chunk map[string]any, primary, fallback string) any {
	if value, ok := chunk[primary]; ok {
		return value
	}
	return chunk[fallback]
}

func normalizeAgentReferenceChunk(raw any) map[string]any {
	chunk, ok := raw.(map[string]any)
	if !ok {
		var content string
		switch value := raw.(type) {
		case string:
			if strings.TrimSpace(value) == "" {
				return nil
			}
			content = value
		case json.Number:
			// Legacy chunk IDs are strings or integers; floats and booleans are not IDs.
			integer := strings.TrimPrefix(value.String(), "-")
			if integer == "" || strings.IndexFunc(integer, func(r rune) bool { return r < '0' || r > '9' }) >= 0 {
				return nil
			}
			content = value.String()
		default:
			return nil
		}
		chunk = map[string]any{"id": raw, "content": content}
	}
	result := map[string]any{
		"id":            firstAgentChunkValue(chunk, "chunk_id", "id"),
		"content":       firstAgentChunkValue(chunk, "content_with_weight", "content"),
		"document_id":   firstAgentChunkValue(chunk, "doc_id", "document_id"),
		"document_name": firstAgentChunkValue(chunk, "docnm_kwd", "document_name"),
		"dataset_id":    firstAgentChunkValue(chunk, "kb_id", "dataset_id"),
		"image_id":      firstAgentChunkValue(chunk, "image_id", "img_id"),
		"positions":     firstAgentChunkValue(chunk, "positions", "position_int"),
	}
	for _, key := range []string{"doc_type", "doc_type_kwd"} {
		if value, ok := chunk[key]; ok {
			result[key] = value
		}
	}
	return result
}

func normalizeAgentReferenceChunks(raw any) []map[string]any {
	result := []map[string]any{}
	switch chunks := raw.(type) {
	case []any:
		indices := []int{}
		shifted := false
		for index, raw := range chunks {
			if chunk := normalizeAgentReferenceChunk(raw); chunk != nil {
				shifted = shifted || index != len(result)
				indices = append(indices, index)
				result = append(result, chunk)
			}
		}
		// Filtering malformed chunks must not renumber stored [ID:n] citations.
		// Keep contiguous legacy output unchanged; sparse lists carry every source index.
		if shifted {
			for index, chunk := range result {
				chunk["citation_id"] = strconv.Itoa(indices[index])
			}
		}
	case map[string]any:
		keys := make([]string, 0, len(chunks))
		for key := range chunks {
			keys = append(keys, key)
		}
		sort.Strings(keys)
		for _, key := range keys {
			if chunk := normalizeAgentReferenceChunk(chunks[key]); chunk != nil {
				chunk["citation_id"] = key
				result = append(result, chunk)
			}
		}
	}
	return result
}

func agentSessionReferences(raw any) ([]any, error) {
	switch refs := raw.(type) {
	case []any:
		return refs, nil
	case map[string]any:
		if _, ok := refs["chunks"]; ok {
			return []any{refs}, nil
		}
		keys := make([]string, 0, len(refs))
		positions := map[string]int{}
		for key := range refs {
			position, err := strconv.Atoi(key)
			if err != nil {
				return nil, fmt.Errorf("invalid session references")
			}
			positions[key] = position
			keys = append(keys, key)
		}
		sort.Slice(keys, func(i, j int) bool {
			if positions[keys[i]] != positions[keys[j]] {
				return positions[keys[i]] < positions[keys[j]]
			}
			return keys[i] < keys[j]
		})
		values := make([]any, 0, len(keys))
		for _, key := range keys {
			values = append(values, refs[key])
		}
		return values, nil
	}
	return nil, nil
}

func normalizeAgentSession(session *dao.AgentSession, includeDSL bool) (map[string]any, error) {
	raw, err := json.Marshal(session)
	if err != nil {
		return nil, err
	}
	decoded, err := decodeAgentSessionJSON(raw)
	if err != nil {
		return nil, err
	}
	result := decoded.(map[string]any)
	rawMessages := result["message"]
	messages := []map[string]any{}
	if rawMessages != nil {
		list, ok := rawMessages.([]any)
		if !ok {
			return nil, fmt.Errorf("invalid session messages")
		}
		for _, value := range list {
			message, ok := value.(map[string]any)
			if !ok {
				return nil, fmt.Errorf("invalid session message")
			}
			delete(message, "prompt")
			messages = append(messages, message)
		}
	}
	references := result["reference"]
	refs, err := agentSessionReferences(references)
	if err != nil {
		return nil, err
	}
	referenceIndex := 0
	for i, message := range messages {
		if i == 0 || message["role"] == "user" {
			continue
		}
		if referenceIndex >= len(refs) {
			break
		}
		ref, _ := refs[referenceIndex].(map[string]any)
		referenceIndex++
		chunks, ok := ref["chunks"]
		if !ok {
			chunks = ref["reference"]
		}
		message["reference"] = normalizeAgentReferenceChunks(chunks)
	}
	result["messages"] = messages
	result["agent_id"] = session.DialogID
	delete(result, "message")
	delete(result, "reference")
	delete(result, "dialog_id")
	if !includeDSL {
		delete(result, "dsl")
	}
	return result, nil
}

// sessionScope applies the authenticated runner constraint in SQL, including on DELETE.
// A visitor identifier supplied by an application is never the runner's identity.
func sessionScope(canvas *entity.UserCanvas, actorID string) *gorm.DB {
	if canvas.UserID == actorID {
		return dao.DB
	}
	return dao.DB.Where("user_id = ?", actorID)
}

func (s *AgentService) ListAgentSessions(ctx context.Context, actorID, agentID string, req ListAgentSessionsRequest) (*ListAgentSessionsResponse, common.ErrorCode, error) {
	if err := common.ValidatePagination(&req.Page, &req.PageSize, nil); err != nil {
		return nil, common.CodeArgumentError, err
	}
	if !dao.ValidAgentSessionOrderBy(req.OrderBy) {
		return nil, common.CodeArgumentError, fmt.Errorf("invalid orderby")
	}
	from, err := parseAgentSessionDate(req.FromDate, false)
	if err != nil {
		return nil, common.CodeArgumentError, err
	}
	to, err := parseAgentSessionDate(req.ToDate, true)
	if err != nil {
		return nil, common.CodeArgumentError, err
	}
	if from != nil && to != nil && from.After(*to) {
		return nil, common.CodeArgumentError, fmt.Errorf("invalid date range")
	}
	canvas, code, err := s.requireCanvasAccess(ctx, actorID, agentID)
	if err != nil {
		return nil, code, err
	}
	namesOnly := canvas.UserID != actorID
	total, rows, err := dao.NewChatSessionDAO().ListAgentSessions(ctx, sessionScope(canvas, actorID), dao.ListAgentSessionsParams{
		AgentID: agentID, Page: req.Page, PageSize: req.PageSize, OrderBy: req.OrderBy, Desc: req.Desc,
		SessionID: req.SessionID, UserID: req.UserID, Keywords: req.Keywords, IncludeDSL: req.IncludeDSL,
		NamesOnly: namesOnly, FromDate: from, ToDate: to,
	})
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("Unable to list agent sessions.")
	}
	items := make([]map[string]any, 0, len(rows))
	for _, row := range rows {
		if namesOnly {
			items = append(items, map[string]any{"id": row.ID, "name": row.Name})
			continue
		}
		item, err := normalizeAgentSession(row, req.IncludeDSL)
		if err != nil {
			return nil, common.CodeServerError, fmt.Errorf("Unable to read agent session.")
		}
		items = append(items, item)
	}
	return &ListAgentSessionsResponse{Sessions: items, Total: total}, common.CodeSuccess, nil
}

func (s *AgentService) GetAgentSession(ctx context.Context, actorID, agentID, sessionID string) (map[string]any, common.ErrorCode, error) {
	if sessionID == "" {
		return nil, common.CodeArgumentError, fmt.Errorf("session_id is required")
	}
	canvas, code, err := s.requireCanvasAccess(ctx, actorID, agentID)
	if err != nil {
		return nil, code, err
	}
	row, err := dao.NewAPI4ConversationDAO().GetBySessionID(ctx, sessionScope(canvas, actorID), sessionID, agentID)
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, common.CodeNotFound, fmt.Errorf("Agent session not found.")
	}
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("Unable to read agent session.")
	}
	result, err := normalizeAgentSession(row, true)
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("Unable to read agent session.")
	}
	return result, common.CodeSuccess, nil
}

func (s *AgentService) DeleteAgentSessionItem(ctx context.Context, actorID, agentID, sessionID string) (bool, common.ErrorCode, error) {
	if sessionID == "" {
		return false, common.CodeArgumentError, fmt.Errorf("session_id is required")
	}
	canvas, code, err := s.requireCanvasAccess(ctx, actorID, agentID)
	if err != nil {
		return false, code, err
	}
	rows, err := dao.NewAPI4ConversationDAO().DeleteBySessionIDAndAgentID(ctx, sessionScope(canvas, actorID), sessionID, agentID)
	if err != nil {
		return false, common.CodeServerError, fmt.Errorf("Unable to delete agent session.")
	}
	return rows > 0, common.CodeSuccess, nil
}

func (s *AgentService) LoadCanvasByID(ctx context.Context, userID, canvasID string) (*entity.UserCanvas, error) {
	row, err := s.versionDAO.LoadAccessibleCanvas(ctx, dao.DB, userID, canvasID)
	if err != nil {
		return nil, err
	}
	dec := json.NewDecoder(bytes.NewReader(row.DSL))
	dec.UseNumber()
	if err = dec.Decode(&row.UserCanvas.DSL); err != nil {
		return nil, err
	}
	return &row.UserCanvas, nil
}

// IsIngestionCanvas checks the graph as well as the caller-editable category.
// A pipeline must be dispatched by the document worker with an upload scope.
func IsIngestionCanvas(cv *entity.UserCanvas) bool {
	return cv != nil && (isIngestionCategory(cv.CanvasCategory) || hasIngestionComponents(dsl.NormalizeForRun(cv.DSL)))
}

func isIngestionCategory(category string) bool {
	return strings.EqualFold(category, "dataflow_canvas") || strings.EqualFold(category, "DataFlow")
}

func hasIngestionComponents(normalized map[string]any) bool {
	components, _ := normalized["components"].(map[string]any)
	for _, raw := range components {
		node, _ := raw.(map[string]any)
		obj, _ := node["obj"].(map[string]any)
		name, _ := obj["component_name"].(string)
		if name == "" {
			name, _ = node["name"].(string)
		}
		if _, category, _, ok := runtime.DefaultRegistry.Lookup(name); ok && category == runtime.CategoryIngestion {
			return true
		}
	}
	return false
}

// RunAgentWithWebhook preserves the triggering user's authority and the exact
// DSL whose webhook method, authentication and schema were just checked.
func (s *AgentService) RunAgentWithWebhook(ctx context.Context, userID string, cv *entity.UserCanvas, payload map[string]any) (<-chan canvas.RunEvent, error) {
	snapshot, err := json.Marshal(cv.DSL)
	if err != nil {
		return nil, err
	}
	events, _, err := s.RunAgent(ctx, userID, cv.ID, &AgentRunRequest{chatSnapshot: snapshot, webhookPayload: payload})
	if err != nil {
		return nil, err
	}
	out := make(chan canvas.RunEvent)
	go func() {
		defer close(out)
		for ev := range events {
			data, err := runtime.SafeJSONMarshal(ev.Data)
			if err != nil {
				data = []byte(`{"message":"Cannot serialize webhook event"}`)
				ev.Event = "error"
			}
			select {
			case out <- canvas.RunEvent{Type: ev.Event, Data: string(data), MessageID: ev.MessageID, TaskID: ev.TaskID, SessionID: ev.SessionID, CreatedAt: ev.CreatedAt}:
			case <-ctx.Done():
				return
			}
		}
	}()
	return out, nil
}

// ListAgentTags returns tags sorted by usage count, then by name.
func (s *AgentService) ListAgentTags(ctx context.Context, userID, category string) ([]AgentTagCount, common.ErrorCode, error) {
	if userID == "" {
		return nil, common.CodeAuthenticationError, fmt.Errorf("No authorization.")
	}
	if category != "" && category != "agent_canvas" && category != "dataflow_canvas" {
		return nil, common.CodeArgumentError, fmt.Errorf("invalid canvas_category")
	}
	counts, err := s.canvasDAO.ListTags(ctx, dao.DB, userID, category)
	if err != nil {
		return nil, common.CodeServerError, fmt.Errorf("Unable to list agent tags.")
	}
	tags := make([]AgentTagCount, 0, len(counts))
	for tag, count := range counts {
		tags = append(tags, AgentTagCount{Tag: tag, Count: count})
	}
	sort.Slice(tags, func(i, j int) bool {
		if tags[i].Count == tags[j].Count {
			return tags[i].Tag < tags[j].Tag
		}
		return tags[i].Count > tags[j].Count
	})
	return tags, common.CodeSuccess, nil
}

// GetLastPublishTime reads publication metadata for an authorized canvas.
func (s *AgentService) GetLastPublishTime(ctx context.Context, canvas *dao.AgentCanvas) (*int64, error) {
	return s.versionDAO.GetLatestReleased(ctx, dao.DB, canvas.ID)
}

// UpdateAgent saves a version for a DSL edit or an explicit release flag.
// Metadata-only changes preserve both the current publication and history.
func (s *AgentService) UpdateAgent(ctx context.Context, actorID, canvasID string, req *SaveAgentRequest) (*int64, common.ErrorCode, error) {
	draft, err := validateAgentSave(req, false)
	if err != nil {
		return nil, common.CodeArgumentError, err
	}
	var savedAt *int64
	code, err := s.mutateAgent(ctx, actorID, canvasID, func(tx *gorm.DB, row *dao.AgentCanvas) error {
		updates := map[string]any{}
		if req.Avatar != nil {
			updates["avatar"] = *req.Avatar
		}
		category := row.CanvasCategory
		if req.CanvasCategory != nil {
			category = *req.CanvasCategory
			updates["canvas_category"] = category
		}
		if req.Title != nil {
			updates["title"] = strings.TrimSpace(*req.Title)
		}
		if req.Title != nil || (category != row.CanvasCategory && row.Title != nil) {
			title := row.Title
			if req.Title != nil {
				title = req.Title
			}
			var duplicates int64
			if err := tx.Model(&entity.UserCanvas{}).Where("id <> ? AND user_id = ? AND title = ? AND canvas_category = ?", row.ID, row.UserID, strings.TrimSpace(*title), category).Count(&duplicates).Error; err != nil {
				return err
			}
			if duplicates > 0 {
				return errAgentTitleExists
			}
		}
		if req.Description != nil {
			updates["description"] = *req.Description
		}
		if req.CanvasType != nil {
			updates["canvas_type"] = *req.CanvasType
		}
		if req.Permission != nil && *req.Permission != strings.ToLower(strings.TrimSpace(row.Permission)) {
			updates["permission"] = *req.Permission
		}
		snapshot := draft
		if draft != nil {
			updates["dsl"] = draft
		} else if req.Release != nil {
			// Read the stored draft under the same owner lock as the update.
			stored, err := decodeAgentDSL(row.DSL)
			if err != nil {
				return err
			}
			snapshot = dsl.NormalizeForCanvas(stored)
			if err := validateStoredCompiler(snapshot, bool(*req.Release)); err != nil {
				return err
			}
		}
		release := req.Release != nil && bool(*req.Release)
		if snapshot != nil {
			updates["release"] = release
		}
		if len(updates) == 0 {
			savedAt = row.UpdateTime
			return nil
		}
		updatedAt, err := s.canvasDAO.UpdateFields(ctx, tx, actorID, row.ID, updates)
		if (req.Title != nil || category != row.CanvasCategory) && isAgentTitleConflict(err) {
			return errAgentTitleExists
		}
		if err != nil {
			return err
		}
		savedAt = updatedAt
		if snapshot == nil {
			return nil
		}
		title := row.Title
		if req.Title != nil {
			title = req.Title
		}
		_, err = s.saveOrReplaceVersion(ctx, tx, actorID, title, dao.SaveOrReplaceLatestVersionOptions{
			UserCanvasID: row.ID, DSL: snapshot, Release: release, ReusePublished: true,
		})
		return err
	})
	if err != nil {
		return nil, code, err
	}
	return savedAt, code, nil
}

func (s *AgentService) saveOrReplaceVersion(ctx context.Context, tx *gorm.DB, actorID string, title *string, opts dao.SaveOrReplaceLatestVersionOptions) (*entity.UserCanvasVersion, error) {
	nickname, err := s.userDAO.GetNicknameByID(ctx, tx, actorID)
	if err != nil {
		return nil, err
	}
	if strings.TrimSpace(nickname) == "" {
		nickname = actorID
	}
	name := ""
	if title != nil {
		name = *title
	}
	versionTitle := buildVersionTitle(nickname, name, time.Now())
	canonical, err := json.Marshal(opts.DSL)
	if err != nil {
		return nil, err
	}
	opts.NewID = utility.GenerateUUID()
	opts.Title = &versionTitle
	opts.KeepUnpublished = 20
	opts.SameDSL = func(stored entity.JSONMap) (bool, error) {
		// Synthesized graph positions use float64, persisted positions use
		// json.Number. Compare their JSON without rounding numeric model IDs.
		encoded, err := json.Marshal(dsl.NormalizeForCanvas(stored))
		return bytes.Equal(canonical, encoded), err
	}
	return s.versionDAO.SaveOrReplaceLatestTx(ctx, tx, opts)
}

func buildVersionTitle(userNickname, agentTitle string, ts time.Time) string {
	tenant := strings.TrimSpace(userNickname)
	if tenant == "" {
		tenant = "tenant"
	}
	title := strings.TrimSpace(agentTitle)
	if title == "" {
		title = "agent"
	}
	suffix := ts.Format("_2006-01-02 15:04:05")
	prefix := []rune(tenant + "_" + title)
	return string(prefix[:min(len(prefix), 255-len(suffix))]) + suffix
}
