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

// Package component — Message component (T3, plan §2.11.3 row 4).
//
// Message renders a terminal answer. Model deltas and the final SSE marker
// are handled by the workflow and transport, respectively.
package component

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"slices"
	"strings"

	"gorm.io/gorm"
	"multirag/internal/agent/audio"
	"multirag/internal/agent/runtime"

	"go.uber.org/zap"
	"multirag/internal/common"
)

const componentNameMessage = "Message"

type skipMessageAudioKey struct{}

// WithoutMessageAudio disables speech for this run, including node overrides.
// Text rendering, attachments and memory saves still run normally.
func WithoutMessageAudio(ctx context.Context) context.Context {
	return context.WithValue(ctx, skipMessageAudioKey{}, true)
}

// MessageComponent is the canvas terminal output node. It owns the
// resolved text template as a per-instance field — the factory sets
// it from the DSL params at build time, and Invoke falls back to it
// when the input map does not carry a fresh "text" override.
type MessageComponent struct {
	name        string
	text        string
	format      OutputFormat
	audioConfig audio.SynthesizeRequest
	memorySave  bool
	memoryIDs   []string
	memoryUser  string
}

// NewMessageComponent constructs a Message component. The params map
// may carry:
//
//   - "text"    (string) — the canonical v2 name
//   - "content" (string | []string | []any) — the v1 name; when a
//     list, the first element is taken as the template (matches the
//     Python v1 message surface where content is a list of paragraphs)
//
// At least one must produce a non-empty string; otherwise the node
// emits an empty content (it is the canvas terminal, so a runtime
// error would be louder than a missing template).
func NewMessageComponent(params map[string]any) (Component, error) {
	format, _ := params["output_format"].(string)
	save := true
	if flag, explicit := params["memory_save"]; explicit {
		save, _ = flag.(bool)
	}
	memoryUser, _ := params["user_id"].(string)
	memoryIDs := messageMemoryIDs(params["memory_ids"])
	tpl := extractMessageText(params)
	return &MessageComponent{
		name: componentNameMessage, text: tpl, format: OutputFormat(format),
		audioConfig: extractAudioConfig(params, audio.SynthesizeRequest{}),
		memorySave:  save, memoryIDs: memoryIDs, memoryUser: memoryUser,
	}, nil
}

// Reject a malformed selection as a whole, before authorizing any writes.
func messageMemoryIDs(raw any) []string {
	var ids []string
	switch values := raw.(type) {
	case []string:
		ids = slices.Clone(values)
	case []any:
		for _, value := range values {
			id, ok := value.(string)
			if !ok {
				return nil
			}
			ids = append(ids, id)
		}
	}
	for _, id := range ids {
		if strings.TrimSpace(id) == "" || strings.Contains(id, ",") {
			return nil
		}
	}
	return ids
}

// extractMessageText reads text / content from params in the v1 / v2
// order documented on NewMessageComponent. Returns the empty string
// when neither key is present or the value is not a string-shaped
// scalar.
func extractMessageText(params map[string]any) string {
	if v, ok := params["text"].(string); ok {
		return v
	}
	if v, ok := params["content"]; ok {
		switch x := v.(type) {
		case string:
			return x
		case []string:
			if len(x) > 0 {
				return x[0]
			}
		case []any:
			if len(x) > 0 {
				if s, ok := x[0].(string); ok {
					return s
				}
			}
		}
	}
	return ""
}

// MessageStreamPrefix returns the literal prefix before a model's first
// display reference. Transformations, unrelated variables and HTML need the
// rendered value. Never forward an intermediate model prompt or hidden output.
func MessageStreamPrefix(params map[string]any, source string) (string, bool) {
	text := extractMessageText(params)
	if params["output_format"] == string(OutputFormatHTML) || runtime.ContainsJinjaSyntax(text) {
		return "", false
	}
	if text == "" {
		return "", true
	}
	refs := runtime.VarRefPattern.FindAllStringSubmatchIndex(text, -1)
	if len(refs) == 0 {
		return "", false
	}
	for _, loc := range refs {
		if text[loc[2]:loc[3]] != source+"@content" {
			return "", false
		}
	}
	return text[:refs[0][0]], true
}

func extractAudioConfig(params map[string]any, saved audio.SynthesizeRequest) audio.SynthesizeRequest {
	switch value := params["auto_play"].(type) {
	case bool:
		saved.Engine = audio.EngineEmpty
		if value {
			saved.Engine = audio.EngineGTTS
		}
	case string:
		saved.Engine = audio.Engine(value)
	case json.Number:
		saved.Engine = audio.Engine(value.String())
	}
	if value, ok := params["voice"].(string); ok {
		saved.Voice = value
	}
	if value, ok := params["lang"].(string); ok {
		saved.Lang = value
	}
	return saved
}

