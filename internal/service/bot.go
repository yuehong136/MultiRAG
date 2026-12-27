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
	"strings"

	"github.com/redis/go-redis/v9"

	"multirag/internal/agent/dsl"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity"
)

// BotService coordinates public requests with the existing chat and canvas runtimes.
type BotService struct {
	chatDAO             *dao.ChatSessionDAO
	canvasDAO           *dao.UserCanvasVersionDAO
	api4ConversationDAO *dao.API4ConversationDAO
	agentService        *AgentService
	chatSessionService  *ChatSessionService
}

// NewBotService wires a fresh BotService. agentSvc is required for
// AgentbotCompletion; chatSvc is required for ChatbotCompletion. Both are nullable in unit tests.
func NewBotService(agentSvc *AgentService, chatSvc *ChatSessionService) *BotService {
	return &BotService{
		chatDAO:             dao.NewChatSessionDAO(),
		canvasDAO:           dao.NewUserCanvasVersionDAO(),
		api4ConversationDAO: dao.NewAPI4ConversationDAO(),
		agentService:        agentSvc,
		chatSessionService:  chatSvc,
	}
}

// ChatbotInfo returns the public metadata of a chatbot dialog.
//
// Mirrors the python `bot_api.py::chatbot_info` handler. The
// authorisation check is: dialog must exist, the requester must own
// it (TenantID match), and Status must equal common.StatusDialogValid
// (the python StatusEnum.VALID.value).
func (s *BotService) ChatbotInfo(ctx context.Context, tenantID, dialogID string) (
	title, avatar, prologue, llmID string, hasTavilyKey bool, ec common.ErrorCode, err error,
) {
	dialog, err := s.chatDAO.GetBotDialog(ctx, dao.DB, tenantID, dialogID)
	if err != nil {
		return "", "", "", "", false, common.CodeDataError, errors.New("No access to this chatbot.")
	}
	if dialog == nil || dialog.TenantID != tenantID ||
		dialog.Status == nil || *dialog.Status != common.StatusDialogValid {
		return "", "", "", "", false, common.CodeDataError,
			errors.New("Authentication error: no access to this chatbot!")
	}
	pc := dialog.PromptConfig
	// Defensive lookups mirroring python's
	// dialog.prompt_config.get("prologue", "") and
	// dialog.prompt_config.get("tavily_api_key", "").strip()
	// semantics. A hard type assertion here would panic on a missing
	// or non-string prologue field — this endpoint is public over
	// persisted JSON config and the schema is not guaranteed.
	prologue = stringFromMap(pc, "prologue")
	tk := stringFromMap(pc, "tavily_api_key")
	return DerefBotString(dialog.Name), DerefBotString(dialog.Icon), prologue,
		dialog.LLMID, strings.TrimSpace(tk) != "", common.CodeSuccess, nil
}

// AgentbotInputs returns the public metadata of an agentbot canvas.
//
// Public links resolve only the owner’s canvas.
func (s *BotService) AgentbotInputs(ctx context.Context, tenantID, agentID string, release bool) (
	title, avatar, prologue, mode string, inputs map[string]any,
	ec common.ErrorCode, err error,
) {
	cv, err := s.loadCanvas(ctx, tenantID, agentID, release)
	if err != nil {
		return "", "", "", "", nil, common.CodeDataError, err
	}
	dslMap := canvasDSLMap(cv)
	// Resolve the begin component ID first, then pass that ID to
	// ExtractComponentInputForm. ExtractComponentInputForm is keyed
	// by component ID, NOT component name — passing the literal
	// "begin" would only succeed when the canvas happens to use
	// "begin" as the component ID.
	beginID, idErr := dsl.FindBeginComponentID(dslMap)
	if idErr != nil {
		// No begin component (or malformed DSL). Degrade gracefully —
		// empty prologue / mode / inputs, matching the Python
		// behaviour when Canvas.get_component_input_form returns an
		// empty dict.
		return DerefBotString(cv.Title), DerefBotString(cv.Avatar), "", "", nil, common.CodeSuccess, nil
	}
	inputs, _ = dsl.ExtractComponentInputForm(dslMap, beginID)
	prologue, _ = dsl.ExtractPrologue(dslMap)
	mode, _ = dsl.ExtractMode(dslMap)
	return DerefBotString(cv.Title), DerefBotString(cv.Avatar), prologue, mode, inputs, common.CodeSuccess, nil
}

