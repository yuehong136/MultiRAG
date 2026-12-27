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
	"context"
	"encoding/json"
	"strings"

	"github.com/gin-gonic/gin"
	"multirag/internal/common"
	"multirag/internal/service"
)

// BotHandler is the handler for the public chatbot/agentbot
// endpoints mounted on /api/v1/chatbots/* and /api/v1/agentbots/*.
// The two route groups share BetaAuthMiddleware (set up at
// registration time via g.Use(mw)) and share the same handler
// struct because they are wired to the same BotService.
type BotHandler struct {
	botService botService
}

// botService is the subset of BotService used by these handlers. It
// is interface-typed so the test suite can inject a stub.
type botService interface {
	GetAgentbotLogs(context.Context, string, string, string) (any, common.ErrorCode, error)
	ChatbotInfo(ctx context.Context, tenantID, dialogID string) (
		title, avatar, prologue, llmID string, hasTavilyKey bool, ec common.ErrorCode, err error)
	AgentbotInputs(ctx context.Context, tenantID, agentID string, release bool) (
		title, avatar, prologue, mode string, inputs map[string]any,
		ec common.ErrorCode, err error)
	AgentbotCompletion(ctx context.Context, tenantID, agentID string, req service.AgentbotCompletionRequest) (
		<-chan service.AgentRunEvent, common.ErrorCode, error)
	ChatbotCompletion(ctx context.Context, tenantID, dialogID string, req service.ChatbotCompletionRequest, send func(service.ChatbotSSEFrame) error) (
		service.ChatbotSSEFrame, common.ErrorCode, error)
}

// NewBotHandler wires a BotHandler with the production BotService.
func NewBotHandler(svc *service.BotService) *BotHandler {
	return &BotHandler{botService: svc}
}

// ChatbotInfo GET /api/v1/chatbots/<dialog_id>/info
//
// Mirrors python bot_api.py:126-154. Returns the public metadata of
// a chatbot dialog (title, avatar, prologue, tavily key flag, llm_id).
func (h *BotHandler) ChatbotInfo(c *gin.Context) {
	user, code, msg := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, msg)
		return
	}
	dialogID := c.Param("dialog_id")
	if dialogID == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "`dialog_id` is required.")
		return
	}
	title, avatar, prologue, llmID, hasTavily, ec, err := h.botService.ChatbotInfo(
		c.Request.Context(), user.ID, dialogID)
	if err != nil {
		common.ResponseWithCodeData(c, ec, nil, err.Error())
		return
	}
	common.SuccessWithData(c, gin.H{
		"title":          title,
		"avatar":         avatar,
		"prologue":       prologue,
		"has_tavily_key": hasTavily,
		"llm_id":         llmID,
	}, "success")
}

// AgentbotInputs GET /api/v1/agentbots/<agent_id>/inputs
//
// Mirrors python bot_api.py:239-250. Returns the public metadata of
// an agentbot canvas (title, avatar, inputs, prologue, mode).
func (h *BotHandler) AgentbotInputs(c *gin.Context) {
	user, code, msg := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, msg)
		return
	}
	agentID := c.Param("agent_id")
	if agentID == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "`agent_id` is required.")
		return
	}
	release, ok := botRelease(c)
	if !ok {
		return
	}
	title, avatar, prologue, mode, inputs, ec, err := h.botService.AgentbotInputs(
		c.Request.Context(), user.ID, agentID, release)
	if err != nil {
		common.ResponseWithCodeData(c, ec, nil, err.Error())
		return
	}
	common.SuccessWithData(c, gin.H{
		"title":    title,
		"avatar":   avatar,
		"inputs":   inputs,
		"prologue": prologue,
		"mode":     mode,
	}, "success")
}

