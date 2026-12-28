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

// Extractor enriches chunks with search terms and optional structured fields.
// Document tasks resolve the model through the authorized dataset. Standalone
// callers can supply a driver through the existing extractor test adapter.
package component

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"

	"gorm.io/gorm"

	"github.com/cloudwego/eino/components/model"
	eschema "github.com/cloudwego/eino/schema"
	"go.uber.org/zap"

	"multirag/internal/agent/runtime"
	"multirag/internal/common"
	"multirag/internal/dao"
	"multirag/internal/entity/models"
	"multirag/internal/ingestion/component/globals"
	"multirag/internal/ingestion/component/schema"
)

const componentNameExtractor = "Extractor"

// Bound extraction like the Python worker. Earlier caller deadlines still win.
const extractorTimeout = 10 * time.Minute

// ExtractorComponent performs LLM-based extraction over a chunk
// list (or a single empty call when no chunks are wired in).
//
// The instance is safe for concurrent invocation: each Invoke
// reads Param read-only (Param is set at construction; per-call
// overrides flow through the inputs map). The single mutable
// package-level seam (extractorChatInvoker) is guarded by a
// RWMutex; tests swap it via SetExtractorChatInvoker.
type ExtractorComponent struct {
	Param schema.ExtractorParam
}

// NewExtractorComponent constructs an Extractor from a DSL param
// map. A blank field disables the custom prompt, independent of automatic terms.
func NewExtractorComponent(params map[string]any) (runtime.Component, error) {
	p := schema.ExtractorParam{}.Defaults()
	for key, value := range map[string]*int{"auto_keywords": &p.AutoKeywords, "auto_questions": &p.AutoQuestions, "auto_tags": &p.AutoTags} {
		if raw, exists := params[key]; exists {
			data, err := json.Marshal(raw)
			if err != nil || raw == nil || json.Unmarshal(data, value) != nil {
				return nil, fmt.Errorf("extractor: %s must be a nonnegative integer", key)
			}
		}
	}
	if flag, ok := params["enable_metadata"]; ok {
		if b, ok := flag.(bool); ok {
			if b {
				p.EnableMetadata = 1
			}
		} else if raw, err := json.Marshal(flag); err != nil || flag == nil || json.Unmarshal(raw, &p.EnableMetadata) != nil {
			return nil, errors.New("extractor: enable_metadata must be boolean or nonnegative integer")
		}
	}
	if fields, ok := params["metadata"]; ok && p.EnableMetadata > 0 {
		raw, err := json.Marshal(fields)
		if err != nil || fields == nil || json.Unmarshal(raw, &p.Metadata) != nil {
			return nil, errors.New("extractor: metadata must be a field list")
		}
		for _, field := range p.Metadata {
			if strings.TrimSpace(field.Key) == "" {
				return nil, errors.New("extractor: metadata field key is required")
			}
		}
	}
	if params != nil {
		if raw, exists := params["tag_file_id"]; exists {
			id, ok := raw.(string)
			if !ok {
				return nil, fmt.Errorf("extractor: tag_file_id must be a string")
			}
			p.TagFileID = strings.TrimSpace(id)
		}
		if raw, exists := params["field_name"]; exists {
			v, ok := raw.(string)
			if !ok {
				return nil, fmt.Errorf("extractor: field_name must be a string")
			}
			p.FieldName = strings.TrimSpace(v)
		}
		if v, ok := params["llm_id"].(string); ok {
			p.LLMID = v
		}
		if v, ok := params["sys_prompt"].(string); ok {
			p.SystemPrompt = v
		}
		if v, ok := params["system_prompt"].(string); ok {
			p.SystemPrompt = v
		}
		switch prompts := params["prompts"].(type) {
		case string:
			p.Prompt = prompts
		case []any:
			for _, raw := range prompts {
				if prompt, ok := raw.(map[string]any); ok && (prompt["role"] == nil || prompt["role"] == "" || prompt["role"] == "user") {
					p.Prompt, _ = prompt["content"].(string)
					break
				}
			}
		}
		if v, ok := params["prompt"].(string); ok {
			p.Prompt = v
		}
	}
	if err := p.Validate(); err != nil {
		return nil, fmt.Errorf("extractor: param check: %w", err)
	}
	return &ExtractorComponent{Param: p}, nil
}

