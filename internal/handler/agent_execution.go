package handler

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"maps"
	"net/http"
	"net/url"
	"strings"
	"time"

	"github.com/gin-gonic/gin"
	"multirag/internal/agent/runtime"
	"multirag/internal/common"
	"multirag/internal/service"
)

// Agent execution uses a strict body so unsupported Python session options
// cannot silently change meaning when a caller explicitly selects Go.
func bindAgentRequest(c *gin.Context, target any, nullable map[string]bool, fields ...string) error {
	var object map[string]json.RawMessage
	if err := bindExactObjectJSONNullable(c, &object, nullable, fields...); err != nil {
		return err
	}
	raw, err := json.Marshal(object)
	if err != nil {
		return err
	}
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	d.DisallowUnknownFields()
	return d.Decode(target)
}

func (h *AgentHandler) CreateAgent(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	var req service.SaveAgentRequest
	if err := bindAgentRequest(c, &req, nil, "title", "avatar", "canvas_category", "description", "permission", "canvas_type", "dsl"); err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid agent request.")
		return
	}
	row, code, err := h.agentService.CreateAgent(c.Request.Context(), user.ID, &req)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.ResponseWithCodeData(c, code, row, "success")
}
func (h *AgentHandler) GetAgent(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	row, code, err := h.agentService.GetAgent(c.Request.Context(), user.ID, c.Param("agent_id"))
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.ResponseWithCodeData(c, code, row, "success")
}
func (h *AgentHandler) DeleteAgent(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	code, err := h.agentService.DeleteAgent(c.Request.Context(), user.ID, c.Param("agent_id"))
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.ResponseWithCodeData(c, code, true, "success")
}
func (h *AgentHandler) PublishAgent(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	if c.Request.ContentLength != 0 {
		var req struct{}
		if err := bindAgentRequest(c, &req, nil); err != nil {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Publish accepts the saved draft only.")
			return
		}
	}
	row, code, err := h.agentService.PublishAgent(c.Request.Context(), user.ID, c.Param("agent_id"))
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.ResponseWithCodeData(c, code, row, "success")
}
func (h *AgentHandler) DeleteAgentVersion(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	code, err := h.agentService.DeleteVersion(c.Request.Context(), user.ID, c.Param("agent_id"), c.Param("version_id"))
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.ResponseWithCodeData(c, code, true, "success")
}

func bindAgentRunRequest(c *gin.Context) (service.AgentRunRequest, error) {
	query, err := url.ParseQuery(c.Request.URL.RawQuery)
	if err != nil {
		return service.AgentRunRequest{}, err
	}
	for key, values := range query {
		if (key != "version" && key != "user_input") || len(values) != 1 {
			return service.AgentRunRequest{}, errors.New("invalid Go run query")
		}
	}
	var body struct {
		service.AgentRunRequest
		Query     *string `json:"query"`
		UserInput *string `json:"user_input"`
		Message   *string `json:"message"`
		VersionID *string `json:"version_id"`
	}
	if c.Request.ContentLength != 0 || len(query) == 0 {
		if err := bindAgentRequest(c, &body, nil, "query", "inputs", "version_id", "run_id", "interrupt_id", "resume", "user_input", "message"); err != nil {
			return service.AgentRunRequest{}, err
		}
	}
	req := body.AgentRunRequest
	if req.RunID != "" && (len(query) != 0 || body.Query != nil || body.UserInput != nil || body.Message != nil || body.VersionID != nil) {
		return service.AgentRunRequest{}, errors.New("text and version are available for new runs")
	}
	req.Query = query.Get("user_input")
	hasText := query.Has("user_input")
	for _, text := range []*string{body.Query, body.UserInput, body.Message} {
		if text == nil {
			continue
		}
		if hasText {
			return service.AgentRunRequest{}, errors.New("multiple run text fields")
		}
		req.Query = *text
		hasText = true
	}
	if query.Has("version") {
		req.VersionID = query.Get("version")
		if body.VersionID != nil || strings.TrimSpace(req.VersionID) == "" {
			return service.AgentRunRequest{}, errors.New("invalid run version fields")
		}
	} else if body.VersionID != nil {
		req.VersionID = *body.VersionID
	}
	return req, nil
}

func (h *AgentHandler) RunAgent(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	req, err := bindAgentRunRequest(c)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid Go agent run request.")
		return
	}
	runCtx, cancel := context.WithCancel(c.Request.Context())
	defer cancel()
	events, code, err := h.agentService.RunAgent(runCtx, user.ID, c.Param("agent_id"), &req)
	if err != nil {
		if code == common.CodeNotImplemented {
			common.ResponseWithCodeData(c, code, nil, "Agent DSL cannot execute.")
		} else {
			common.ResponseWithCodeData(c, code, nil, err.Error())
		}
		return
	}
	writeAgentEventStream(c, events, "")
}

