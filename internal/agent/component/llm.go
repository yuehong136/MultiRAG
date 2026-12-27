// Package component — LLM (Phase 2 P0, plan §2.11.3 row 5).
//
// One-shot LLM call. Reads system_prompt + user_prompt, dispatches to a
// chat model, and returns the assistant's content with response metadata.
//
// Model invocation is abstracted behind a small ChatInvoker interface so
// tests can inject a stub without touching the network. The default
// ChatInvoker is built around models.NewEinoChatModel so production paths
// flow through the eino bridge (plan §2.11.6 D1).
package component

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"regexp"
	"slices"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/cloudwego/eino/components/model"
	"gorm.io/gorm"

	"github.com/cloudwego/eino/schema"

	"multirag/internal/agent/component/prompts"
	"multirag/internal/agent/runtime"
	"multirag/internal/entity/models"
	"multirag/internal/tokenizer"

	"go.uber.org/zap"
	"multirag/internal/common"
)

// LLMComponent is a one-shot chat call.
type LLMComponent struct {
	param LLMParam
}

// LLMParam captures the (resolved) DSL parameters for an LLM node.
type LLMParam struct {
	ModelID      string
	SystemPrompt string
	UserPrompt   string
	Temperature  *float64
	MaxTokens    *int
	JSONOutput   bool
	Thinking     string

	// Driver is the provider driver to use (e.g. "openai", "dummy"). When
	// empty, the default ChatInvoker will look up a driver from ModelID
	// (e.g. by attempting NewDummyModel for unknown providers).
	Driver string

	// APIKey overrides the default empty key. Tests may set this; prod
	// reads it from env / secret store at higher layers.
	APIKey string

	// BaseURL overrides the driver default endpoint (e.g. to point the
	// "openai" driver at a third-party gateway). Empty defers to the
	// driver's built-in default URL.
	BaseURL                  string
	TopP                     *float64
	PresencePenalty          *float64
	FrequencyPenalty         *float64
	Cite                     bool
	MessageHistoryWindowSize int
	OutputStructure          map[string]any
	MaxRetries               int
	DelayAfterError          time.Duration
	VisualFiles              []string
}

// LLMInput is the resolved input map the factory / Invoke expects.
type LLMInput struct {
	ModelID      string
	SystemPrompt string
	UserPrompt   string
	Temperature  *float64
	MaxTokens    *int
	JSONOutput   bool
	Thinking     string
	Driver       string
	APIKey       string
}

// LLMOutput mirrors the outputs map (per plan §2.11.3 row 5):
//
//	"content" string, "model" string, "stopped" bool, "tokens" int
//
// JSONOutput=true additionally populates "json" (map[string]any) when the
// content parses as a JSON object.
type LLMOutput struct {
	Content string
	Model   string
	Stopped bool
	Tokens  int
}

// ChatInvoker is the abstraction the LLM component uses to talk to a
// chat model. The default implementation lives in this file; tests can
// override the package-level defaultChatInvoker to inject a stub.
type ChatInvoker interface {
	Invoke(ctx context.Context, db *gorm.DB, req ChatInvokeRequest) (*ChatInvokeResponse, error)
}

// ChatInvokeRequest is the minimal surface the LLM component needs to
// dispatch a chat call. Driver / APIKey / ModelName are kept here so the
// invoker can wire the right provider without the component caring.
type ChatInvokeRequest struct {
	// Set only for direct, untransformed terminal answers. Auxiliary model
	// calls (summaries, grounding, structured retries) never inherit this.
	emit             runtime.MessageEmitter
	Thinking         string
	Driver           string
	ModelName        string
	APIKey           string
	BaseURL          string
	Messages         []schema.Message
	Temperature      *float64
	MaxTokens        *int
	TopP             *float64
	PresencePenalty  *float64
	FrequencyPenalty *float64
}

// ChatInvokeResponse mirrors what the LLM component writes to its outputs.
type ChatInvokeResponse struct {
	Content  string
	Thinking string
	Model    string
	Stopped  bool
	Tokens   int
}

// defaultChatInvokerMu guards defaultChatInvoker swaps during tests.
var defaultChatInvokerMu sync.RWMutex

// defaultChatInvoker is the production ChatInvoker. Replaced in tests.
var defaultChatInvoker ChatInvoker = &einoChatInvoker{}

// SetDefaultChatInvoker swaps the package-level ChatInvoker (test helper).
// Pass nil to restore the default. Concurrent-safe.
func SetDefaultChatInvoker(inv ChatInvoker) {
	defaultChatInvokerMu.Lock()
	defer defaultChatInvokerMu.Unlock()
	defaultChatInvoker = inv
}