// Name returns the registered component name.
func (m *MessageComponent) Name() string { return m.name }

// Invoke resolves inputs["text"] (or the per-instance text seeded
// from params at build time) as a template against the current
// *CanvasState. A failed memory save is reported alongside the message.
//
// inputs["text"] takes precedence over the per-instance text so the
// same node can be reused with different templates at run time when
// the orchestrator wants to override the DSL-declared value.
func (m *MessageComponent) Invoke(ctx context.Context, _ *gorm.DB, inputs map[string]any) (map[string]any, error) {
	state, _, err := runtime.GetStateFromContext[*runtime.CanvasState](ctx)
	if err != nil {
		return nil, fmt.Errorf("Message: %w", err)
	}
	if state == nil {
		return nil, fmt.Errorf("Message: nil canvas state")
	}

	// The scheduler forwards the whole predecessor result, including its
	// content. Only direct calls supply an explicit override of a saved
	// template. A blank Message can still consume forwarded content.
	text := m.text
	_, forwarded := inputs["__cpn_id__"]
	if !forwarded {
		if override := extractMessageText(inputs); override != "" {
			text = override
		}
	}
	var downloads []DownloadInfo
	var resolved string
	if text == "" {
		// A retrieved excerpt is data, not a second template. In particular,
		// do not resolve braces or file references embedded in source text.
		if forwarded {
			resolved = extractMessageText(inputs)
		}
		if resolved == "" {
			resolved = fallbackMessageText(inputs)
		}
	} else {
		// Resolve download references separately so descriptor maps and bytes
		// never become the visible message text.
		text = runtime.VarRefPattern.ReplaceAllStringFunc(text, func(match string) string {
			ref := runtime.VarRefPattern.FindStringSubmatch(match)[1]
			if !strings.HasSuffix(ref, "@download") && !strings.HasSuffix(ref, "@download_info") {
				return match
			}
			value, _ := state.GetVar(ref)
			items := ExtractDownloads(value)
			if len(items) == 0 {
				return match
			}
			downloads = append(downloads, items...)
			return ""
		})
		if runtime.ContainsJinjaSyntax(text) {
			resolved, err = runtime.ResolveTemplateJinja(text, state)
			if err != nil {
				return nil, fmt.Errorf("Message: template resolve: %w", err)
			}
		} else {
			resolved = runtime.ResolveTemplateForDisplay(text, state)
		}

	}

	format := m.outputFormat(inputs)
	if descriptors := ExtractDownloads(resolved); len(descriptors) > 0 {
		downloads = append(downloads, descriptors...)
		if downloadInfoString(resolved) {
			resolved = ""
		}
	}
	for _, key := range slices.Sorted(maps.Keys(inputs)) {
		if key != "state" && key != "text" {
			downloads = append(downloads, ExtractDownloads(inputs[key])...)
		}
	}
	rendered := ""
	if resolved != "" {
		rendered = renderMessage(RenderRequest{Format: format, Text: resolved})
	}
	metadata := DownloadMetadata(downloads)
	if metadata == nil {
		metadata = []map[string]any{}
	}
	out := map[string]any{"content": rendered, "downloads": metadata}
	request := extractAudioConfig(inputs, m.audioConfig)
	if request.Engine != audio.EngineEmpty && ctx.Value(skipMessageAudioKey{}) != true {
		request.Text = audio.SpeechText(resolved)
		if request.Text != "" {
			response, err := audio.GetSynthesizer().Synthesize(ctx, request)
			if err != nil || response == nil || len(response.Audio) == 0 {
				out["audio_error"] = "Speech synthesis unavailable."
			} else {
				out["audio"] = map[string]any{"media_type": response.MediaType, "data_b64": response.Audio}
			}
		}
	}
	// Only direct invocations may override the configured destinations.
	// A predecessor's result can contain arbitrary user-controlled fields.
	memorySave, memoryIDs := m.memorySave, m.memoryIDs
	if !forwarded {
		if flag, explicit := inputs["memory_save"]; explicit {
			memorySave, _ = flag.(bool)
		}
		if value, present := inputs["memory_ids"]; present {
			memoryIDs = messageMemoryIDs(value)
		}
	}
	if memorySave && len(memoryIDs) > 0 {
		userID, _ := state.GetSys("user_id").(string)
		if userID == "" {
			userID = m.memoryUser
			if match := runtime.VarRefPattern.FindStringSubmatch(userID); match != nil && match[0] == userID {
				value, _ := state.GetVar(match[1])
				userID, _ = value.(string)
			}
		}
		query, _ := state.GetSys("query").(string)
		agentID, _ := state.GetSys("agent_id").(string)
		canvasID, _ := state.GetSys("canvas_id").(string)
		sessionID, _ := state.GetSys("session_id").(string)
		if err := saveMemory(ctx, MemorySaveRequest{
			MemoryIDs: slices.Clone(memoryIDs), UserID: userID,
			AgentID:   cmp.Or(strings.TrimSpace(agentID), strings.TrimSpace(canvasID)),
			SessionID: cmp.Or(strings.TrimSpace(sessionID), strings.TrimSpace(state.SessionID), state.RunID),
			UserInput: query, AgentResponse: rendered,
		}); err != nil {
			common.Error("Message: memory_save failed", nil, zap.String("error_type", fmt.Sprintf("%T", err)))
			out["memory_error"] = "Unable to persist the message to memory."
			if errors.Is(err, ErrMemoryServiceMissing) {
				out["memory_error"] = ErrMemoryServiceMissing.Error()
			}
		}
	}
	if emit := runtime.CanvasMessageEmitterFromContext(ctx); emit != nil {
		if err := emit(maps.Clone(out)); err != nil {
			return nil, err
		}
	} else if emit := runtime.MessageEmitterFromContext(ctx); emit != nil && rendered != "" {
		if err := emit(rendered, ""); err != nil {
			return nil, err
		}
	}
	return out, nil
}