// The Web input form reads tips and inputs directly from event.data. Only
// an authenticated runner may also receive the native interruption details.
func agentInputEventData(ev service.AgentRunEvent) map[string]any {
	spec, ok := ev.Data["input_spec"].(map[string]any)
	if !ok {
		spec = ev.Data
	}
	fields := make(map[string]any)
	for _, key := range []string{"component_id", "tips", "inputs"} {
		if value, ok := spec[key]; ok {
			fields[key] = value
		}
	}
	return fields
}

func writeAgentEventStream(c *gin.Context, events <-chan service.AgentRunEvent, completionSession string) {
	c.Header("Content-Type", "text/event-stream; charset=utf-8")
	c.Header("Cache-Control", "no-cache, no-store")
	c.Header("X-Accel-Buffering", "no")
	controller := http.NewResponseController(c.Writer)
	writeEvent := func(event service.AgentRunEvent) error {
		if err := controller.SetWriteDeadline(time.Now().Add(10 * time.Second)); err != nil && !errors.Is(err, http.ErrNotSupported) {
			return err
		}
		if event.Event == "waiting_for_user" || event.Event == "user_inputs" {
			if _, ok := event.Data["input_spec"]; ok {
				event.Data = maps.Clone(event.Data)
				maps.Copy(event.Data, agentInputEventData(event))
			}
		}
		if completionSession != "" || event.Event == "done" {
			return service.WriteChatbotRunEvent(c.Writer, event)
		}
		raw, err := runtime.SafeJSONMarshal(event)
		if err != nil {
			return err
		}
		if _, err = c.Writer.Write(append(append([]byte("data: "), raw...), []byte("\n\n")...)); err != nil {
			return err
		}
		return controller.Flush()
	}
	emitted := false
	for event := range events {
		if c.Request.Context().Err() != nil || writeEvent(event) != nil {
			return
		}
		if event.Event == "error" || event.Event == "cancelled" || event.Event == "done" {
			return
		}
		emitted = true
	}
	if c.Request.Context().Err() == nil {
		if !emitted && completionSession != "" {
			event := service.AgentRunEvent{SessionID: completionSession, CreatedAt: time.Now().Unix(), Data: map[string]any{}}
			if writeEvent(event) != nil {
				return
			}
		}
		_ = writeEvent(service.AgentRunEvent{Event: "done"})
	}
}
func (h *AgentHandler) CancelAgent(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	var req struct {
		RunID string `json:"run_id"`
	}
	if err := bindAgentRequest(c, &req, nil, "run_id"); err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "run_id is required.")
		return
	}
	code, err := h.agentService.CancelAgent(c.Request.Context(), user.ID, c.Param("agent_id"), req.RunID)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.ResponseWithCodeData(c, code, true, "success")
}

func (h *AgentHandler) ResetAgent(c *gin.Context) {
	user, code, message := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, message)
		return
	}
	if c.Request.ContentLength != 0 {
		if err := bindAgentRequest(c, &struct{}{}, nil); err != nil {
			common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Reset accepts the saved draft only.")
			return
		}
	}
	value, code, err := h.agentService.ResetAgent(c.Request.Context(), user.ID, c.Param("agent_id"))
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	common.ResponseWithCodeData(c, code, value, "success")
}

type agentChatCompletionsRequest struct {
	AudioOutput  service.AgentAudioOutput `json:"audio_output"`
	AgentID      string                   `json:"agent_id"`
	Question     string                   `json:"question"`
	Query        string                   `json:"query"`
	SessionID    string                   `json:"session_id"`
	Messages     []map[string]any         `json:"messages"`
	OpenAICompat bool                     `json:"openai-compatible"`
	Stream       bool                     `json:"stream"`
	ReturnTrace  bool                     `json:"return_trace"`
	Model        string                   `json:"model"`
	Files        agentFiles               `json:"files"`
	Inputs       map[string]any           `json:"inputs"`
	Release      *bool                    `json:"release"`
}

// agentFiles carries the uploaded file references for a canvas run. The
// wire shape differs by caller: the agent chat front-end posts a 1D list
// of file dicts (`files: [{id, ...}]`, web use-send-agent-message.ts),
// while the dataflow debug front-end wraps it one extra level
// (`files: [[{id, ...}]]`, web use-run-dataflow.ts). Python accepts both
// because each consumer path only sees the shape its own front-end sends:
// the chat path iterates the 1D list directly (canvas.py get_files_async)
// and the dataflow debug branch takes `files[0]` (agent_api.py
// queue_dataflow call site). We normalize both to the 1D list here; for
// the 2D shape the first inner list wins, matching Python's `files[0]`.
type agentFiles []map[string]interface{}