// Inputs returns the parameter metadata. Matches the python
// Extractor._invoke kwargs plus the optional per-call llm_id
// override (python: args["llm_id"] path is implicit via
// self.chat_mdl; the Go port exposes it explicitly).
func (c *ExtractorComponent) Inputs() map[string]string {
	return map[string]string{
		"chunks":        "List of map[string]any from upstream Tokenizer. Each entry must carry a string 'text' (or 'content_with_weight') field. Optional — when absent the LLM is called once with the resolved args.",
		"prompt":        "Optional user prompt template. Falls back to Param.Prompt when absent.",
		"llm_id":        "Optional per-call LLM id override. Falls back to Param.LLMID when absent.",
		"system_prompt": "Optional per-call system prompt override. Falls back to Param.SystemPrompt.",
		"sys_prompt":    "Canvas alias for system_prompt.",
	}
}

// Outputs returns the public surface downstream ingestion
// consumers can wire into. Mirrors schema.ExtractorOutputs.
//
//	chunks         []map[string]any — input chunks, each augmented
//	                                 with field_name=<LLM result>.
//	                                 When the input chunks list is
//	                                 absent, the slice contains a
//	                                 single map with the same shape.
//	output_format  string          — always "chunks". Parity with
//	                                 python set_output contract.
//	_ERROR         string          — populated on a short-circuit
//	                                 error (matches python
//	                                 set_output("_ERROR", ...)).
func (c *ExtractorComponent) Outputs() map[string]string {
	return map[string]string{
		"chunks":        "Extraction results — input chunks (or a single-element slice when no chunks were supplied), each enriched with field_name=<LLM response>.",
		"output_format": "Always \"chunks\". Parity marker for downstream consumers.",
		"_ERROR":        "Optional short-circuit error message (reserved for the future TOC branch and other error paths).",
	}
}

// extractorChatInvoker is the seam the Extractor uses to dispatch
// its chat call. The production implementation
// (einoExtractorChatInvoker below) mirrors
// internal/agent/component/llm.go:einoChatInvoker — same factory,
// same driver resolution, but kept self-contained so the
// ingestion package does NOT pull in agent/component for a
// one-method interface.
//
// Tests swap the package-level defaultExtractorChatInvoker to inject a
// canned-response stub (see SetExtractorChatInvoker and the test
// helpers in extractor_test.go). This is the testability seam the
// Phase 2.5 spec calls out as a hard rule.
type extractorChatInvoker interface {
	Chat(ctx context.Context, req extractorChatRequest) (*extractorChatResponse, error)
}

// extractorChatRequest is the minimal surface the Extractor needs
// to dispatch a chat call. Driver is the provider key
// (e.g. "openai"); ModelName is the model id alone or composite
// "model@provider". APIKey / BaseURL are passed through so the
// driver can authenticate without re-reading the tenant config.
type extractorChatRequest struct {
	Driver      string
	ModelName   string
	APIKey      string
	BaseURL     string
	Messages    []eschema.Message
	Temperature *float32
}

// extractorChatResponse holds the LLM's text answer. Token /
// stopped flags are not consumed by the Extractor yet, so they
// remain optional / 0-valued.
type extractorChatResponse struct {
	Content string
}

// extractorChatInvokerMu guards defaultExtractorChatInvoker swaps.
var extractorChatInvokerMu sync.RWMutex

// defaultExtractorChatInvoker is the package-level seam. Production
// uses einoExtractorChatInvoker; tests inject a stub.
var defaultExtractorChatInvoker extractorChatInvoker = &einoExtractorChatInvoker{}

var extractorChatTargetResolverMu sync.RWMutex