// AgentbotCompletion POST /api/v1/agentbots/<agent_id>/completions
//
// Mirrors python bot_api.py:157 (canvas_service.completion wrapper).
// Streams SSE frames in the Python envelope shape. The URL-bound
// agent_id is authoritative — the body must NOT override it.
//
// Emit a success marker only after the durable workflow completion event.
func (h *BotHandler) AgentbotCompletion(c *gin.Context) {
	user, code, msg := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, msg)
		return
	}
	agentID := c.Param("agent_id")
	if agentID == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "`agent_id` is required.")
		return
	}
	release, ok := botRelease(c)
	if !ok {
		return
	}
	body := service.AgentbotCompletionRequest{Stream: true, Release: release}
	// ContentLength != 0 (not > 0) so chunked requests carrying a
	// valid JSON body with ContentLength == -1 still bind. The old
	// `> 0` guard silently dropped those payloads and the canvas
	// then ran with empty inputs.
	if c.Request.ContentLength != 0 {
		if err := bindObjectJSONNullable(c, &body, map[string]bool{"session_id": true, "question": true, "inputs": true, "internet": true, "files": true}); err != nil {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid request: "+err.Error())
			return
		}
	}
	body.UserInput = agentFormInputs(body.UserInput)
	body.Shared = c.GetBool("bot_beta")
	ctx, cancel := context.WithCancel(c.Request.Context())
	defer cancel()
	events, ec, err := h.botService.AgentbotCompletion(ctx, user.ID, agentID, body)
	if err != nil {
		common.ResponseWithCodeData(c, ec, nil, err.Error())
		return
	}
	if body.Stream {
		c.Header("Content-Type", "text/event-stream")
		c.Header("X-Accel-Buffering", "no")
	}
	var answer strings.Builder

	for ev := range events {
		if ctx.Err() != nil {
			return
		}
		switch ev.Event {
		case "workflow_started", "node_started", "node_finished", "tool_call", "tool_result", "message_end":
			if body.Stream {
				ev.Data = agentbotProgress(ev)
				if service.WriteChatbotRunEvent(c.Writer, ev) != nil {
					return
				}
			}
		case "message":
			content, _ := ev.Data["content"].(string)
			if !body.Stream {
				answer.WriteString(service.AgentMessageText(ev.Data))
				continue
			}

			// Only the message and its reasoning boundaries are public. In
			// particular, do not copy raw workflow inputs or tool metadata.
			public := map[string]any{"content": content}
			for _, key := range []string{"start_to_think", "end_to_think"} {
				if ev.Data[key] == true {
					public[key] = true
				}
			}
			ev.Data = public
			if service.WriteChatbotRunEvent(c.Writer, ev) != nil {
				return
			}
		case "workflow_finished", "done":
			if body.Stream {
				ev.Data = agentbotProgress(ev)
				if ev.Event != "done" && service.WriteChatbotRunEvent(c.Writer, ev) != nil {
					return
				}
				_ = service.WriteChatbotRunEvent(c.Writer, service.AgentRunEvent{Event: "done"})
			} else {
				common.SuccessWithData(c, gin.H{"answer": answer.String(), "session_id": ev.SessionID, "reference": gin.H{}}, "success")
			}
			return
		case "waiting_for_user", "user_inputs":
			if body.Stream {
				ev.Event = "user_inputs"
				ev.Data = agentInputEventData(ev)
				if service.WriteChatbotRunEvent(c.Writer, ev) != nil {
					return
				}
				_ = service.WriteChatbotRunEvent(c.Writer, service.AgentRunEvent{Event: "done"})
			} else {
				form := agentInputEventData(ev)
				form["content"] = answer.String()
				data := gin.H{"session_id": ev.SessionID, "event": "user_inputs", "message_id": ev.MessageID, "waiting_for_user": agentWaitingForUser(ev), "data": form}
				common.SuccessWithData(c, data, "success")
			}
			return
		case "error", "cancelled":
			agentbotCompletionError(c, body.Stream, ev)
			return
		}
	}
	agentbotCompletionError(c, body.Stream, service.AgentRunEvent{Event: "error"})
}

// agentbotProgress projects public status without changing the builder's
// event. In particular, a node's raw inputs, thoughts and provider errors
// must never travel with its timing or its structured result.
func agentbotProgress(event service.AgentRunEvent) map[string]any {
	data := map[string]any{}
	copyFields := func(keys ...string) {
		for _, key := range keys {
			if value, ok := event.Data[key]; ok {
				data[key] = value
			}
		}
	}
	switch event.Event {
	case "workflow_started", "workflow_finished":
		copyFields("created_at", "elapsed_time")
	case "node_started", "node_finished":
		copyFields("component_id", "component_name", "component_type", "created_at", "elapsed_time", "status")
		if event.Event == "node_finished" {
			outputs, _ := event.Data["outputs"].(map[string]any)
			if value, ok := outputs["structured"]; ok {
				data["outputs"] = map[string]any{"structured": value}
			}
		}
	case "tool_call", "tool_result":
		copyFields("call_id", "component_id", "tool", "tool_type", "status", "duration_ms", "error_code")
	case "message_end":
		copyFields("component_id", "reference")
	}
	return data
}

