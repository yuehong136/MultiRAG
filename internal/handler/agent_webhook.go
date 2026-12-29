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
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
	"gorm.io/gorm"

	"multirag/internal/agent/canvas"
	"multirag/internal/common"
	rediscli "multirag/internal/engine/redis"
	"multirag/internal/entity"
	"multirag/internal/service"
)

// canvasLoader is the subset of service.AgentService the webhook handler
// needs. Defined as an interface so handler tests can inject a fake
// without standing up the full AgentService (DB DAOs, eino runner, etc).
//
// LoadCanvasByID returns the raw DAO/service error so the WEBHOOK
// handler can fold it into its own 102 envelope. We deliberately do NOT
// route through handler.mapAgentError here because that helper maps
// ErrUserCanvasNotFound to 103 "Make sure you have permission..." which
// is the chat/run contract — wrong for the webhook path.
type canvasLoader interface {
	LoadCanvasByID(ctx context.Context, userID, canvasID string) (*entity.UserCanvas, error)
	RunAgentWithWebhook(ctx context.Context, userID string, cv *entity.UserCanvas, payload map[string]any) (<-chan canvas.RunEvent, error)
}

func (h *AgentHandler) Webhook(c *gin.Context) {
	user, code, msg := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, msg)
		return
	}

	canvasID := c.Param("agent_id")
	if h.loader == nil {
		jsonInternalError(c, errors.New("agent webhook: loader not configured"))
		return
	}
	isTest := strings.HasSuffix(c.Request.URL.Path, "/webhook/test")
	startTs := time.Now()

	cv, err := h.loader.LoadCanvasByID(c.Request.Context(), user.ID, canvasID)
	if err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			common.ResponseWithCodeData(c, common.CodeDataError, nil, "Canvas not found.")
			return
		}
		jsonInternalError(c, err)
		return
	}

	if isTest && cv.UserID != user.ID {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "Only the owner of the agent is authorized for this operation.")
		return
	}
	if service.IsIngestionCanvas(cv) {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "Dataflow can not be triggered by webhook.")
		return
	}

	webhookCfg := findWebhookBegin(cv.DSL)
	if webhookCfg == nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "Webhook not configured for this agent.")
		return
	}

	if !methodAllowed(webhookCfg["methods"], c.Request.Method) {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, fmt.Sprintf("HTTP method '%s' not allowed for this webhook.", c.Request.Method))
		return
	}

	securityCfg := stringMap(webhookCfg["security"])
	if err := validateWebhookSecurity(securityCfg, c, canvasID); err != nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, err.Error())
		return
	}

	limit, err := parseMaxBodySize(securityCfg)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, err.Error())
		return
	}
	if limit == 0 {
		limit = webhookBodyMaxBytes
	}
	if c.Request.Body != nil {
		c.Request.Body = http.MaxBytesReader(c.Writer, c.Request.Body, limit)
	}
	contentType, _ := webhookCfg["content_types"].(string)
	parsed, parseErr := parseWebhookRequest(contentType, c)
	if parseErr != nil {
		switch {
		case errors.Is(parseErr, ErrWebhookMultipartNotSupported):
			// 501 — multipart/form-data uploads are not yet
			// supported. Body is short so operators see exactly what
			// is missing.
			common.ResponseWithHttpCodeData(c, http.StatusNotImplemented, common.CodeNotImplemented, nil, parseErr.Error())
			return
		case errors.Is(parseErr, ErrWebhookContentTypeMismatch):
			common.ResponseWithCodeData(c, common.CodeDataError, nil, parseErr.Error())
			return
		default:
			common.ResponseWithCodeData(c, common.CodeDataError, nil, parseErr.Error())
			return
		}
	}

	// Credentials used for either layer of authentication must not enter a canvas,
	// a persisted execution record or a test trace.
	headers := stringMap(parsed["headers"])
	tokenHeader, _ := stringMap(securityCfg["token"])["token_header"].(string)
	for key := range headers {
		switch strings.ToLower(key) {
		case "authorization", "proxy-authorization", "x-webhook-authorization", "cookie", "x-api-key", strings.ToLower(tokenHeader):
			delete(headers, key)
		}
	}
	schema, _ := webhookCfg["schema"].(map[string]any)
	clean, schemaErr := applyWebhookSchema(parsed, schema)
	if schemaErr != nil {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, schemaErr.Error())
		return
	}

	mode, _ := webhookCfg["execution_mode"].(string)
	if mode == "" {
		mode = "Immediately"
	}
	if mode == "Immediately" {
		status, contentType, payload, perr := renderImmediatelyResponse(stringMap(webhookCfg["response"]))
		if perr != nil {
			common.ResponseWithCodeData(c, common.CodeDataError, nil, perr.Error())
			return
		}
		// Keep correlation metadata after the immediate HTTP response. The
		// background run has its own deadline and cancellation handle.
		go h.runWebhookDetached(c.Request.Context(), user.ID, cv, clean, isTest, startTs)
		c.Data(status, contentType, payload)
		return
	}
	// Streaming / blocking mode.
	out := h.runWebhookSync(c.Request.Context(), user.ID, cv, clean, isTest, startTs)
	c.JSON(out.status, out.body)
}

