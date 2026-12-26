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
// Message is the canvas terminal output node. It resolves a Jinja2-style
// {{...}} template against the current *CanvasState and (optionally) emits
// the result as a single SSE chunk. Memory persistence and chunked
// streaming are deferred (plan §2.11.6 P0 scope): the P0 implementation
// resolves the template once, returns it as outputs["content"], and
// exposes Stream() that yields one chunk + closes.
package component

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"regexp"
	"slices"
	"strings"

	"multirag/internal/agent/audio"
	"multirag/internal/agent/runtime"

	"go.uber.org/zap"
	"multirag/internal/common"
)

const componentNameMessage = "Message"

// MessageComponent is the canvas terminal output node. It owns the
// resolved text template as a per-instance field — the factory sets
// it from the DSL params at build time, and Invoke falls back to it
// when the input map does not carry a fresh "text" override.
type MessageComponent struct {
	name        string
	text        string
	stream      bool
	format      OutputFormat
	audioConfig audio.SynthesizeRequest
	memorySave  bool
	memoryIDs   []string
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
	save, _ := params["memory_save"].(bool)
	memoryIDs, _ := sliceFrom(params, "memory_ids")
	tpl := extractMessageText(params)
	stream, _ := params["stream"].(bool)
	return &MessageComponent{
		name: componentNameMessage, text: tpl, stream: stream, format: OutputFormat(format),
		audioConfig: extractAudioConfig(params, audio.SynthesizeRequest{}),
		memorySave:  save, memoryIDs: memoryIDs,
	}, nil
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
// *CanvasState, returns the resolved string at outputs["content"], and
// (if inputs["stream"] == true) records the number of chunks in
// outputs["streamed_chunks"]. A failed memory save is reported alongside
// the message.
//
// inputs["text"] takes precedence over the per-instance text so the
// same node can be reused with different templates at run time when
// the orchestrator wants to override the DSL-declared value.
func (m *MessageComponent) Invoke(ctx context.Context, inputs map[string]any) (map[string]any, error) {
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
	out := map[string]any{"content": rendered}
	if metadata := DownloadMetadata(downloads); len(metadata) > 0 {
		out["downloads"] = metadata
	}
	request := extractAudioConfig(inputs, m.audioConfig)
	if request.Engine != audio.EngineEmpty && strings.TrimSpace(resolved) != "" {
		request.Text = resolved
		response, err := audio.GetSynthesizer().Synthesize(ctx, request)
		if err != nil || response == nil || len(response.Audio) == 0 {
			out["audio_error"] = "Speech synthesis unavailable."
		} else {
			out["audio"] = map[string]any{"media_type": response.MediaType, "data_b64": response.Audio}
		}
	}
	memorySave := m.memorySave
	if override, present := inputs["memory_save"].(bool); present {
		memorySave = override
	}
	if memorySave {
		memoryIDs := m.memoryIDs
		if override, present := sliceFrom(inputs, "memory_ids"); present {
			memoryIDs = override
		}
		if len(memoryIDs) > 0 {
			userID, _ := state.GetSys("user_id").(string)
			query, _ := state.GetSys("query").(string)
			if err := saveMemory(ctx, MemorySaveRequest{
				MemoryIDs: slices.Clone(memoryIDs), UserID: userID, AgentID: state.TaskID, SessionID: state.RunID,
				UserInput: query, AgentResponse: rendered,
			}); err != nil {
				common.Error("Message: memory_save failed", nil, zap.String("error_type", fmt.Sprintf("%T", err)))
				out["memory_error"] = "Unable to persist the message to memory."
				if errors.Is(err, ErrMemoryServiceMissing) {
					out["memory_error"] = ErrMemoryServiceMissing.Error()
				}
			}
		}
	}
	streamOn := m.stream
	if override, present := inputs["stream"].(bool); present {
		streamOn = override
	}
	if streamOn {
		out["streamed_chunks"] = len(messageChunks(out, format))
	}
	return out, nil
}

func (m *MessageComponent) outputFormat(inputs map[string]any) OutputFormat {
	if value, ok := inputs["output_format"].(string); ok {
		return OutputFormat(value)
	}
	return m.format
}

var sentenceBoundary = regexp.MustCompile(`[.!?]\s+`)

func messageChunks(result map[string]any, format OutputFormat) []string {
	text := result["content"].(string)
	if format == OutputFormatHTML || format == OutputFormatMarkdown || result["downloads"] != nil {
		return []string{text}
	}
	var chunks []string
	start := 0
	for _, boundary := range sentenceBoundary.FindAllStringIndex(text, -1) {
		chunks = append(chunks, text[start:boundary[1]])
		start = boundary[1]
	}
	if start < len(text) || len(chunks) == 0 {
		chunks = append(chunks, text[start:])
	}
	return chunks
}

// Stream emits complete sentences for plain text and a final completion frame.
func (m *MessageComponent) Stream(ctx context.Context, inputs map[string]any) (<-chan map[string]any, error) {
	ch := make(chan map[string]any, 16)
	go func() {
		defer close(ch)
		if ctx.Err() != nil {
			return
		}
		result, err := m.Invoke(ctx, inputs)
		if ctx.Err() != nil {
			return
		}
		if err != nil {
			ch <- map[string]any{"error": err.Error()}
			return
		}
		for i, chunk := range messageChunks(result, m.outputFormat(inputs)) {
			frame := map[string]any{"content": chunk, "thinking": ""}
			if i == 0 {
				maps.Copy(frame, result)
				frame["content"] = chunk
			}
			select {
			case ch <- frame:
			case <-ctx.Done():
				return
			}
		}
		select {
		case ch <- map[string]any{"done": true}:
		case <-ctx.Done():
		}
	}()
	return ch, nil
}

// Inputs returns the public parameter surface. Field types match the
// Python DSL contract (text template, stream toggle, memory_save toggle).
func (m *MessageComponent) Inputs() map[string]string {
	return map[string]string{
		"content":     "Runtime text or a list of message alternatives.",
		"text":        "Template string with {{...}} references; resolved against the canvas state.",
		"stream":      "When true, report the number of frames of rendered content.",
		"memory_save": "Persist the message when the run has an authorized memory writer.",
		"memory_ids":  "Memory store IDs selected for persistence.",
	}
}

// Outputs returns the resolved template plus the streamed-chunk counter.
func (m *MessageComponent) Outputs() map[string]string {
	return map[string]string{
		"content":         "Resolved template string (the message text).",
		"streamed_chunks": "Number of SSE chunks emitted (present when stream=true).",
		"downloads":       "Attachment descriptors with validated URLs.",
		"memory_error":    "Reported when memory persistence fails.",
	}
}

// mapCopy shallow-copies src into a fresh map. Used to keep Message's
// passthrough outputs un-aliased from the caller's inputs map.
func mapCopy(src map[string]any) map[string]any {
	out := make(map[string]any, len(src))
	maps.Copy(out, src)
	return out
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
		"output_format", "voice", "lang", "auto_play", "memory_save", "stream":
		return true
	default:
		return false
	}
}