// extractorChatTargetResolverOverride is a narrow test seam for
// integration tests that need to supply real credentials without
// teaching the production Extractor a tenant-credential lookup path.
// When set, resolveExtractorChatTarget consults it first.
var extractorChatTargetResolverOverride func(llmID string) (driver, modelName, apiKey, baseURL string, ok bool)

// SetExtractorChatInvoker swaps the package-level chat invoker
// for tests. Pass nil to restore the default. Concurrent-safe.
func SetExtractorChatInvoker(inv extractorChatInvoker) {
	extractorChatInvokerMu.Lock()
	defer extractorChatInvokerMu.Unlock()
	defaultExtractorChatInvoker = inv
}

// SetExtractorChatTargetResolverOverride swaps the package-level
// llm_id target resolver override for tests. Pass nil to restore
// the default split-only resolver. Concurrent-safe.
func SetExtractorChatTargetResolverOverride(fn func(llmID string) (driver, modelName, apiKey, baseURL string, ok bool)) {
	extractorChatTargetResolverMu.Lock()
	defer extractorChatTargetResolverMu.Unlock()
	extractorChatTargetResolverOverride = fn
}

func getExtractorChatTargetResolverOverride() func(llmID string) (driver, modelName, apiKey, baseURL string, ok bool) {
	extractorChatTargetResolverMu.RLock()
	defer extractorChatTargetResolverMu.RUnlock()
	return extractorChatTargetResolverOverride
}

// getExtractorChatInvoker returns the current default invoker.
func getExtractorChatInvoker() extractorChatInvoker {
	extractorChatInvokerMu.RLock()
	defer extractorChatInvokerMu.RUnlock()
	if defaultExtractorChatInvoker == nil {
		return &einoExtractorChatInvoker{}
	}
	return defaultExtractorChatInvoker
}

// Standalone calls use the catalog. Task calls bind through the dataset's
// authorized resolver in ExtractorComponent.call instead.
type einoExtractorChatInvoker struct{}

// Chat implements extractorChatInvoker for the production path.
func (e *einoExtractorChatInvoker) Chat(ctx context.Context, req extractorChatRequest) (*extractorChatResponse, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	driver, modelName := strings.TrimSpace(req.Driver), strings.TrimSpace(req.ModelName)
	if driver == "" {
		if bare, provider, ok := extractorDriverPair(modelName); ok {
			driver, modelName = strings.TrimSpace(provider), strings.TrimSpace(bare)
		}
	}
	if modelName == "" {
		return nil, fmt.Errorf("extractor: chat: model_name is required")
	}
	if driver == "" || strings.EqualFold(driver, "dummy") {
		return nil, fmt.Errorf("extractor: no driver for %q", driver)
	}
	catalog, err := dao.LoadModelProviderManager()
	if err != nil {
		return nil, fmt.Errorf("extractor: load providers: %w", err)
	}
	d, err := catalog.GetPreconfiguredDriver(driver, req.BaseURL)
	if err != nil {
		return nil, fmt.Errorf("extractor: resolve driver: %w", err)
	}
	apiKey := req.APIKey
	cfg := &models.APIConfig{APIKey: &apiKey}
	cm := models.NewChatModel(d, &modelName, cfg)
	wrapper := models.NewEinoChatModel(cm, nil)
	out, err := wrapper.Generate(ctx, toExtractorEinoMessages(req.Messages), extractorOptions(req.Temperature)...)
	if err != nil {
		return nil, err
	}
	return &extractorChatResponse{Content: out.Content}, nil
}

// extractorDriverPair is only used for direct, non-task driver calls.
// Task selectors, including explicit instances, are bound by the model service.
func extractorDriverPair(s string) (string, string, bool) {
	s = strings.TrimSpace(s)
	i := strings.LastIndexByte(s, '@')
	if i < 0 {
		return s, "", false
	}
	name, provider := s[:i], s[i+1:]
	if instance := strings.LastIndexByte(name, '@'); instance >= 0 {
		name = name[:instance]
	}
	return name, provider, true
}