func findWebhookBegin(dsl map[string]any) map[string]any {
	if dsl == nil {
		return nil
	}
	components, _ := dsl["components"].(map[string]any)
	if components == nil {
		return nil
	}
	for _, raw := range components {
		entry, _ := raw.(map[string]any)
		if entry == nil {
			continue
		}
		obj, _ := entry["obj"].(map[string]any)
		if obj == nil {
			continue
		}
		name, _ := obj["component_name"].(string)
		if !strings.EqualFold(name, "begin") {
			continue
		}
		params, _ := obj["params"].(map[string]any)
		if params == nil {
			continue
		}
		if mode, _ := params["mode"].(string); mode == "Webhook" {
			return params
		}
	}
	return nil
}

func methodAllowed(raw any, requestMethod string) bool {
	methods, _ := raw.([]any)
	if len(methods) == 0 {
		return true
	}
	want := strings.ToUpper(requestMethod)
	for _, m := range methods {
		if s, _ := m.(string); strings.ToUpper(s) == want {
			return true
		}
	}
	return false
}

// stringMap is a tiny helper: extract a map[string]any, treating nil and
// wrong-type cases as empty maps. Used heavily to keep the dispatch
// logic readable.
func stringMap(v any) map[string]any {
	if m, ok := v.(map[string]any); ok {
		return m
	}
	return map[string]any{}
}

func parseWebhookRequest(configuredContentType string, c *gin.Context) (map[string]any, error) {
	query, err := url.ParseQuery(c.Request.URL.RawQuery)
	if err != nil {
		return nil, errors.New("invalid webhook query")
	}
	q := map[string]any{}
	for k, vals := range query {
		if len(vals) == 1 {
			q[k] = vals[0]
		} else {
			q[k] = vals
		}
	}

	hd := map[string]any{}
	for k, vals := range c.Request.Header {
		if len(vals) == 1 {
			hd[k] = vals[0]
		} else {
			hd[k] = vals
		}
	}

	ctype := strings.SplitN(c.GetHeader("Content-Type"), ";", 2)[0]
	ctype = strings.TrimSpace(strings.ToLower(ctype))

	if ctype == "multipart/form-data" {
		return nil, ErrWebhookMultipartNotSupported
	}

	if configuredContentType != "" && !strings.EqualFold(configuredContentType, ctype) {
		return nil, fmt.Errorf("%w: expect %q, got %q",
			ErrWebhookContentTypeMismatch, configuredContentType, ctype)
	}

	body := map[string]any{}
	if c.Request.Body != nil {
		if ctype == "application/x-www-form-urlencoded" {
			raw, err := readWebhookBody(c.Request.Body)
			if err != nil {
				return nil, err
			}
			fields, err := url.ParseQuery(string(raw))
			if err != nil {
				return nil, errors.New("invalid webhook form body")
			}
			for k, vals := range fields {
				if len(vals) == 1 {
					body[k] = vals[0]
				} else {
					body[k] = vals
				}
			}
		} else {
			raw, err := readWebhookBody(c.Request.Body)
			if err != nil {
				return nil, err
			}
			if len(raw) > 0 && (json.Unmarshal(raw, &body) != nil || body == nil) {
				return nil, errors.New("invalid webhook JSON body")
			}
		}
	}
	return map[string]any{
		"query":        q,
		"headers":      hd,
		"body":         body,
		"content_type": ctype,
	}, nil
}