// AgentbotCompletion checks visibility before dispatching a resumable canvas run.
func (s *BotService) AgentbotCompletion(ctx context.Context, tenantID, agentID string, req AgentbotCompletionRequest) (<-chan AgentRunEvent, common.ErrorCode, error) {
	if s.agentService == nil {
		return nil, common.CodeServerError, errors.New("Agent unavailable.")
	}
	if _, err := s.loadCanvas(ctx, tenantID, agentID, false); err != nil {
		return nil, common.CodeDataError, err
	}
	if req.Question == "" {
		req.Question = req.Query
	}
	// A caller cannot supply an arbitrary session ID to start a new run.
	events, code, err := s.agentService.RunAgentChat(ctx, tenantID, agentID, AgentChatRunRequest{Buffered: !req.Stream, AudioOutput: req.AudioOutput, shared: req.Shared, SessionID: req.SessionID, Query: req.Question, Inputs: req.UserInput, Files: req.Files, Release: &req.Release, RequireExistingSession: req.SessionID != ""})
	if err != nil {
		return nil, code, errors.New("Agent request failed.")
	}
	return events, common.CodeSuccess, nil
}

// AgentbotCompletionRequest is the request body for
// /api/v1/agentbots/<agent_id>/completions. We intentionally accept
// the same fields the production /agents/chat/completions handler
// accepts; the URL-bound agent_id is the authoritative canvas id
// (matches python bot_api.py:159).
type AgentbotCompletionRequest struct {
	AudioOutput AgentAudioOutput `json:"audio_output"`
	Shared      bool             `json:"-"`
	SessionID   string           `json:"session_id"`
	UserID      string           `json:"user_id"`
	Stream      bool             `json:"stream"`
	// UserInput is the dict-shaped root input the canvas run expects
	// (mirrors the python "question"/"files"/"inputs" trio collapsed
	// into one map).
	UserInput   map[string]any   `json:"inputs"`
	Question    string           `json:"question"`
	Files       []map[string]any `json:"files"`
	AgentID     string           `json:"agent_id"`
	Query       string           `json:"query"`
	Release     bool             `json:"release"`
	ReturnTrace bool             `json:"return_trace"`
}

// ChatbotCompletionRequest is the request body for
// /api/v1/chatbots/<dialog_id>/completions. The handler normalizes legacy
// boolean switches and numeric research depths before calling the service.
type ChatbotCompletionRequest struct {
	SessionID string         `json:"session_id"`
	Question  string         `json:"question"`
	Stream    bool           `json:"stream"`
	Inputs    map[string]any `json:"inputs"`
	Quote     bool           `json:"quote"`
	Internet  *bool          `json:"-"`
	Reasoning any            `json:"-"`
	DocIDs    *string        `json:"doc_ids"`
}

// Public beta links never inherit a team member’s access to another tenant’s canvas.
func (s *BotService) loadCanvas(ctx context.Context, tenantID, agentID string, release bool) (*entity.UserCanvas, error) {
	denied := errors.New("Agent not found or no permission.")
	if agentID == "" || tenantID == "" {
		return nil, denied
	}
	row, err := s.canvasDAO.LoadAccessibleCanvas(ctx, dao.DB, tenantID, agentID)
	if err != nil || row == nil || row.UserID != tenantID {
		return nil, denied
	}
	cv := &row.UserCanvas
	if json.Unmarshal(row.DSL, &cv.DSL) != nil {
		return nil, denied
	}
	if release {
		var version entity.UserCanvasVersion
		if err := dao.DB.WithContext(ctx).Where("user_canvas_id=? AND release=?", agentID, true).Order("update_time DESC,id DESC").Take(&version).Error; err != nil {
			return nil, denied
		}
		cv.DSL = version.DSL
	}
	return cv, nil
}

// canvasDSLMap projects a UserCanvas.DSL JSONMap into a
// map[string]any. Returns an empty map (not nil) on miss so
// downstream dsl helpers can still scan it.
func canvasDSLMap(cv *entity.UserCanvas) map[string]any {
	if cv == nil {
		return map[string]any{}
	}
	// cv.DSL is entity.JSONMap (alias for map[string]interface{}).
	// We must return a fresh map[string]any because the dsl
	// helpers expect that concrete type.
	return map[string]any(cv.DSL)
}

func DerefBotString(s *string) string {
	if s == nil {
		return ""
	}
	return *s
}

// stringFromMap returns m[key] as a string. Returns "" if the key is
// absent or the value is not a string. Used for defensive reads
// over JSONMap-shaped fields (dialog.prompt_config) where a hard
// type assertion would panic.
func stringFromMap(m entity.JSONMap, key string) string {
	if m == nil {
		return ""
	}
	v, ok := m[key]
	if !ok || v == nil {
		return ""
	}
	if s, ok := v.(string); ok {
		return s
	}
	return ""
}