// toExtractorEinoMessages converts eschema.Message → *eschema.Message
// for the eino bridge. The user / system / assistant roles pass
// through; multi-modal content is intentionally not propagated —
// extraction prompts are text-only today.
func toExtractorEinoMessages(msgs []eschema.Message) []*eschema.Message {
	out := make([]*eschema.Message, 0, len(msgs))
	for i := range msgs {
		m := msgs[i]
		role := m.Role
		if role == "" {
			role = eschema.User
		}
		out = append(out, &eschema.Message{
			Role:    role,
			Content: m.Content,
		})
	}
	return out
}

// extractorInputs is the post-Validation view of the upstream
// input map. Computed once at the top of Invoke so the rest of
// the function reads as straight-line code.
type extractorInputs struct {
	lang         string
	tenantID     string
	fieldName    string
	llmID        string
	systemPrompt string
	prompt       string
	chunks       []map[string]any
	current      map[string]any
	automatic    bool
	chat         model.ToolCallingChatModel
}

// resolveInputs overlays per-call inputs on top of the
// component's static Param. Missing keys fall back to the
// Param-level values; per-call values win on conflict (so a
// canvas can override LLM_ID at runtime). The python
// Extractor reads inputs directly from get_input_elements(); the
// Go port normalizes to extractorInputs once at the top so the
// rest of Invoke reads straight-line.
func (c *ExtractorComponent) resolveInputs(inputs map[string]any) (extractorInputs, error) {
	out := extractorInputs{
		fieldName:    c.Param.FieldName,
		llmID:        c.Param.LLMID,
		systemPrompt: c.Param.SystemPrompt,
		prompt:       c.Param.Prompt,
	}
	if inputs == nil {
		return out, nil
	}
	if v, ok := inputs["llm_id"].(string); ok && v != "" {
		out.llmID = v
	}
	if v, ok := inputs["prompt"].(string); ok && v != "" {
		out.prompt = v
	}
	if v, ok := inputs["system_prompt"].(string); ok && v != "" {
		out.systemPrompt = v
	} else if v, ok := inputs["sys_prompt"].(string); ok && v != "" {
		out.systemPrompt = v
	}
	for _, key := range extractorChunkInputOrder(inputs) {
		if chunks, ok := extractorChunkList(inputs[key]); ok {
			out.chunks = chunks
			break
		}
		if key == "chunks" || key == "json" {
			return out, fmt.Errorf("extractor: %s must be a list of chunks", key)
		}
	}
	return out, nil
}

func extractorChunkInputOrder(inputs map[string]any) []string {
	order := make([]string, 0, len(inputs))
	for _, preferred := range []string{"chunks", "json"} {
		if _, ok := inputs[preferred]; ok {
			order = append(order, preferred)
		}
	}
	var extra []string
	for key := range inputs {
		if key == "chunks" || key == "json" {
			continue
		}
		extra = append(extra, key)
	}
	sort.Strings(extra)
	order = append(order, extra...)
	return order
}

func extractorChunkList(v any) ([]map[string]any, bool) {
	switch list := v.(type) {
	case []map[string]any:
		out := make([]map[string]any, len(list))
		for i := range list {
			out[i] = maps.Clone(list[i])
		}
		return out, true
	case []any:
		out := make([]map[string]any, 0, len(list))
		for _, item := range list {
			m, ok := item.(map[string]any)
			if !ok {
				return nil, false
			}
			out = append(out, maps.Clone(m))
		}
		return out, true
	default:
		return nil, false
	}
}