func readWebhookBody(r io.Reader) ([]byte, error) {
	raw, err := io.ReadAll(r)
	if err != nil {
		var tooLarge *http.MaxBytesError
		if errors.As(err, &tooLarge) {
			return nil, errors.New("request body too large")
		}
		return nil, errors.New("failed to read webhook body")
	}
	return raw, nil
}

var ErrWebhookMultipartNotSupported = errors.New("multipart/form-data uploads are not supported for webhooks")

var ErrWebhookContentTypeMismatch = errors.New("invalid content-type")

func applyWebhookSchema(parsed map[string]any, schema map[string]any) (map[string]any, error) {
	q := stringMap(parsed["query"])
	hd := stringMap(parsed["headers"])
	bd := stringMap(parsed["body"])

	qClean, err := extractBySchema(q, stringMap(schema["query"]), "query")
	if err != nil {
		return nil, err
	}
	hdClean, err := extractBySchema(hd, stringMap(schema["headers"]), "headers")
	if err != nil {
		return nil, err
	}
	bdClean, err := extractBySchema(bd, stringMap(schema["body"]), "body")
	if err != nil {
		return nil, err
	}
	return map[string]any{
		"query":   qClean,
		"headers": hdClean,
		"body":    bdClean,
		"input":   parsed,
	}, nil
}

func renderImmediatelyResponse(cfg map[string]any) (int, string, []byte, error) {
	statusRaw, ok := cfg["status"]
	status := 200
	if ok {
		switch v := statusRaw.(type) {
		case int:
			status = v
		case int64:
			status = int(v)
		case json.Number:
			n, err := v.Int64()
			if err != nil {
				return 0, "", nil, errors.New("invalid response status code")
			}
			status = int(n)
		case float64:
			status = int(v)
		case string:
			n, err := strconv.Atoi(v)
			if err != nil {
				return 0, "", nil, fmt.Errorf("invalid response status code: %v", v)
			}
			status = n
		default:
			return 0, "", nil, fmt.Errorf("invalid response status code: %v", v)
		}
	}
	if status < 200 || status > 399 {
		return 0, "", nil, fmt.Errorf("invalid response status code: %d, must be between 200 and 399", status)
	}

	bodyTpl, _ := cfg["body_template"].(string)
	if bodyTpl == "" {
		return status, "application/json", nil, nil
	}

	var probe any
	if err := json.Unmarshal([]byte(bodyTpl), &probe); err == nil {
		encoded, _ := json.Marshal(probe)
		return status, "application/json", encoded, nil
	}
	return status, "text/plain", []byte(bodyTpl), nil
}

func (h *AgentHandler) runWebhookDetached(
	parent context.Context, actorID string, cv *entity.UserCanvas, payload map[string]any, isTest bool, startTs time.Time,
) {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(parent), 5*time.Minute)
	defer cancel()

	events, err := h.loader.RunAgentWithWebhook(ctx, actorID, cv, payload)
	if err != nil {
		common.Warn("webhook detached run start failed",
			zap.String("canvas", cv.ID),
			zap.String("error_type", fmt.Sprintf("%T", err)))
		if isTest {
			appendWebhookTrace(ctx, cv.ID, startTs, canvas.RunEvent{Type: "error", Data: mustJSON(map[string]any{"message": "Unable to start webhook execution."})})
		}
		return
	}
	for ev := range events {
		if isTest {
			appendWebhookTrace(ctx, cv.ID, startTs, ev)
		}
	}
}

type webhookSyncResult struct {
	status int
	body   any
}