func agentbotCompletionError(c *gin.Context, stream bool, event service.AgentRunEvent) {
	if stream {
		_ = service.WriteChatbotRunEvent(c.Writer, event)
		return
	}
	common.ResponseWithCodeData(c, common.CodeServerError, nil, "Completion failed.")
}

// ChatbotCompletion POST /api/v1/chatbots/<dialog_id>/completions
//
// Mirrors python bot_api.py:55 (async_iframe_completion). Streams
// SSE frames in the Python envelope shape. The streaming helper
// lives in service/bot_completion.go.
func (h *BotHandler) ChatbotCompletion(c *gin.Context) {
	user, code, msg := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, msg)
		return
	}
	dialogID := c.Param("dialog_id")
	if dialogID == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "`dialog_id` is required.")
		return
	}
	var body struct {
		service.ChatbotCompletionRequest
		Internet  json.RawMessage `json:"internet"`
		Reasoning json.RawMessage `json:"reasoning"`
	}
	body.Stream = true
	if c.Request.ContentLength != 0 {
		nullable := map[string]bool{"session_id": true, "question": true, "inputs": true, "internet": true, "reasoning": true, "doc_ids": true, "quote": true}
		if err := bindObjectJSONNullable(c, &body, nullable); err != nil {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid completion request")
			return
		}
	}
	req := body.ChatbotCompletionRequest
	options, err := (&ChatCompletionsRequest{Reasoning: body.Reasoning}).retrievalConfig()
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
		return
	}
	req.Reasoning = options["reasoning"]
	switch string(body.Internet) {
	case "", "null":
	case "true", "1", "false", "0":
		enabled := string(body.Internet) == "true" || string(body.Internet) == "1"
		req.Internet = &enabled
	default:
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "internet must be a boolean or 0 or 1")
		return
	}
	ctx, cancel := context.WithCancel(c.Request.Context())
	defer cancel()
	c.Header("Cache-Control", "no-store")
	write := func(frame service.ChatbotSSEFrame) error {
		if !c.Writer.Written() {
			c.Header("Content-Type", "text/event-stream")
			c.Header("Connection", "keep-alive")
		}
		if err := service.WriteChatbotFrame(c.Writer, frame); err != nil {
			cancel()
			return err
		}
		return nil
	}
	result, ec, err := h.botService.ChatbotCompletion(ctx, user.ID, dialogID, req, write)
	if ctx.Err() != nil {
		return
	}
	if err != nil {
		if ec != common.CodeServerError && !c.Writer.Written() {
			common.ResponseWithCodeData(c, ec, nil, err.Error())
		} else if body.Stream {
			_ = write(service.ChatbotSSEFrame{Err: err})
		} else {
			common.ResponseWithCodeData(c, common.CodeServerError, nil, "Completion failed.")
		}
		return
	}
	if !body.Stream {
		common.SuccessWithData(c, result.Payload(), "success")
		return
	}
	if write(result) == nil {
		_ = service.WriteDoneFrame(c.Writer)
	}
}

func botRelease(c *gin.Context) (bool, bool) {
	values, ok := c.GetQueryArray("release")
	if !ok {
		return false, true
	}
	if len(values) == 1 {
		switch strings.ToLower(strings.TrimSpace(values[0])) {
		case "true":
			return true, true
		case "false":
			return false, true
		}
	}
	common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "release must be true or false")
	return false, false
}

func (h *BotHandler) GetAgentbotLogs(c *gin.Context) {
	c.Header("Cache-Control", "no-store")
	user, code, _ := GetUser(c)
	if code != common.CodeSuccess || user == nil || !c.GetBool("bot_beta") {
		common.ResponseWithCodeData(c, common.CodeUnauthorized, nil, "Invalid share credentials")
		return
	}
	for _, key := range []string{"agent_id", "message_id"} {
		if strings.TrimSpace(c.Param(key)) == "" {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, key+" is required")
			return
		}
	}
	data, code, err := h.botService.GetAgentbotLogs(c.Request.Context(), user.ID, c.Param("agent_id"), c.Param("message_id"))
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.SuccessWithData(c, data, "success")
}