// Invoke performs LLM-based extraction. Inputs:
//
//	chunks         (optional, []map[string]any) — upstream chunks; each must
//	                                            carry a string "text".
//	prompt         (optional, string)            — overrides Param.Prompt.
//	system_prompt  (optional, string)            — overrides Param.SystemPrompt.
//	llm_id         (optional, string)            — overrides Param.LLMID.
//
// Outputs:
//
//	chunks        ([]map[string]any) — input chunks augmented with
//	                                  field_name=<LLM result>. When
//	                                  the input list is empty, the
//	                                  slice contains a single map.
//	output_format (string)          — always "chunks".
//	_ERROR        (string, reserved) — populated when the component
//	                                  short-circuits with an error.
//	_created_time, _elapsed_time    — stamped by the canvas framework
//	                                 (realComponentBody), not here.
func (c *ExtractorComponent) Invoke(ctx context.Context, db *gorm.DB, inputs map[string]any) (map[string]any, error) {
	if err := c.Param.Validate(); err != nil {
		return nil, fmt.Errorf("extractor: %w", err)
	}
	in, err := c.resolveInputs(inputs)
	if err != nil {
		return nil, err
	}
	in.lang = globals.GlobalOrInput(ctx, inputs, "lang", "")
	common.Debug("extractor stage", zap.String("component", componentNameExtractor), zap.Int("input_chunks", len(in.chunks)))
	if in.fieldName == "toc" {
		// TODO(parity-gap): _build_TOC is not ported yet — surface
		// a clear error rather than silently emitting empty chunks.
		return nil, fmt.Errorf("extractor: field_name %q requires the TOC prompt generator which is not yet ported to Go", "toc")
	}

	if err := runtime.WithTimeout(ctx, extractorTimeout, func(timeoutCtx context.Context) error {
		if len(in.chunks) == 0 {
			if in.fieldName == "" {
				in.chunks = []map[string]any{}
				return nil
			}
			ans, err := c.call(timeoutCtx, db, in, "")
			if err != nil {
				return err
			}
			in.chunks = []map[string]any{{in.fieldName: ans}}
			return nil
		}
		if err := c.runAutoTags(timeoutCtx, db, in); err != nil {
			return err
		}
		if err := c.enrichChunks(timeoutCtx, db, &in); err != nil {
			return err
		}
		for i, chunk := range in.chunks {
			text := getChunkText(chunk)
			if in.fieldName != "" {
				in.current = chunk
				answer, err := c.call(timeoutCtx, db, in, text)
				if err != nil {
					return fmt.Errorf("chunk %d: %w", i, err)
				}
				chunk[in.fieldName] = answer
			}
		}
		return nil
	}); err != nil {
		return nil, fmt.Errorf("extractor: %w", err)
	}
	common.Debug("extractor stage", zap.String("component", componentNameExtractor), zap.Int("output_chunks", len(in.chunks)))
	// Run-level metadata (name, tenant_id, kb_id, ...) is read by
	// downstream components from the workflow-wide CanvasState.Globals
	// bag (seeded at pipeline start), so it is not re-emitted here.
	return map[string]any{
		"chunks":        in.chunks,
		"output_format": "chunks",
	}, nil
}

// Bind once before starting parallel calls. Neither a failed lookup nor an
// inactive registration may use the standalone driver or a different model.
func (in *extractorInputs) bind(ctx context.Context, db *gorm.DB) error {
	scope, ok := ctx.Value(taskDocumentKey{}).(taskDocument)
	if !ok || in.chat != nil {
		return nil
	}
	if scope.resolve == nil {
		return errors.New("extractor: no tenant model resolver")
	}
	_, kb, err := lookupDocument(ctx, db, scope.documentID)
	if err != nil {
		return err
	}
	in.tenantID = kb.TenantID
	in.chat, err = scope.resolve(ctx, db, kb.TenantID, in.llmID)
	if err != nil {
		return err
	}
	if in.chat == nil {
		return errors.New("extractor: tenant chat model unavailable")
	}
	return nil
}

func extractorOptions(temperature *float32) []model.Option {
	if temperature == nil {
		return nil
	}
	return []model.Option{model.WithTemperature(*temperature)}
}

// A provider can put credentials and the entire prompt in its error text.
// Keep the cause for errors.Is, but never publish that text to the task.
type extractorModelError struct{ cause error }