// UnmarshalJSON accepts both the 1D (`[{...}]`) and 2D (`[[{...}]]`)
// wire shapes described on agentFiles and normalizes to the 1D list.
func (f *agentFiles) UnmarshalJSON(data []byte) error {
	if string(data) == "null" {
		*f = nil
		return nil
	}
	var oneD []map[string]interface{}
	if err := json.Unmarshal(data, &oneD); err == nil {
		*f = oneD
		return nil
	}
	var twoD [][]map[string]interface{}
	if err := json.Unmarshal(data, &twoD); err != nil {
		return err
	}
	*f = nil
	if len(twoD) > 0 {
		*f = twoD[0]
	}
	return nil
}

// Both chat surfaces accept Web form descriptors. Unwrap only the
// outer field before either a Begin or an interrupted UserFillUp consumes it.
func agentFormInputs(inputs map[string]any) map[string]any {
	values := maps.Clone(inputs)
	for name, field := range inputs {
		if desc, ok := field.(map[string]any); ok {
			if _, exists := desc["value"]; exists {
				values[name] = runtime.FormValue(desc)
			} else if _, typed := desc["type"]; typed {
				values[name] = nil
			}
		}
	}
	return values
}

func (h *AgentHandler) AgentChatCompletions(c *gin.Context) {
	user, code, msg := GetUser(c)
	if code != common.CodeSuccess {
		common.ResponseWithCodeData(c, code, nil, msg)
		return
	}
	var req agentChatCompletionsRequest
	if err := bindAgentRequest(c, &req, map[string]bool{"session_id": true, "files": true}, "agent_id", "question", "query", "session_id", "messages", "openai-compatible", "stream", "return_trace", "model", "files", "inputs", "release", "audio_output"); err != nil || req.AgentID == "" {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, "Invalid agent completion request.")
		return
	}
	question, err := service.ResolveCompletionQuestion(req.Question, req.Query, req.Messages)
	if err != nil {
		common.ResponseWithCodeData(c, common.CodeArgumentError, nil, err.Error())
		return
	}
	if req.OpenAICompat && len(req.Messages) == 0 && question == "" {
		common.ResponseWithCodeData(c, common.CodeDataError, nil, "At least one message is required in openai-compatible mode.")
		return
	}
	ctx, cancel := context.WithCancel(c.Request.Context())
	defer cancel()
	run := service.AgentChatRunRequest{Buffered: !req.Stream, AudioOutput: req.AudioOutput, SessionID: req.SessionID, Query: question, Files: req.Files, Release: req.Release}
	if req.OpenAICompat {
		run.RequireExistingSession = req.SessionID != ""
		run.EnsureSessionID()
		h.handleOpenAICompat(c, ctx, user.ID, req.AgentID, run, req.Stream)
		return
	}
	run.Inputs = agentFormInputs(req.Inputs)
	run.EnsureSessionID()
	events, code, err := h.agentService.RunAgentChat(ctx, user.ID, req.AgentID, run)
	if err != nil {
		common.ResponseWithCodeData(c, code, nil, err.Error())
		return
	}
	if req.Stream {
		writeAgentEventStream(c, events, run.SessionID)
		return
	}
	writeAgentAnswer(c, events, run.SessionID)
}

// Only public answer events can supply the final data. Never return workflow
// or node inputs as a fallback when a run produces no message.
func writeAgentAnswer(c *gin.Context, events <-chan service.AgentRunEvent, sessionID string) {
	var content strings.Builder
	refs, structured := map[string]any{}, map[string]any{}
	var usage any
	var final service.AgentRunEvent
	for event := range events {
		if ref, ok := event.Data["reference"].(map[string]any); ok {
			maps.Copy(refs, ref)
		}
		switch event.Event {
		case "error", "cancelled":
			common.ResponseWithCodeData(c, common.CodeServerError, nil, "Agent execution did not complete.")
			return
		case "message":
			content.WriteString(service.AgentMessageText(event.Data))
			if final.Event == "" {
				final = event
			}
		case "message_end":
			final = event
		case "waiting_for_user", "user_inputs":
			final = event
			final.Event = "user_inputs"
			final.Data = agentInputEventData(event)
		case "node_finished":
			outputs, _ := event.Data["outputs"].(map[string]any)
			id, _ := event.Data["component_id"].(string)
			if value, ok := outputs["structured"]; ok && id != "" {
				structured[id] = value
			}
		case "workflow_finished":
			usage = event.Data["usage"]
		}
	}
	if final.Event == "" {
		common.SuccessWithData(c, gin.H{"session_id": sessionID}, "success")
		return
	}
	data := make(map[string]any)
	maps.Copy(data, final.Data)
	data["content"] = content.String()
	if len(refs) > 0 {
		data["reference"] = refs
	}
	if len(structured) > 0 {
		data["structured"] = structured
	}
	if usage != nil {
		data["usage"] = usage
	}
	common.SuccessWithData(c, gin.H{"event": final.Event, "data": data, "session_id": sessionID, "task_id": final.TaskID, "message_id": final.MessageID, "created_at": final.CreatedAt}, "success")
}