func (h *AgentHandler) runWebhookSync(
	ctx context.Context, actorID string, cv *entity.UserCanvas, payload map[string]any,
	isTest bool, startTs time.Time,
) webhookSyncResult {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	completed := false
	status := 200
	events, err := h.loader.RunAgentWithWebhook(ctx, actorID, cv, payload)
	if err != nil {
		if isTest {
			appendWebhookTrace(ctx, cv.ID, startTs, canvas.RunEvent{Type: "error", Data: mustJSON(map[string]any{"message": "Unable to start webhook execution."})})
			appendWebhookTrace(ctx, cv.ID, startTs, canvas.RunEvent{Type: "finished", Data: mustJSON(map[string]any{"success": false})})
		}
		return webhookSyncResult{status: http.StatusBadRequest, body: gin.H{
			"code":    400,
			"message": "Unable to start webhook execution.",
			"success": false,
		}}
	}

	contents := []string{}
	var sessionID string
	for ev := range events {
		if ev.SessionID != "" {
			sessionID = ev.SessionID
		}
		if isTest {
			appendWebhookTrace(ctx, cv.ID, startTs, ev)
		}
		switch ev.Type {
		case "done", "workflow_finished":
			completed = true
		case "error", "cancelled", "waiting_for_user":
			return webhookSyncResult{status: http.StatusBadRequest, body: gin.H{"message": "Webhook execution did not finish.", "success": false}}
		case "message":
			var msg struct {
				Content      string `json:"content"`
				StartToThink bool   `json:"start_to_think"`
				EndToThink   bool   `json:"end_to_think"`
			}
			if json.Unmarshal([]byte(ev.Data), &msg) == nil {
				content := msg.Content
				if msg.StartToThink {
					content = "think"
				} else if msg.EndToThink {
					content = "/think"
				}
				if content != "" {
					contents = append(contents, content)
				}
			}
		case "message_end":
			var end struct {
				Status *int `json:"status"`
			}
			if json.Unmarshal([]byte(ev.Data), &end) == nil && end.Status != nil {
				if *end.Status >= 200 && *end.Status <= 599 {
					status = *end.Status
				}
			}
		}
	}
	if !completed || ctx.Err() != nil {
		return webhookSyncResult{status: http.StatusBadGateway, body: gin.H{"message": "Incomplete webhook execution.", "success": false}}
	}
	final := strings.Join(contents, "")
	if isTest {
		appendWebhookTrace(ctx, cv.ID, startTs, canvas.RunEvent{Type: "finished", SessionID: sessionID, TaskID: sessionID, Data: mustJSON(map[string]any{"success": true})})
	}
	return webhookSyncResult{status: status, body: gin.H{
		"message": final,
		"success": status < 400,
		"code":    status,
	}}
}

// mustJSON marshals v to a JSON object string. Used by trace appenders;
// panics on marshal failure (acceptable because we only marshal
// statically-typed map[string]any values).
func mustJSON(v any) string {
	var buf bytes.Buffer
	_ = json.NewEncoder(&buf).Encode(v)
	return buf.String()
}

func appendWebhookTrace(ctx context.Context, agentID string, startTs time.Time, ev canvas.RunEvent) {
	rdb := rediscli.Get()
	if rdb == nil {
		return
	}

	key := fmt.Sprintf("webhook-trace-%s-logs", agentID)
	raw, err := rdb.Get(ctx, key)
	if err != nil {
		return
	}
	obj := map[string]any{}
	if raw != "" && (json.Unmarshal([]byte(raw), &obj) != nil || obj == nil) {
		return
	}
	whs, _ := obj["webhooks"].(map[string]any)
	if whs == nil {
		whs = map[string]any{}
		obj["webhooks"] = whs
	}
	entryKey := strconv.FormatFloat(float64(startTs.UnixNano())/1e9, 'f', -1, 64)
	entry, _ := whs[entryKey].(map[string]any)
	if entry == nil {
		entry = map[string]any{
			"start_ts": float64(startTs.UnixNano()) / 1e9,
			"events":   []any{},
		}
		whs[entryKey] = entry
	}
	events, _ := entry["events"].([]any)
	eventRecord := map[string]any{
		"ts":    float64(time.Now().UnixNano()) / 1e9,
		"event": ev.Type,
	}
	if ev.Data != "" {
		eventRecord["data"] = json.RawMessage(ev.Data)
	}
	if ev.MessageID != "" {
		eventRecord["message_id"] = ev.MessageID
	}
	if ev.TaskID != "" {
		eventRecord["task_id"] = ev.TaskID
	}
	if ev.SessionID != "" {
		eventRecord["session_id"] = ev.SessionID
	}
	entry["events"] = append(events, eventRecord)

	encoded, err := json.Marshal(obj)
	if err != nil {
		common.Warn("webhook trace marshal failed", zap.String("error_type", fmt.Sprintf("%T", err)))
		return
	}
	if !rdb.Set(ctx, key, string(encoded), 600*time.Second) && ctx.Err() == nil {
		common.Warn("webhook trace could not be saved")
	}
}