func (e *extractorModelError) Error() string { return "extractor: model invocation failed" }
func (e *extractorModelError) Unwrap() error { return e.cause }

var terminalExtractorError = regexp.MustCompile(`(?i)\b(?:400|401|403|404|405|422)\b|invalid api key|unauthorized|authentication failed|forbidden|model not found|bad request|content filter|no driver|model_name is required|resolve driver`)

func retryExtractorError(err error) bool {
	return err == nil || (!errors.Is(err, context.Canceled) && !errors.Is(err, context.DeadlineExceeded) && !terminalExtractorError.MatchString(err.Error()))
}

func (c *ExtractorComponent) call(ctx context.Context, db *gorm.DB, in extractorInputs, chunkText string) (any, error) {
	if err := in.bind(ctx, db); err != nil {
		return nil, err
	}
	var req extractorChatRequest
	if in.automatic {
		temperature := float32(0.2)
		req.Temperature = &temperature
		// Automatic prompts already contain user data, never expand it again.
		req.Messages = []eschema.Message{{Role: eschema.System, Content: in.systemPrompt}, {Role: eschema.User, Content: in.prompt}}
	} else {
		req.Messages = buildExtractorMessages(in.systemPrompt, in.prompt, chunkText, in.chunks, in.current)
	}
	if in.chat == nil {
		req.Driver, req.ModelName, req.APIKey, req.BaseURL = resolveExtractorChatTarget(in.llmID)
	}
	var raw string
	err := common.RetryWithBackoff(ctx, common.DefaultRetryMax, common.DefaultRetryDelay, func() error {
		if in.chat != nil {
			msg, err := in.chat.Generate(ctx, toExtractorEinoMessages(req.Messages), extractorOptions(req.Temperature)...)
			if err != nil {
				return err
			}
			if msg == nil {
				return errors.New("extractor: no model response")
			}
			raw = msg.Content
			return nil
		}
		resp, err := getExtractorChatInvoker().Chat(ctx, req)
		if err != nil {
			return err
		}
		if resp == nil {
			return errors.New("extractor: no model response")
		}
		raw = resp.Content
		return nil
	}, retryExtractorError)
	if err != nil {
		return nil, &extractorModelError{cause: err}
	}
	raw = visibleExtractorAnswer(raw)
	if !in.automatic {
		if parsed, ok := tryParseJSONObject(raw); ok {
			return parsed, nil
		}
	}
	return raw, nil
}

func visibleExtractorAnswer(raw string) string {
	raw = strings.TrimSpace(raw)
	var prefix string
	for first := true; strings.Contains(raw, "</think>"); first = false {
		if json.Valid([]byte(raw)) {
			break
		}
		if _, ok := tryParseJSONObject(raw); ok {
			break
		}
		before, after, _ := strings.Cut(raw, "</think>")
		if first {
			if front, _, ok := strings.Cut(before, "<think>"); ok {
				prefix = front
			}
		}
		raw = strings.TrimSpace(after)
		if prefix != "" {
			raw = after
		}
	}
	return strings.TrimSpace(prefix + raw)
}

// resolveExtractorChatTarget handles standalone calls without task credentials.
func resolveExtractorChatTarget(llmID string) (driver, modelName, apiKey, baseURL string) {
	if override := getExtractorChatTargetResolverOverride(); override != nil {
		if driver, modelName, apiKey, baseURL, ok := override(llmID); ok {
			return driver, modelName, apiKey, baseURL
		}
	}
	if llmID == "" {
		return "", "", "", ""
	}
	modelName = llmID
	if bare, provider, ok := extractorDriverPair(llmID); ok {
		modelName = bare
		driver = strings.ToLower(provider)
	}
	return driver, modelName, "", ""
}

// The legacy canvas reference points to all incoming chunks. Bare field
// names are local to the current row. Expand both only in the original
// templates, so user content containing braces is never evaluated twice.
var extractorPlaceholder = regexp.MustCompile(`\{(?:[a-zA-Z_][a-zA-Z_0-9]*|[^{}@\s]+:[^{}@\s]+@(?:chunks|text|markdown))\}`)

