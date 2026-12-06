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
	"errors"

	"net/http"
	"strings"
	"time"

	"github.com/gin-gonic/gin"

	"multirag/internal/common"

	"multirag/internal/service"
	"multirag/internal/tokenizer"
)

// openAICompatUsage mirrors the usage object emitted by the Python
// completion_openai implementation. Agent runs can contain multiple LLM
// calls, so completion tokens are accumulated from the message deltas rather
// than inferred from the number of RunEvent frames.
type openAICompatUsage struct {
	PromptTokens            int                                `json:"prompt_tokens"`
	CompletionTokens        int                                `json:"completion_tokens"`
	TotalTokens             int                                `json:"total_tokens"`
	CompletionTokensDetails openAICompatCompletionTokenDetails `json:"completion_tokens_details"`
}

type openAICompatCompletionTokenDetails struct {
	ReasoningTokens          int `json:"reasoning_tokens"`
	AcceptedPredictionTokens int `json:"accepted_prediction_tokens"`
	RejectedPredictionTokens int `json:"rejected_prediction_tokens"`
}

type openAICompatStreamDelta struct {
	Content        any    `json:"content"`
	Role           string `json:"role"`
	FunctionCall   any    `json:"function_call"`
	ToolCalls      any    `json:"tool_calls"`
	Reference      any    `json:"reference,omitempty"`
	Error          any    `json:"error,omitempty"`
	Cancelled      any    `json:"cancelled,omitempty"`
	WaitingForUser any    `json:"waiting_for_user,omitempty"`
}

type openAICompatStreamChoice struct {
	Delta        openAICompatStreamDelta `json:"delta"`
	FinishReason any                     `json:"finish_reason"`
	Index        int                     `json:"index"`
	Logprobs     any                     `json:"logprobs"`
}

type openAICompatStreamChunk struct {
	ID                string                     `json:"id"`
	Object            string                     `json:"object"`
	Created           int64                      `json:"created"`
	Model             string                     `json:"model"`
	SystemFingerprint string                     `json:"system_fingerprint"`
	Usage             *openAICompatUsage         `json:"usage"`
	Choices           []openAICompatStreamChoice `json:"choices"`
}

type openAICompatMessage struct {
	Role      string `json:"role"`
	Content   string `json:"content"`
	Reference any    `json:"reference,omitempty"`
}

type openAICompatCompletionChoice struct {
	Message      openAICompatMessage `json:"message"`
	Logprobs     any                 `json:"logprobs"`
	FinishReason string              `json:"finish_reason"`
	Index        int                 `json:"index"`
}

type openAICompatCompletion struct {
	ID      string                         `json:"id"`
	Object  string                         `json:"object"`
	Created int64                          `json:"created"`
	Model   string                         `json:"model"`
	Param   any                            `json:"param"`
	Usage   openAICompatUsage              `json:"usage"`
	Choices []openAICompatCompletionChoice `json:"choices"`
}