// GetUserByBotToken enforces the optional object binding before identity lookup.
// Unbound legacy account beta tokens still require the target's live ACL.
func (s *UserService) GetUserByBotToken(ctx context.Context, authorization, dialogID, agentID string) (*entity.User, common.ErrorCode, error) {
	denied := errors.New("Invalid bot credential.")
	parts := strings.Fields(authorization)
	if len(parts) != 2 || !strings.EqualFold(parts[0], "Bearer") || strings.HasPrefix(parts[1], "sbd_") || strings.Contains(parts[1], ",") || dialogID != "" && agentID != "" {
		return nil, common.CodeUnauthorized, denied
	}
	tokens, err := dao.NewAPITokenDAO().GetByBeta(ctx, dao.DB, parts[1])
	if err != nil || len(tokens) != 1 {
		return nil, common.CodeUnauthorized, denied
	}
	row := tokens[0]
	bound, source := DerefBotString(row.DialogID), DerefBotString(row.Source)
	if row.Beta == nil || *row.Beta != parts[1] || row.TenantID == "" || bound != "" && bound != dialogID && bound != agentID {
		return nil, common.CodeUnauthorized, denied
	}
	switch source {
	case "", "none":
	case "agent":
		if agentID == "" {
			return nil, common.CodeUnauthorized, denied
		}
	case "dialog":
		if dialogID == "" {
			return nil, common.CodeUnauthorized, denied
		}
	default:
		return nil, common.CodeUnauthorized, denied
	}
	if _, err := dao.NewTenantDAO().GetByID(ctx, dao.DB, row.TenantID); err != nil {
		return nil, common.CodeUnauthorized, denied
	}
	if dialogID == "" && agentID == "" {
		var owners int64
		if err := dao.DB.WithContext(ctx).Model(&entity.UserTenant{}).Where("tenant_id=? AND user_id=? AND status='1' AND role='owner'", row.TenantID, row.TenantID).Count(&owners).Error; err != nil || owners != 1 {
			return nil, common.CodeUnauthorized, denied
		}
	}
	user, err := s.userDAO.GetByTenantID(ctx, dao.DB, row.TenantID)
	if err != nil || !activeUser(user) || user.AccessToken == nil || *user.AccessToken == "" {
		return nil, common.CodeUnauthorized, denied
	}
	return user, common.CodeSuccess, nil
}

type sharedReaderKey struct{}

// WithSharedReader confines a public document read to the issuing tenant.
func WithSharedReader(ctx context.Context, tenantID string) context.Context {
	return context.WithValue(ctx, sharedReaderKey{}, tenantID)
}

func SharedReaderTenant(ctx context.Context) string {
	tenantID, _ := ctx.Value(sharedReaderKey{}).(string)
	return tenantID
}

// GetAgentbotLogs reads only the server-created mapping used by Canvas.tool_use_callback.
// Do not expose raw arguments, results, task IDs or other step fields to a visitor.
func (s *BotService) GetAgentbotLogs(ctx context.Context, tenantID, agentID, messageID string) (any, common.ErrorCode, error) {
	if !agentRunIDPattern.MatchString(messageID) {
		return nil, common.CodeArgumentError, errors.New("Invalid message ID.")
	}
	if _, err := s.loadCanvas(ctx, tenantID, agentID, false); err != nil {
		return nil, common.CodeDataError, err
	}
	unavailable := errors.New("Agent log storage is unavailable.")
	client, err := agentRedisClient()
	if err != nil {
		return nil, common.CodeServerError, unavailable
	}
	index, err := client.Get(ctx, "agent-log-task:"+agentID+":"+messageID).Bytes()
	if errors.Is(err, redis.Nil) {
		return map[string]any{}, common.CodeSuccess, nil
	}
	var task string
	if err != nil || json.Unmarshal(index, &task) != nil || !agentRunIDPattern.MatchString(task) {
		return nil, common.CodeServerError, unavailable
	}
	raw, err := client.Get(ctx, task+"-"+messageID+"-logs").Bytes()
	if errors.Is(err, redis.Nil) {
		return map[string]any{}, common.CodeSuccess, nil
	}
	var timeline []struct {
		ComponentID string `json:"component_id"`
		Trace       []struct {
			Path     string   `json:"path"`
			ToolName string   `json:"tool_name"`
			Elapsed  *float64 `json:"elapsed_time"`
		} `json:"trace"`
	}
	if err != nil || json.Unmarshal(raw, &timeline) != nil || timeline == nil {
		return nil, common.CodeServerError, unavailable
	}
	for _, step := range timeline {
		if step.ComponentID == "" || step.Trace == nil {
			return nil, common.CodeServerError, unavailable
		}
	}
	if len(timeline) == 0 {
		return map[string]any{}, common.CodeSuccess, nil
	}
	return timeline, common.CodeSuccess, nil
}