func substitutePromptPlaceholders(prompt string, chunks []map[string]any) string {
	var values []string
	for _, chunk := range chunks {
		if text := getChunkText(chunk); text != "" {
			values = append(values, text)
		}
	}
	if len(values) == 0 {
		return prompt
	}
	joined := strings.Join(values, "\n\n")
	return extractorPlaceholder.ReplaceAllStringFunc(prompt, func(token string) string {
		if strings.HasSuffix(token, "@chunks}") {
			return joined
		}
		return token
	})
}

func buildExtractorMessages(system, prompt, chunkText string, chunks []map[string]any, current ...map[string]any) []eschema.Message {
	var row map[string]any
	if len(current) > 0 {
		row = current[0]
	}
	usedText := false
	expand := func(token string) string {
		key := token[1 : len(token)-1]
		if strings.HasSuffix(key, "@chunks") {
			result := substitutePromptPlaceholders(token, chunks)
			if result != token {
				usedText = true
			}
			return result
		}
		if strings.Contains(key, "@") {
			usedText = true
			return chunkText
		}
		v, ok := row[key]
		if key == "text" || key == "chunks" || key == "content_with_weight" {
			if !ok {
				v = chunkText
			}
			if text, ok := v.(string); ok && strings.TrimSpace(text) != "" {
				usedText = true
			}
		} else if !ok {
			return token
		}
		if text, ok := v.(string); ok {
			return text
		}
		data, err := json.Marshal(v)
		if err != nil {
			return token
		}
		return string(data)
	}
	out := make([]eschema.Message, 0, 2)
	if system != "" {
		out = append(out, eschema.Message{Role: eschema.System, Content: extractorPlaceholder.ReplaceAllStringFunc(system, expand)})
	}
	user := extractorPlaceholder.ReplaceAllStringFunc(prompt, expand)
	if !usedText && chunkText != "" {
		if user != "" {
			user += "\n\n"
		}
		user += chunkText
	}
	if user == "" {
		user = " "
	}
	return append(out, eschema.Message{Role: eschema.User, Content: user})
}

// tryParseJSONObject tries to parse s as a JSON object. Returns
// (parsed, true) on success; (nil, false) on parse error or when
// s is not a JSON object. Trims common markdown code fences
// (```json ... ```) before parsing.
func tryParseJSONObject(s string) (map[string]any, bool) {
	trimmed := strings.TrimSpace(s)
	// Strip a single ``` fence pair if present.
	if strings.HasPrefix(trimmed, "```") {
		if idx := strings.Index(trimmed, "\n"); idx >= 0 {
			trimmed = trimmed[idx+1:]
		}
		if strings.HasSuffix(trimmed, "```") {
			trimmed = trimmed[:len(trimmed)-3]
		}
		trimmed = strings.TrimSpace(trimmed)
	}
	var out map[string]any
	if err := json.Unmarshal([]byte(trimmed), &out); err != nil {
		return nil, false
	}
	if out == nil {
		return nil, false
	}
	// An empty object carries no information the caller can act on;
	// surface as "could not extract" so downstream code can route
	// it to the same fallback it would use for malformed text.
	if len(out) == 0 {
		return nil, false
	}
	return out, true
}

// init registers Extractor under CategoryIngestion (per plan §4
// Phase 2.5). Metadata is derived from the Inputs()/Outputs()
// methods on ExtractorComponent so the API layer (Phase 4) can
// enumerate the catalog without instantiating the component.
func init() {
	c := &ExtractorComponent{}
	runtime.MustRegister(componentNameExtractor, runtime.CategoryIngestion,
		func(_ string, params map[string]any) (runtime.Component, error) {
			return NewExtractorComponent(params)
		},
		runtime.Metadata{
			Version: "1.0.0",
			Inputs:  c.Inputs(),
			Outputs: c.Outputs(),
		})
}