// handleOpenAICompat adapts the Agent RunEvent stream to the direct OpenAI
// chat-completion wire format. It deliberately does not use the normal
// RAGFlow response helpers because those add the {code,data,message} REST
// envelope and are not accepted by OpenAI-compatible clients.
func (h *AgentHandler) handleOpenAICompat(c *gin.Context, ctx context.Context, actorID, agentID string, run service.AgentChatRunRequest, stream bool) {
	events, code, err := h.agentService.RunAgentChat(ctx, actorID, agentID, run)
	if err != nil {
		message := err.Error()
		if code == common.CodeServerError {
			message = "Agent execution failed."
		}
		if code == common.CodeNotImplemented {
			message = "Agent execution capability is unavailable."
		}
		writeOpenAICompatError(c, code, message)
		return
	}
	promptTokens := tokenizer.NumTokensFromString(run.Query)
	if stream {
		h.streamOpenAICompat(c, events, run.SessionID, agentID, promptTokens)
		return
	}
	response, code, message := collectOpenAICompatCompletion(events, run.SessionID, agentID, promptTokens)
	if code != common.CodeSuccess {
		writeOpenAICompatError(c, code, message)
		return
	}
	c.JSON(http.StatusOK, response)
}
func (h *AgentHandler) streamOpenAICompat(
	c *gin.Context,
	events <-chan service.AgentRunEvent,
	completionID, model string,
	promptTokens int,
) {
	c.Header("Content-Type", "text/event-stream; charset=utf-8")
	c.Header("Cache-Control", "no-cache")
	c.Header("Connection", "keep-alive")

	completionTokens := 0
	finished := false
	for ev := range events {
		switch ev.Event {
		case "workflow_finished":
			finished = true
			continue
		case "error":
			message := agentRunEventMessage(ev, "Agent run failed.")
			chunk := newOpenAICompatStreamChunk(completionID, model, "**ERROR**: "+message, "error")
			chunk.Choices[0].Delta.Error = map[string]string{
				"message": message,
				"type":    "server_error",
			}
			chunk.Usage = openAICompatUsageForCompletion(promptTokens, completionTokens)
			_ = writeOpenAICompatSSE(c, chunk)
			return
		case "waiting_for_user":
			chunk := newOpenAICompatStreamChunk(completionID, model, nil, "waiting_for_user")
			chunk.Choices[0].Delta.WaitingForUser = agentWaitingForUser(ev)
			chunk.Usage = openAICompatUsageForCompletion(promptTokens, completionTokens)
			_ = writeOpenAICompatSSE(c, chunk)
			return
		case "cancelled":
			message := agentRunEventMessage(ev, "Agent run was cancelled.")
			chunk := newOpenAICompatStreamChunk(completionID, model, nil, "cancelled")
			chunk.Choices[0].Delta.Cancelled = map[string]string{"message": message}
			chunk.Usage = openAICompatUsageForCompletion(promptTokens, completionTokens)
			_ = writeOpenAICompatSSE(c, chunk)
			return
		}

		if ev.Event != "message" && ev.Event != "message_end" {
			continue
		}

		content := ""
		if ev.Event == "message" {
			content, _ = ev.Data["content"].(string)
		}
		reference := ev.Data["reference"]
		completionTokens += tokenizer.NumTokensFromString(content)

		chunk := newOpenAICompatStreamChunk(completionID, model, content, nil)
		if reference != nil {
			chunk.Choices[0].Delta.Reference = reference
		}
		if err := writeOpenAICompatSSE(c, chunk); err != nil {
			return
		}
	}

	if !finished || c.Request.Context().Err() != nil {
		return
	}
	finalChunk := newOpenAICompatStreamChunk(completionID, model, nil, "stop")
	finalChunk.Usage = &openAICompatUsage{
		PromptTokens:     promptTokens,
		CompletionTokens: completionTokens,
		TotalTokens:      promptTokens + completionTokens,
	}
	if err := writeOpenAICompatSSE(c, finalChunk); err != nil {
		return
	}
	_, _ = c.Writer.Write([]byte("data: [DONE]\n\n"))
	if flusher, ok := c.Writer.(http.Flusher); ok {
		flusher.Flush()
	}
}

func collectOpenAICompatCompletion(
	events <-chan service.AgentRunEvent,
	completionID, model string,
	promptTokens int,
) (openAICompatCompletion, common.ErrorCode, string) {
	content := ""
	completionTokens := 0
	var reference any
	finished := false
	for ev := range events {
		if ev.Event == "workflow_finished" {
			finished = true
			continue
		}
		if ev.Event == "error" {
			return openAICompatCompletion{}, common.CodeServerError, agentRunEventMessage(ev, "Agent run failed.")
		}
		if ev.Event == "waiting_for_user" {
			return openAICompatCompletion{}, common.CodeConflict, agentWaitingForUserMessage(ev)
		}
		if ev.Event == "cancelled" {
			return openAICompatCompletion{}, common.CodeConflict, agentRunEventMessage(ev, "Agent run was cancelled.")
		}
		if ev.Event != "message" && ev.Event != "message_end" {
			continue
		}

		data := ev.Data
		if ev.Event == "message" {
			if value, ok := data["content"].(string); ok {
				content += value
			}
		}
		if value := data["reference"]; value != nil {
			reference = value
		}
	}
	if !finished {
		return openAICompatCompletion{}, common.CodeServerError, "Agent run ended before completion."
	}
	completionTokens = tokenizer.NumTokensFromString(content)

	message := openAICompatMessage{Role: "assistant", Content: content}
	if reference != nil {
		message.Reference = reference
	}
	return openAICompatCompletion{
		ID:      completionID,
		Object:  "chat.completion",
		Created: time.Now().Unix(),
		Model:   model,
		Param:   nil,
		Usage: openAICompatUsage{
			PromptTokens:     promptTokens,
			CompletionTokens: completionTokens,
			TotalTokens:      promptTokens + completionTokens,
		},
		Choices: []openAICompatCompletionChoice{{
			Message:      message,
			Logprobs:     nil,
			FinishReason: "stop",
			Index:        0,
		}},
	}, common.CodeSuccess, ""
}