func (m *MessageComponent) outputFormat(inputs map[string]any) OutputFormat {
	if value, ok := inputs["output_format"].(string); ok {
		return OutputFormat(value)
	}
	return m.format
}

// Stream resolves the template once. A component cannot signal the end of
// the entire workflow, which may have other messages or a later error.
func (m *MessageComponent) Stream(ctx context.Context, db *gorm.DB, inputs map[string]any) (<-chan map[string]any, error) {
	ch := make(chan map[string]any, 1)
	go func() {
		defer close(ch)
		if ctx.Err() != nil {
			return
		}
		result, err := m.Invoke(ctx, db, inputs)
		if ctx.Err() != nil {
			return
		}
		if err != nil {
			ch <- map[string]any{"error": err.Error()}
			return
		}
		result["thinking"] = ""
		ch <- result
	}()
	return ch, nil
}

// Inputs returns the public parameter surface. Field types match the
// saved template and memory options.
func (m *MessageComponent) Inputs() map[string]string {
	return map[string]string{
		"content":     "Runtime text or a list of message alternatives.",
		"text":        "Template string with {{...}} references; resolved against the canvas state.",
		"memory_save": "Set false to disable persistence for the selected memories.",
		"user_id":     "Message attribution when the run has no platform user.",
		"memory_ids":  "Memory store IDs selected for persistence.",
	}
}

// Outputs returns rendered content and optional side effects.
func (m *MessageComponent) Outputs() map[string]string {
	return map[string]string{
		"content":      "Resolved template string (the message text).",
		"audio":        "Synthesized audio when autoplay is enabled.",
		"audio_error":  "Reported when speech synthesis fails.",
		"downloads":    "Attachment descriptors with validated URLs.",
		"memory_error": "Reported when memory persistence fails.",
	}
}

func init() {
	Register(componentNameMessage, NewMessageComponent)
}

func fallbackMessageText(inputs map[string]any) string {
	if inputs == nil {
		return ""
	}
	if text, _ := inputs["formalized_content"].(string); strings.TrimSpace(text) != "" {
		return text
	}

	var only string
	count := 0
	for key, value := range inputs {
		if isMessageInfraInput(key) {
			continue
		}
		text, ok := value.(string)
		if !ok || strings.TrimSpace(text) == "" {
			continue
		}
		only = text
		count++
		if count > 1 {
			return ""
		}
	}
	if count == 1 {
		return only
	}
	return ""
}
func isMessageInfraInput(key string) bool {
	if strings.HasPrefix(key, "_") || strings.HasPrefix(key, "sys.") {
		return true
	}
	switch key {
	case "state", "memory_ids", "memory_error", "downloads", "api_key", "password", "token", "user_id", "tenant_id",
		"output_format", "voice", "lang", "auto_play", "memory_save", "stream", "thinking", "reasoning_content", "model":
		return true
	default:
		return false
	}
}