// getDefaultChatInvoker returns the current default ChatInvoker.
func getDefaultChatInvoker() ChatInvoker {
	defaultChatInvokerMu.RLock()
	defer defaultChatInvokerMu.RUnlock()
	if defaultChatInvoker == nil {
		return &einoChatInvoker{}
	}
	return defaultChatInvoker
}

// ModelResolver resolves an already authorized tenant model in the request context.
// DSL parameters never supply credentials or a provider endpoint.
type ModelResolver func(context.Context, *gorm.DB, string) (model.ToolCallingChatModel, error)
type modelResolverContextKey struct{}
type chatInvokerContextKey struct{}

func WithModelResolver(ctx context.Context, resolve ModelResolver) context.Context {
	return context.WithValue(ctx, modelResolverContextKey{}, resolve)
}

func WithChatInvoker(ctx context.Context, invoker ChatInvoker) context.Context {
	return context.WithValue(ctx, chatInvokerContextKey{}, invoker)
}

func chatInvokerFor(ctx context.Context) ChatInvoker {
	if invoker, ok := ctx.Value(chatInvokerContextKey{}).(ChatInvoker); ok && invoker != nil {
		return invoker
	}
	return getDefaultChatInvoker()
}

func resolveChatModel(ctx context.Context, db *gorm.DB, modelID string) (model.ToolCallingChatModel, error) {
	resolve, ok := ctx.Value(modelResolverContextKey{}).(ModelResolver)
	if !ok || resolve == nil {
		return nil, fmt.Errorf("authorized model resolver: %w", ErrNotImplemented)
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	modelID = strings.TrimSpace(modelID)
	if modelID == "" {
		return nil, &ParamError{Field: "model_id", Reason: "required"}
	}
	resolved, err := resolve(ctx, db, modelID)
	if err != nil {
		return nil, err
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if resolved == nil {
		return nil, fmt.Errorf("authorized model resolver returned no chat model")
	}
	return resolved, nil
}

type einoChatInvoker struct{}

func (e *einoChatInvoker) Invoke(ctx context.Context, db *gorm.DB, req ChatInvokeRequest) (*ChatInvokeResponse, error) {
	if req.Driver != "" || req.APIKey != "" || req.BaseURL != "" {
		return nil, fmt.Errorf("component: DSL provider credentials and endpoints are not accepted")
	}
	chatModel, err := resolveChatModel(ctx, db, req.ModelName)
	if err != nil {
		return nil, err
	}
	if chatModel == nil {
		return nil, fmt.Errorf("component: resolved model is nil")
	}
	window := 0
	if configured, ok := chatModel.(interface{ ContextWindow() int }); ok {
		window = configured.ContextWindow()
	}
	req.Messages, err = fitLLMMessages(req.Messages, window)
	if err != nil {
		return nil, err
	}
	options := thinkingOptions(req.Thinking)
	if req.Temperature != nil {
		options = append(options, model.WithTemperature(float32(*req.Temperature)))
	}
	if req.TopP != nil {
		options = append(options, model.WithTopP(float32(*req.TopP)))
	}
	if req.MaxTokens != nil {
		options = append(options, model.WithMaxTokens(*req.MaxTokens))
	}
	var out *schema.Message
	if req.emit != nil {
		out, err = streamModelAnswer(ctx, chatModel, toEinoMessages(req.Messages), req.emit, options...)
	} else {
		out, err = chatModel.Generate(ctx, toEinoMessages(req.Messages), options...)
	}
	if err != nil {
		return nil, err
	}
	if out == nil {
		return nil, fmt.Errorf("component: model returned no response")
	}
	resp := &ChatInvokeResponse{Content: out.Content, Thinking: out.ReasoningContent, Model: req.ModelName, Stopped: true}
	if out.ResponseMeta != nil && out.ResponseMeta.Usage != nil {
		resp.Tokens = out.ResponseMeta.Usage.TotalTokens
	}
	return resp, nil
}

// streamModelAnswer drains the existing Eino reader exactly once. The same
// chunks feed the live consumer and the completed component value, including
// structured tool calls and token metadata. Closing also cancels the driver.
func streamModelAnswer(ctx context.Context, chat model.ToolCallingChatModel, input []*schema.Message, emit runtime.MessageEmitter, opts ...model.Option) (*schema.Message, error) {
	reader, err := chat.Stream(ctx, input, opts...)
	if err != nil {
		return nil, err
	}
	if reader == nil {
		return nil, fmt.Errorf("model returned no stream")
	}
	defer reader.Close()
	var chunks []*schema.Message
	for {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		msg, err := reader.Recv()
		if err == io.EOF {
			break
		}
		if err != nil {
			return nil, err
		}
		if msg == nil {
			continue
		}
		if msg.Role != "" && msg.Role != schema.Assistant {
			return nil, fmt.Errorf("unexpected model stream role")
		}
		if msg.Content != "" || msg.ReasoningContent != "" {
			if err := emit(msg.Content, msg.ReasoningContent); err != nil {
				return nil, err
			}
		}
		chunks = append(chunks, msg)
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if len(chunks) == 0 {
		return nil, fmt.Errorf("model returned no response")
	}
	return schema.ConcatMessages(chunks)
}

// fitLLMMessages runs after prompt expansion, history, files and retry text
// are assembled. Count textual parts without charging base64 image bytes.
func fitLLMMessages(messages []schema.Message, window int) ([]schema.Message, error) {
	if len(messages) == 0 || messages[len(messages)-1].Role != schema.User {
		return nil, fmt.Errorf("LLM requires a final user message")
	}
	costs := make([]tokenizer.MessageCost, len(messages))
	for i, msg := range messages {
		costs[i] = tokenizer.MessageCost{System: msg.Role == schema.System, Tokens: tokenizer.NumTokensFromString(msg.Content), Fixed: tokenizer.NumTokensFromString(msg.ReasoningContent)}
		if len(msg.ToolCalls) > 0 {
			data, err := json.Marshal(msg.ToolCalls)
			if err != nil {
				return nil, err
			}
			costs[i].Fixed += tokenizer.NumTokensFromString(string(data))
		}
		for _, part := range msg.UserInputMultiContent {
			if part.Type == schema.ChatMessagePartTypeText {
				costs[i].Tokens += tokenizer.NumTokensFromString(part.Text)
			}
		}
	}
	limits, err := tokenizer.MessageTokenLimits(costs, window, 0)
	if err != nil {
		return nil, err
	}
	fitted := make([]schema.Message, 0, len(messages))
	for i, msg := range messages {
		available := limits[i]
		if available < 0 {
			continue
		}
		if costs[i].Tokens > available {
			msg.Content = tokenizer.TrimContentToTokenLimit(msg.Content, available)
			available -= tokenizer.NumTokensFromString(msg.Content)
			parts := make([]schema.MessageInputPart, 0, len(msg.UserInputMultiContent))
			for _, part := range msg.UserInputMultiContent {
				if part.Type == schema.ChatMessagePartTypeText {
					part.Text = tokenizer.TrimContentToTokenLimit(part.Text, available)
					if part.Text == "" {
						continue
					}
					available -= tokenizer.NumTokensFromString(part.Text)
				}
				parts = append(parts, part)
			}
			msg.UserInputMultiContent = parts
		}
		if strings.TrimSpace(msg.Content) == "" && len(msg.UserInputMultiContent) == 0 {
			return nil, fmt.Errorf("LLM message empty after fitting context")
		}
		fitted = append(fitted, msg)
	}
	return fitted, nil
}

// toEinoMessages converts the LLM component's Message slice to eino's.
func toEinoMessages(msgs []schema.Message) []*schema.Message {
	if len(msgs) == 0 {
		return nil
	}
	out := make([]*schema.Message, 0, len(msgs))
	for i := range msgs {
		m := msgs[i]
		role := m.Role
		if role == "" {
			role = schema.User
		}
		parts := slices.Clone(m.UserInputMultiContent)
		for i := range parts {
			if source := parts[i].Image; source != nil {
				image := *source
				if source.URL != nil {
					location := *source.URL
					image.URL = &location
				}
				parts[i].Image = &image
			}
		}
		out = append(out, &schema.Message{Role: role, Content: m.Content, UserInputMultiContent: parts})
	}
	return out
}

// NewLLMComponent builds an LLMComponent from raw params.
func NewLLMComponent(p LLMParam) *LLMComponent {
	return &LLMComponent{param: p}
}

// Name returns the registered component name.
func (c *LLMComponent) Name() string { return "LLM" }

// Invoke runs the LLM and returns the output map.
func (c *LLMComponent) Invoke(ctx context.Context, db *gorm.DB, inputs map[string]any) (map[string]any, error) {
	if err := validateLLMOptions(inputs); err != nil {
		return nil, err
	}
	p := mergeLLMParam(c.param, inputs)
	if files, present := inputs["visual_files"]; present {
		var err error
		p.VisualFiles, err = visualFileValues(files)
		if err != nil {
			return nil, err
		}
	}
	if p.Driver != "" || p.APIKey != "" || p.BaseURL != "" {
		return nil, fmt.Errorf("DSL provider credentials and endpoints are not accepted")
	}
	if p.ModelID == "" {
		return nil, &ParamError{Field: "model_id", Reason: "required"}
	}
	if p.UserPrompt == "" && p.SystemPrompt == "" {
		return nil, &ParamError{Field: "user_prompt", Reason: "at least one of user_prompt or system_prompt must be set"}
	}
	// The Anthropic driver (and the openai chat-completions driver
	// when the system role is dropped) reject a system-only message
	// list with "messages is empty" / 400. v1 fixtures frequently
	// ship only a system prompt; fall back to using the system text
	// as the user message so the call still goes through. The
	// answer text in that case is the model continuing the
	// instruction in its reply slot, which is what the v1 fixtures
	// also expect.
	if p.UserPrompt == "" {
		p.UserPrompt = p.SystemPrompt
	}

	var err error
	promptCtx, attachmentText, images := promptAttachments(ctx, p.SystemPrompt, p.UserPrompt, p.VisualFiles)
	p.VisualFiles = images
	p.SystemPrompt, err = resolvePrompt(promptCtx, p.SystemPrompt)
	if err != nil {
		common.Warn("component: LLM: resolve system_prompt", zap.String("error_type", fmt.Sprintf("%T", err)))
		return nil, fmt.Errorf("LLM system prompt: %w", err)
	}
	p.UserPrompt, err = resolvePrompt(promptCtx, p.UserPrompt)
	if err != nil {
		common.Warn("component: LLM: resolve user_prompt", zap.String("error_type", fmt.Sprintf("%T", err)))
		return nil, fmt.Errorf("LLM user prompt: %w", err)
	}
	p.UserPrompt = appendUploadText(p.UserPrompt, attachmentText)
	if p.Cite {
		p.SystemPrompt = injectCitationPrompt(p.SystemPrompt)
	}
	msgs := buildMessagesWithImages(p.SystemPrompt, p.UserPrompt, p.VisualFiles)
	if p.MessageHistoryWindowSize > 0 {
		if state, _, _ := runtime.GetStateFromContext[*runtime.CanvasState](ctx); state != nil {
			msgs = prependHistory(msgs, state.PriorHistorySnapshot(), p.MessageHistoryWindowSize)
		}
	}
	inv := chatInvokerFor(ctx)
	if p.MaxRetries > 0 || p.DelayAfterError > 0 {
		delay := p.DelayAfterError
		if delay <= 0 {
			delay = retryInvokerBackoff
		}
		inv = newRetryInvoker(unwrapChatInvoker(inv), p.MaxRetries, delay)
	}
	request := ChatInvokeRequest{
		ModelName: p.ModelID, Messages: msgs, Thinking: p.Thinking,
		Temperature: p.Temperature, TopP: p.TopP, MaxTokens: p.MaxTokens,
		PresencePenalty: p.PresencePenalty, FrequencyPenalty: p.FrequencyPenalty,
	}
	if !p.JSONOutput && p.OutputStructure == nil {
		request.emit = runtime.MessageEmitterFromContext(ctx)
	}
	resp, err := inv.Invoke(ctx, db, request)
	if err != nil {
		return nil, fmt.Errorf("component: LLM.Invoke: %w", err)
	}
	if resp == nil {
		return nil, fmt.Errorf("component: LLM: model returned no response")
	}

	content := resp.Content
	if p.JSONOutput || p.OutputStructure != nil {
		content = cleanFormattedAnswer(content)
	}
	var structured map[string]any
	if p.OutputStructure != nil {
		var matched bool
		structured, matched = matchOutputStructure(content, p.OutputStructure)
		if !matched {
			request.Messages = buildStructuredRetryMessages(msgs, p.OutputStructure, content)
			retry, retryErr := inv.Invoke(ctx, db, request)
			if retryErr != nil {
				return nil, fmt.Errorf("LLM structured output retry: %w", retryErr)
			}
			if retry == nil {
				return nil, fmt.Errorf("LLM structured output retry returned no response")
			}
			content = cleanFormattedAnswer(retry.Content)
			structured, matched = matchOutputStructure(content, p.OutputStructure)
			if !matched {
				common.Warn("component: LLM: output_structure missing after retry")
				return nil, fmt.Errorf("LLM structured output is missing requested fields")
			}
			resp = retry
		}
	}
	out := BeOutput(content)
	out["thinking"], out["model"], out["stopped"], out["tokens"] = resp.Thinking, resp.Model, resp.Stopped, resp.Tokens
	if structured != nil {
		out["structured"] = structured
	}
	if p.JSONOutput {
		if object, ok := matchOutputStructure(content, nil); ok {
			out["json"] = object
		} else {
			common.Warn("component: LLM: json_output=true but content is not valid JSON")
		}
	}
	return out, nil
}

// Stream frames one complete response followed by a completion marker.
func (c *LLMComponent) Stream(ctx context.Context, db *gorm.DB, inputs map[string]any) (<-chan map[string]any, error) {
	out := make(chan map[string]any, 2)
	go func() {
		defer close(out)
		if ctx.Err() != nil {
			return
		}
		result, err := c.Invoke(ctx, db, inputs)
		if ctx.Err() != nil {
			return
		}
		if err != nil {
			out <- map[string]any{"error": err.Error()}
			return
		}
		out <- result
		out <- map[string]any{"done": true, "model": result["model"]}
	}()
	return out, nil
}

// Inputs returns parameter metadata for tooling.
func (c *LLMComponent) Inputs() map[string]string {
	return map[string]string{
		"model_id":          "Authorized tenant model ID",
		"system_prompt":     "Optional system prompt prepended to the conversation",
		"user_prompt":       "User prompt; supports {{cpn_id@param}} references resolved by the canvas engine",
		"thinking":          "Reasoning mode: enabled, disabled or provider default.",
		"temperature":       "Sampling temperature (0.0-2.0). Optional.",
		"top_p":             "Optional nucleus sampling cutoff between 0 and 1.",
		"presence_penalty":  "Presence penalty supplied to the configured chat invoker.",
		"frequency_penalty": "Frequency penalty supplied to the configured chat invoker.",
		"visual_files":      "Inline image data URIs for an authorized model that accepts images.",
		"cite":              "Append citation instructions to the system prompt. Defaults to true.",
		"output_structure":  "Expected top-level JSON keys.",
		"max_tokens":        "Maximum tokens to generate. Optional.",
		"json_output":       "If true, attempt to JSON-parse \"content\" into \"json\" output key.",
		"driver":            "Provider driver name (openai, anthropic, …). Resolved by the authorized tenant model.",
		"api_key":           "Unsupported: credentials come from saved tenant models.",
	}
}

// Outputs returns output metadata.
func (c *LLMComponent) Outputs() map[string]string {
	return map[string]string{
		"content":  "Assistant text response",
		"thinking": "Model reasoning, when available.",
		"model":    "Model identifier echoed back (sanity check)",
		"stopped":  "True if the model finished naturally",
		"tokens":   "Reported token count (0 when not reported by the driver)",
		"json":     "When json_output=true and content parses as a JSON object, the parsed map",
	}
}

// buildMessages assembles a system + user message sequence. Order:
// system first (if set), then user.
func buildMessages(system, user string) []schema.Message {
	out := make([]schema.Message, 0, 2)
	if system != "" {
		out = append(out, schema.Message{Role: schema.System, Content: system})
	}
	if user != "" {
		out = append(out, schema.Message{Role: schema.User, Content: user})
	}
	return out
}

var dataImagePattern = regexp.MustCompile(`data:image/[a-zA-Z0-9.+-]+;base64,[a-zA-Z0-9+/]+={0,2}`)

func thinkingOptions(thinking string) []model.Option {
	if thinking == "enabled" || thinking == "disabled" {
		return []model.Option{models.WithThinking(thinking == "enabled")}
	}
	return nil
}

// promptAttachments keeps the shared canvas immutable. Explicit references
// see just the text values. Images use the multimodal channel exactly once.
func promptAttachments(ctx context.Context, system, user string, visual []string) (context.Context, string, []string) {
	state, _, _ := runtime.GetStateFromContext[*runtime.CanvasState](ctx)
	if state == nil {
		return ctx, "", visual
	}
	var texts []string
	images := slices.Clone(visual)
	collect := func(value string) {
		if strings.HasPrefix(value, "data:image/") {
			if !slices.Contains(images, value) {
				images = append(images, value)
			}
		} else if value != "" {
			texts = append(texts, value)
		}
	}
	switch files := state.GetSys("files").(type) {
	case []any:
		for _, f := range files {
			if s, ok := f.(string); ok {
				collect(s)
			}
		}
	case []string:
		for _, f := range files {
			collect(f)
		}
	}
	needsFiles := func(template string) bool {
		return slices.Contains(runtime.ExtractRefs(template), "sys.files") || (runtime.ContainsJinjaSyntax(template) && strings.Contains(template, "sys.files"))
	}
	if needsFiles(system) || needsFiles(user) {
		view := runtime.NewCanvasState("", "")
		view.Outputs = state.Snapshot()
		view.Sys, view.Env, view.Globals = state.SnapshotNamespaces()
		view.SetSys("files", texts)
		return runtime.WithState(ctx, view), "", images
	}
	return ctx, strings.Join(texts, "\n\n"), images
}

func appendUploadText(user, text string) string {
	if text == "" {
		return user
	}
	if user == "" {
		return text
	}
	return user + "\n\n" + text
}

func visualFileValues(raw any) ([]string, error) {
	if raw == nil {
		return nil, nil
	}
	var values []string
	if text, ok := raw.(string); ok {
		values = []string{text}
	} else {
		var ok bool
		values, ok = sliceFrom(map[string]any{"visual_files": raw}, "visual_files")
		if !ok {
			return nil, &ParamError{Field: "visual_files", Reason: "expected inline image data"}
		}
	}
	seen := make(map[string]bool)
	var images []string
	for _, value := range values {
		for _, image := range dataImagePattern.FindAllString(value, -1) {
			if !seen[image] {
				images = append(images, image)
				seen[image] = true
			}
		}
	}
	if len(images) == 0 && strings.TrimSpace(strings.Join(values, "")) != "" {
		return nil, &ParamError{Field: "visual_files", Reason: "expected inline image data URIs"}
	}
	return images, nil
}

func buildMessagesWithImages(system, user string, images []string) []schema.Message {
	messages := buildMessages(system, user)
	if len(images) == 0 {
		return messages
	}
	parts := make([]schema.MessageInputPart, 0, 1+len(images))
	if user != "" {
		messages = messages[:len(messages)-1]
		parts = append(parts, schema.MessageInputPart{Type: schema.ChatMessagePartTypeText, Text: user})
	}
	for _, location := range images {
		parts = append(parts, schema.MessageInputPart{
			Type:  schema.ChatMessagePartTypeImageURL,
			Image: &schema.MessageInputImage{MessagePartCommon: schema.MessagePartCommon{URL: &location}},
		})
	}
	return append(messages, schema.Message{Role: schema.User, UserInputMultiContent: parts})
}

// cleanFormattedAnswer handles model wrappers only for structured output.
// A valid JSON string may itself contain a fence or a closing think tag.
func cleanFormattedAnswer(content string) string {
	if json.Valid([]byte(content)) {
		return content
	}
	if end := strings.LastIndex(content, "</think>"); end >= 0 {
		content = content[end+len("</think>"):]
	}
	const fence = "```json"
	if start := strings.Index(content, fence); start >= 0 {
		content = strings.TrimSuffix(strings.TrimSpace(content[start+len(fence):]), "```")
	}
	return strings.TrimSpace(content)
}

func matchOutputStructure(content string, expected map[string]any) (map[string]any, bool) {
	var parsed map[string]any
	decoder := json.NewDecoder(strings.NewReader(content))
	decoder.UseNumber()
	if decoder.Decode(&parsed) != nil || parsed == nil || !errors.Is(decoder.Decode(new(any)), io.EOF) {
		return nil, false
	}
	for key := range expected {
		if _, ok := parsed[key]; !ok {
			return nil, false
		}
	}
	return parsed, true
}

func buildStructuredRetryMessages(messages []schema.Message, expected map[string]any, prior string) []schema.Message {
	keys := make([]string, 0, len(expected))
	for key := range expected {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	return append(append([]schema.Message(nil), messages...),
		schema.Message{Role: schema.Assistant, Content: prior},
		schema.Message{Role: schema.User, Content: "Reply with one JSON object containing these fields: " + strings.Join(keys, ", ")})
}

func injectCitationPrompt(system string) string {
	if system == "" {
		return prompts.CitationPrompt()
	}
	return system + "\n\n" + prompts.CitationPrompt()
}

// prependHistory keeps the system message before prior user/assistant turns.
func prependHistory(current []schema.Message, history []map[string]any, window int) []schema.Message {
	if window <= 0 || len(history) == 0 {
		return current
	}
	start := max(0, len(history)-window)
	out := make([]schema.Message, 0, len(current)+len(history)-start)
	if len(current) > 0 && current[0].Role == schema.System {
		out = append(out, current[0])
		current = current[1:]
	}
	for _, entry := range history[start:] {
		role, _ := entry["role"].(string)
		content, _ := entry["content"].(string)
		if (role == string(schema.User) || role == string(schema.Assistant)) && content != "" {
			out = append(out, schema.Message{Role: schema.RoleType(role), Content: content})
		}
	}
	return append(out, current...)
}

// mergeLLMParam layers raw inputs over the receiver's default param set.
//
// v1 DSL aliases accepted alongside the v2 names:
//
//	"llm_id"      → "model_id"
//	"sys_prompt"  → "system_prompt"
//	"base_url"    → "BaseURL"
//
// The v1 fixtures in internal/agent/dsl/testdata/v1_examples use the
// short forms; without these aliases the v1→v2 conversion (plan §2.5)
// would have to be run before the factory builds the component, which
// the e2e compile+invoke path doesn't do.
func mergeLLMParam(base LLMParam, inputs map[string]any) LLMParam {
	p := base
	if v, ok := inputs["thinking"].(string); ok && v != "" {
		if v == "default" {
			v = ""
		}
		p.Thinking = v
	}
	if v, ok := stringFrom(inputs, "model_id"); ok {
		p.ModelID = v
	} else if v, ok := stringFrom(inputs, "llm_id"); ok {
		p.ModelID = v
	}
	if v, ok := stringFrom(inputs, "system_prompt"); ok {
		p.SystemPrompt = v
	} else if v, ok := stringFrom(inputs, "sys_prompt"); ok {
		p.SystemPrompt = v
	}
	if v, ok := stringFrom(inputs, "user_prompt"); ok {
		p.UserPrompt = v
	}
	if v, ok := boolFrom(inputs, "json_output"); ok {
		p.JSONOutput = v
	}
	if v, ok := stringFrom(inputs, "driver"); ok {
		p.Driver = v
	}
	if v, ok := stringFrom(inputs, "api_key"); ok {
		p.APIKey = v
	}
	if v, ok := stringFrom(inputs, "base_url"); ok {
		p.BaseURL = v
	}
	p.Temperature = mergeTemperature(p.Temperature, inputs)
	if v, ok := intFrom(inputs, "max_tokens"); ok {
		i := v
		p.MaxTokens = &i
	}
	if value, ok := floatFrom(inputs, "top_p"); ok {
		p.TopP = &value
	}
	if v, ok := floatFrom(inputs, "presence_penalty"); ok {
		p.PresencePenalty = &v
	}
	if v, ok := floatFrom(inputs, "frequency_penalty"); ok {
		p.FrequencyPenalty = &v
	}
	if value, ok := boolFrom(inputs, "cite"); ok {
		p.Cite = value
	}
	if value, ok := intFrom(inputs, "message_history_window_size"); ok {
		p.MessageHistoryWindowSize = value
	}
	if value, ok := inputs["output_structure"].(map[string]any); ok {
		p.OutputStructure = value
	}
	if value, ok := intFrom(inputs, "max_retries"); ok {
		p.MaxRetries = value
	}
	if value, ok := floatFrom(inputs, "delay_after_error"); ok {
		p.DelayAfterError = time.Duration(value * float64(time.Second))
	}
	return p
}

// stringFrom extracts a string from inputs[name], accepting both string and
// fmt.Stringer-able values.
func stringFrom(inputs map[string]any, name string) (string, bool) {
	v, ok := inputs[name]
	if !ok {
		return "", false
	}
	if s, ok := v.(string); ok {
		return s, true
	}
	if n, ok := v.(json.Number); ok {
		return n.String(), true
	}
	return "", false
}

// boolFrom extracts a bool from inputs[name].
func boolFrom(inputs map[string]any, name string) (bool, bool) {
	v, ok := inputs[name]
	if !ok {
		return false, false
	}
	if b, ok := v.(bool); ok {
		return b, true
	}
	return false, false
}

// floatFrom extracts a float64 from inputs[name], also accepting int.
func floatFrom(inputs map[string]any, name string) (float64, bool) {
	v, ok := inputs[name]
	if !ok {
		return 0, false
	}

	var number float64
	switch x := v.(type) {
	case float64:
		number = x
	case float32:
		number = float64(x)
	case int:
		number = float64(x)
	case int64:
		number = float64(x)
	case json.Number:
		parsed, err := x.Float64()
		if err != nil {
			return 0, false
		}
		number = parsed
	default:
		return 0, false
	}
	if !math.IsNaN(number) && !math.IsInf(number, 0) {
		return number, true
	}

	return 0, false
}

// intFrom extracts an int from inputs[name], also accepting float64.
func intFrom(inputs map[string]any, name string) (int, bool) {
	v, ok := inputs[name]
	if !ok {
		return 0, false
	}

	switch x := v.(type) {
	case int:
		return x, true
	case int64:
		converted := int(x)
		return converted, int64(converted) == x
	case json.Number:
		number, err := x.Int64()
		if err != nil {
			return 0, false
		}
		converted := int(number)
		return converted, int64(converted) == number
	case float64:
		if math.IsNaN(x) || math.IsInf(x, 0) || math.Trunc(x) != x || x >= float64(math.MaxInt) || x < float64(math.MinInt) {
			return 0, false
		}
		return int(x), true
	}

	return 0, false
}

// resolvePrompt substitutes only supported canvas references. Ordinary JSON
// braces remain literal; missing referenced state is an execution error.
func resolvePrompt(ctx context.Context, text string) (string, error) {
	if !runtime.VarRefPattern.MatchString(text) && !runtime.ContainsJinjaSyntax(text) {
		return text, nil
	}
	state, _, err := runtime.GetStateFromContext[*runtime.CanvasState](ctx)
	if err != nil {
		return "", err
	}
	if state == nil {
		return "", fmt.Errorf("canvas state is required for prompt references")
	}
	return runtime.ResolveTemplateAuto(text, state)
}

// Imported Web graphs can carry temperature as a decimal string. Keep
// that conversion local so other numeric options keep their strict types.
func temperatureFrom(inputs map[string]any) (float64, bool) {
	if s, ok := inputs["temperature"].(string); ok {
		return floatFrom(map[string]any{"temperature": json.Number(strings.TrimSpace(s))}, "temperature")
	}
	return floatFrom(inputs, "temperature")
}

func mergeTemperature(base *float64, inputs map[string]any) *float64 {
	if enabled, set := boolFrom(inputs, "temperatureEnabled"); set && !enabled {
		return nil
	}
	if value, ok := temperatureFrom(inputs); ok {
		return &value
	}
	return base
}

func validateTemperature(inputs map[string]any) error {
	if _, present := inputs["temperatureEnabled"]; present {
		if _, ok := boolFrom(inputs, "temperatureEnabled"); !ok {
			return &ParamError{Field: "temperatureEnabled", Reason: "must be a boolean"}
		}
	}
	if _, present := inputs["temperature"]; present {
		value, ok := temperatureFrom(inputs)
		if !ok || value < 0 || value > 2 {
			return &ParamError{Field: "temperature", Reason: "must be a finite number between 0 and 2"}
		}
	}
	return nil
}

func validateLLMOptions(inputs map[string]any) error {
	for _, field := range []string{"presence_penalty", "frequency_penalty"} {
		if raw := inputs[field]; raw != nil {
			v, ok := floatFrom(inputs, field)
			if !ok || v < -2 || v > 2 {
				return &ParamError{Field: field, Reason: "must be a finite number between -2 and 2"}
			}
		}
	}
	if err := validateTemperature(inputs); err != nil {
		return err
	}
	if _, present := inputs["max_tokens"]; present {
		value, ok := intFrom(inputs, "max_tokens")
		if !ok || value <= 0 {
			return &ParamError{Field: "max_tokens", Reason: "must be a positive integer"}
		}
	}
	for _, field := range []string{"chat_template_kwargs"} {
		switch value := inputs[field].(type) {
		case nil:
		case []any:
			if len(value) > 0 {
				return fmt.Errorf("LLM %s: %w", field, ErrNotImplemented)
			}
		case map[string]any:
			if len(value) > 0 {
				return fmt.Errorf("LLM %s: %w", field, ErrNotImplemented)
			}
		default:
			return fmt.Errorf("LLM %s: %w", field, ErrNotImplemented)
		}
	}
	if _, present := inputs["top_p"]; present {
		value, ok := floatFrom(inputs, "top_p")
		if !ok || value < 0 || value > 1 {
			return &ParamError{Field: "top_p", Reason: "must be between 0 and 1"}
		}
	}
	if _, present := inputs["max_retries"]; present {
		value, ok := intFrom(inputs, "max_retries")
		if !ok || value < -1 || value > 5 {
			return &ParamError{Field: "max_retries", Reason: "must be between -1 and 5"}
		}
	}
	if _, present := inputs["delay_after_error"]; present {
		value, ok := floatFrom(inputs, "delay_after_error")
		if !ok || value < 0 || value > 60 {
			return &ParamError{Field: "delay_after_error", Reason: "must be between 0 and 60 seconds"}
		}
	}

	return nil
}

// init registers LLMComponent with the orchestrator-owned registry.
func init() {
	Register("LLM", func(params map[string]any) (Component, error) {
		if err := validateLLMOptions(params); err != nil {
			return nil, err
		}
		p := mergeLLMParam(LLMParam{Cite: true}, params)
		images, err := visualFileValues(params["visual_files"])
		if err != nil {
			return nil, err
		}
		p.VisualFiles = images
		return NewLLMComponent(p), nil
	})
}