func newOpenAICompatStreamChunk(
	completionID, model string, content any, finishReason any,
) openAICompatStreamChunk {
	return openAICompatStreamChunk{
		ID:                completionID,
		Object:            "chat.completion.chunk",
		Created:           time.Now().Unix(),
		Model:             model,
		SystemFingerprint: "",
		Usage:             nil,
		Choices: []openAICompatStreamChoice{{
			Delta: openAICompatStreamDelta{
				Content:      content,
				Role:         "assistant",
				FunctionCall: nil,
				ToolCalls:    nil,
			},
			FinishReason: finishReason,
			Index:        0,
			Logprobs:     nil,
		}},
	}
}

func openAICompatUsageForCompletion(promptTokens, completionTokens int) *openAICompatUsage {
	return &openAICompatUsage{
		PromptTokens:     promptTokens,
		CompletionTokens: completionTokens,
		TotalTokens:      promptTokens + completionTokens,
	}
}

func writeOpenAICompatSSE(c *gin.Context, payload any) error {
	controller := http.NewResponseController(c.Writer)
	if err := controller.SetWriteDeadline(time.Now().Add(10 * time.Second)); err != nil && !errors.Is(err, http.ErrNotSupported) {
		return err
	}
	data, err := json.Marshal(payload)
	if err != nil {
		return err
	}
	if _, err := c.Writer.Write([]byte("data: ")); err != nil {
		return err
	}
	if _, err := c.Writer.Write(data); err != nil {
		return err
	}
	if _, err := c.Writer.Write([]byte("\n\n")); err != nil {
		return err
	}
	if flusher, ok := c.Writer.(http.Flusher); ok {
		flusher.Flush()
	}
	return nil
}

func writeOpenAICompatError(c *gin.Context, code common.ErrorCode, message string) {
	status, errorType := openAICompatErrorResponse(code)
	c.JSON(status, gin.H{
		"error": gin.H{
			"message": message,
			"type":    errorType,
		},
	})
}

func openAICompatErrorResponse(code common.ErrorCode) (int, string) {
	switch code {
	case common.CodeArgumentError, common.CodeDataError, common.CodeBadRequest, common.CodeParamError:
		return http.StatusBadRequest, "invalid_request_error"
	case common.CodeUnauthorized, common.CodeAuthenticationError:
		return http.StatusUnauthorized, "authentication_error"
	case common.CodeOperatingError, common.CodeForbidden, common.CodePermissionError:
		return http.StatusForbidden, "permission_error"
	case common.CodeNotFound:
		return http.StatusNotFound, "not_found_error"
	case common.CodeNotImplemented:
		return http.StatusNotImplemented, "invalid_request_error"
	case common.CodeConflict:
		return http.StatusConflict, "invalid_request_error"
	default:
		return http.StatusInternalServerError, "server_error"
	}
}

func agentRunEventMessage(ev service.AgentRunEvent, fallback string) string {
	if ev.Data["kind"] == "internal" {
		return "Agent execution failed."
	}
	if message, ok := ev.Data["message"].(string); ok && strings.TrimSpace(message) != "" {
		return message
	}
	return fallback
}

type agentWaitingEvent struct {
	CpnID  string         `json:"cpn_id"`
	Tips   string         `json:"tips,omitempty"`
	Inputs map[string]any `json:"inputs,omitempty"`
}

func agentWaitingForUser(ev service.AgentRunEvent) agentWaitingEvent {
	spec, _ := ev.Data["input_spec"].(map[string]any)
	var waiting agentWaitingEvent
	waiting.CpnID, _ = spec["component_id"].(string)
	waiting.Tips, _ = spec["tips"].(string)
	waiting.Inputs, _ = spec["inputs"].(map[string]any)
	return waiting
}

func agentWaitingForUserMessage(ev service.AgentRunEvent) string {
	waiting := agentWaitingForUser(ev)
	message := "Agent is waiting for user input."
	if waiting.CpnID != "" {
		message += " cpn_id: " + waiting.CpnID
	}
	if waiting.Tips != "" {
		message += " " + waiting.Tips
	}
	return message
}
