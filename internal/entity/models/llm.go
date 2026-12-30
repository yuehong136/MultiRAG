package models

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"time"

	"github.com/cloudwego/eino/components/model"
	"github.com/cloudwego/eino/schema"
)

// EinoChatModel binds Eino to an authorized model; each call copies request state.
// Only providers with a tool-capable request and response path may bind tools.
type EinoChatModel struct {
	inner  *ChatModel
	config ChatConfig
	tools  []map[string]any
}

var _ model.ToolCallingChatModel = (*EinoChatModel)(nil)

func NewEinoChatModel(cm *ChatModel, config *ChatConfig) *EinoChatModel {
	result := &EinoChatModel{inner: cm}
	if cm != nil {
		result.config = cm.ModelConfig
	}
	if config != nil {
		result.config = *config
		if cm != nil {
			result.config.ContextLength = cm.ModelConfig.ContextLength
			result.config.MaxOutput = cm.ModelConfig.MaxOutput
		}
	}
	return result
}

// ModelName returns the authorized model name without exposing its credentials.
func (m *EinoChatModel) ModelName() string {
	if m == nil || m.inner == nil || m.inner.ModelName == nil {
		return ""
	}
	return *m.inner.ModelName
}

// ContextWindow exposes the authorized model's limit before any per-request
// max_tokens option overrides the output budget.
func (m *EinoChatModel) ContextWindow() int {
	if m == nil {
		return 0
	}
	return m.config.ContextLength
}

func (m *EinoChatModel) WithTools(tools []*schema.ToolInfo) (model.ToolCallingChatModel, error) {
	if m == nil {
		return nil, fmt.Errorf("nil chat model")
	}
	cp := *m
	cp.tools = nil
	if len(tools) > 0 {
		if m.inner == nil || m.inner.APIConfig == nil || m.inner.ToolConfig != nil {
			return nil, fmt.Errorf("%w: missing or conflicting tool binding", ErrUnsupportedCapability)
		}
		switch m.inner.ModelDriver.(type) {
		case *GreenPTModel:
			if info := m.inner.APIConfig.ModelInfo; info == nil || info.Tools == nil {
				return nil, fmt.Errorf("%w: GreenPT requires a tool declaration", ErrUnsupportedCapability)
			}
		case *AIMLAPIModel:
			if info := m.inner.APIConfig.ModelInfo; info == nil || info.Tools == nil {
				return nil, fmt.Errorf("%w: AIMLAPI requires a tool declaration", ErrUnsupportedCapability)
			}
		case *AliyunModel, *HuaweiCloudModel, *QiniuModel, *SiliconFlowModel, *JinaModel,
			*CoHereModel, *GoogleModel, *AI302Model, *AstraflowModel, *AvianModel, *BaichuanModel, *CometAPIModel, *DeepInfraModel,
			*FuturMixModel, *GPUStackModel, *GroqModel, *HuggingFaceModel, *HunyuanModel, *JieKouAIModel,
			*LMStudioModel, *LocalAIModel, *LongCatModel, *MistralModel, *ModelScopeModel, *N1NModel,
			*NovitaModel, *NVIDIAModel, *OpenRouterModel, *OrcaRouterModel, *PPIOModel, *StepFunModel,
			*TogetherAIModel, *TokenHubModel, *TokenPonyModel, *UpstageModel, *VLLMModel, *XAIModel, *XunFeiModel:
			// A catalog entry must explicitly opt into tool calling.
			if info := m.inner.APIConfig.ModelInfo; info != nil && info.Tools == nil {
				return nil, fmt.Errorf("%w: model does not declare tool calling", ErrUnsupportedCapability)
			}
		case *DeepSeekModel, *OpenAIModel, *MoonshotModel, *BaiduModel, *MinimaxModel, *XiaomiModel, *GiteeModel, *VolcEngine, *ZhipuAIModel:
		default:
			return nil, fmt.Errorf("%w: tool calling", ErrUnsupportedCapability)
		}
		if info := m.inner.APIConfig.ModelInfo; info != nil && info.Tools != nil && !info.Tools.Support {
			return nil, fmt.Errorf("%w: model tool calling disabled", ErrUnsupportedCapability)
		}
		var err error
		cp.tools, err = openAIToolsFromEino(tools)
		if err != nil {
			return nil, err
		}
	}
	return &cp, nil
}

func openAIToolsFromEino(infos []*schema.ToolInfo) ([]map[string]any, error) {
	tools := make([]map[string]any, 0, len(infos))
	seen := make(map[string]bool)
	for _, info := range infos {
		if info == nil || strings.TrimSpace(info.Name) == "" || seen[info.Name] {
			return nil, fmt.Errorf("invalid or duplicate Eino tool")
		}
		seen[info.Name] = true
		fn := map[string]any{
			"name":        info.Name,
			"description": info.Desc,
		}
		if info.ParamsOneOf != nil {
			params, err := info.ParamsOneOf.ToJSONSchema()
			if err != nil {
				return nil, fmt.Errorf("models: convert tool %q schema: %w", info.Name, err)
			}
			fn["parameters"] = params
		} else {
			fn["parameters"] = map[string]any{"type": "object", "properties": map[string]any{}}
		}
		tools = append(tools, map[string]any{
			"type":     "function",
			"function": fn,
		})
	}
	return tools, nil
}

func toolCallsToInternal(calls []schema.ToolCall) []map[string]interface{} {
	out := make([]map[string]interface{}, 0, len(calls))
	for _, call := range calls {
		fn := map[string]interface{}{
			"name":      call.Function.Name,
			"arguments": call.Function.Arguments,
		}
		item := map[string]any{"id": call.ID, "type": call.Type, "function": fn}
		if sig, ok := call.Extra["thought_signature"].(string); ok && sig != "" {
			item["thought_signature"] = sig
		}
		out = append(out, item)
	}
	return out
}

func toolCallsFromInternal(calls []map[string]any) ([]schema.ToolCall, error) {
	out := make([]schema.ToolCall, 0, len(calls))
	seen := make(map[string]bool)
	for _, call := range calls {
		id, _ := call["id"].(string)
		kind, _ := call["type"].(string)
		fn, _ := call["function"].(map[string]any)
		name, _ := fn["name"].(string)
		args, ok := fn["arguments"].(string)
		if !ok && fn["arguments"] != nil {
			encoded, err := json.Marshal(fn["arguments"])
			if err != nil {
				return nil, fmt.Errorf("invalid tool arguments")
			}
			args = string(encoded)
		}
		if fn["arguments"] == nil {
			args = "{}"
		}
		var decoded map[string]json.RawMessage
		if strings.TrimSpace(id) == "" || seen[id] || kind != "" && kind != "function" || strings.TrimSpace(name) == "" || json.Unmarshal([]byte(args), &decoded) != nil || decoded == nil {
			return nil, fmt.Errorf("invalid model tool call")
		}
		seen[id] = true
		parsed := schema.ToolCall{ID: id, Type: "function", Function: schema.FunctionCall{Name: name, Arguments: args}}
		if sig, ok := call["thought_signature"].(string); ok && sig != "" {
			parsed.Extra = map[string]any{"thought_signature": sig}
		}
		out = append(out, parsed)
	}
	return out, nil
}

func validateBoundToolCalls(calls []map[string]any, tools any) ([]schema.ToolCall, error) {
	parsed, err := toolCallsFromInternal(calls)
	if err != nil {
		return nil, err
	}
	bound := boundToolNames(tools)
	for _, call := range parsed {
		if !bound[call.Function.Name] {
			return nil, fmt.Errorf("model requested an unbound tool")
		}
	}
	return parsed, nil
}

// WithThinking selects the provider's reasoning mode for this invocation.
func WithThinking(enabled bool) model.Option {
	return model.WrapImplSpecificOptFn(func(cfg *ChatConfig) { cfg.Thinking = &enabled })
}

// An Agent upload is already authorized and read. Never fetch external
// locations or hand an untrusted URL to the provider in its place.
func inlineUserParts(msg *schema.Message) ([]any, error) {
	if msg.Role != schema.User || msg.Content != "" {
		return nil, fmt.Errorf("%w: ambiguous multimodal input", ErrUnsupportedCapability)
	}
	parts := make([]any, 0, len(msg.UserInputMultiContent))
	for _, part := range msg.UserInputMultiContent {
		switch part.Type {
		case schema.ChatMessagePartTypeText:
			parts = append(parts, map[string]any{"type": "text", "text": part.Text})
		case schema.ChatMessagePartTypeImageURL:
			if part.Image == nil || part.Image.URL == nil || !strings.HasPrefix(*part.Image.URL, "data:image/") {
				return nil, fmt.Errorf("%w: expected inline image", ErrUnsupportedCapability)
			}
			parts = append(parts, map[string]any{"type": "image_url", "image_url": map[string]any{"url": *part.Image.URL}})
		default:
			return nil, fmt.Errorf("%w: unsupported Eino input part", ErrUnsupportedCapability)
		}
	}
	return parts, nil
}

func (m *EinoChatModel) request(ctx context.Context, msgs []*schema.Message, opts ...model.Option) (*ChatModel, []Message, error) {
	if ctx == nil || m == nil || m.inner == nil || m.inner.ModelDriver == nil || m.inner.ModelName == nil || m.inner.APIConfig == nil {
		return nil, nil, fmt.Errorf("authorized chat model and context required")
	}
	if err := ctx.Err(); err != nil {
		return nil, nil, err
	}
	options := model.GetCommonOptions(nil, opts...)
	if len(options.Tools) > 0 || len(options.DeferredTools) > 0 || options.ToolSearchTool != nil || options.ToolChoice != nil || options.AgenticToolChoice != nil || len(options.AllowedToolNames) > 0 {
		return nil, nil, fmt.Errorf("%w: tool calling", ErrUnsupportedCapability)
	}
	if options.Model != nil && *options.Model != *m.inner.ModelName {
		return nil, nil, fmt.Errorf("model override would bypass authorized binding")
	}
	cm := *m.inner
	api := *cm.APIConfig
	api.Context = ctx
	cm.APIConfig = &api
	cm.ModelConfig = m.config
	if settings := model.GetImplSpecificOptions[ChatConfig](nil, opts...); settings.Thinking != nil {
		cm.ModelConfig.Thinking = settings.Thinking
	}
	if options.Temperature != nil {
		v := float64(*options.Temperature)
		cm.ModelConfig.Temperature = &v
	}
	if options.TopP != nil {
		v := float64(*options.TopP)
		cm.ModelConfig.TopP = &v
	}
	if options.MaxTokens != nil {
		v := *options.MaxTokens
		cm.ModelConfig.MaxTokens = &v
	}
	cm.ModelConfig.LimitOutput()
	if options.Stop != nil {
		v := slices.Clone(options.Stop)
		cm.ModelConfig.Stop = &v
	}
	if len(m.tools) > 0 {
		cm.ModelConfig.Tools = m.tools
		choice := "auto"
		cm.ModelConfig.ToolChoice = &choice
		cm.ModelConfig.ToolCallsResult = new([]map[string]any)
	}
	messages := make([]Message, 0, len(msgs))
	for _, msg := range msgs {
		if msg == nil {
			return nil, nil, fmt.Errorf("nil chat message")
		}
		if len(msg.ToolCalls) > 0 && (len(m.tools) == 0 || msg.Role != schema.Assistant) || msg.ToolCallID != "" && (len(m.tools) == 0 || msg.Role != schema.Tool) || len(msg.MultiContent) > 0 || len(msg.AssistantGenMultiContent) > 0 {
			return nil, nil, fmt.Errorf("%w: non-text Eino message", ErrUnsupportedCapability)
		}
		switch msg.Role {
		case schema.System, schema.User, schema.Assistant:
		case schema.Tool:
			if len(m.tools) == 0 || msg.ToolCallID == "" {
				return nil, nil, fmt.Errorf("%w: tool message requires bound tools and call ID", ErrUnsupportedCapability)
			}
		default:
			return nil, nil, fmt.Errorf("%w: chat role %s", ErrUnsupportedCapability, msg.Role)
		}
		entry := Message{Role: string(msg.Role), Content: msg.Content, ToolCallID: msg.ToolCallID}
		if len(msg.ToolCalls) > 0 {
			entry.ToolCalls = toolCallsToInternal(msg.ToolCalls)
			if _, err := toolCallsFromInternal(entry.ToolCalls); err != nil {
				return nil, nil, err
			}
			if msg.Content == "" {
				entry.Content = nil
			}
		}
		if len(msg.UserInputMultiContent) > 0 {
			parts, err := inlineUserParts(msg)
			if err != nil {
				return nil, nil, err
			}
			entry.Content = parts
		}
		if msg.ReasoningContent != "" {
			reasoning := msg.ReasoningContent
			entry.ReasoningContent = &reasoning
		}
		messages = append(messages, entry)
	}
	if err := ValidateMessages(messages); err != nil {
		return nil, nil, err
	}
	return &cm, messages, nil
}
func (m *EinoChatModel) Generate(ctx context.Context, msgs []*schema.Message, opts ...model.Option) (*schema.Message, error) {
	cm, messages, err := m.request(ctx, msgs, opts...)
	if err != nil {
		return nil, err
	}
	var response *ChatResponse
	if len(m.tools) > 0 {
		// The ReAct runner owns invocation. The bound text-only helper must
		// neither dispatch the same call twice nor reject a tool-only reply.
		response, err = cm.ModelDriver.ChatWithMessages(ctx, *cm.ModelName, messages, cm.APIConfig, &cm.ModelConfig, nil)
		if err == nil {
			err = ctx.Err()
		}
		if err == nil && (response == nil || len(response.ToolCalls) == 0) {
			err = ValidateChatResponse(response)
		}
		if err == nil {
			recordUsageFromResponse(ctx, response.Usage, 0)
		}
	} else {
		response, err = cm.ChatWithMessages(ctx, messages, nil, nil)
	}
	if err != nil {
		return nil, err
	}
	out := &schema.Message{Role: schema.Assistant}
	if response.Answer != nil {
		out.Content = *response.Answer
	}
	if len(response.ToolCalls) > 0 {
		out.ToolCalls, err = toolCallsFromInternal(response.ToolCalls)
		if err != nil {
			return nil, err
		}
	}
	if u := response.Usage; u != nil {
		out.ResponseMeta = &schema.ResponseMeta{Usage: &schema.TokenUsage{PromptTokens: u.PromptTokens, CompletionTokens: u.CompletionTokens, TotalTokens: u.TotalTokens}}
	}
	if response.ReasoningContent != nil {
		out.ReasoningContent = *response.ReasoningContent
	}
	return out, nil
}
func (m *EinoChatModel) Stream(ctx context.Context, msgs []*schema.Message, opts ...model.Option) (*schema.StreamReader[*schema.Message], error) {
	if ctx == nil {
		return nil, fmt.Errorf("request context required")
	}
	callCtx, cancel := context.WithCancel(ctx)
	cm, messages, err := m.request(callCtx, msgs, opts...)
	if err != nil {
		cancel()
		return nil, err
	}
	type event struct {
		message *schema.Message
		err     error
	}
	events := make(chan event)
	sr, sw := schema.Pipe[*schema.Message](0)
	// Heartbeats stay inside the converting reader. A closed reader unblocks Send,
	// cancels a provider stalled before its next delta, and releases the pump.
	go func() {
		defer sw.Close()
		defer cancel()
		ticker := time.NewTicker(100 * time.Millisecond)
		defer ticker.Stop()
		for {
			select {
			case e, ok := <-events:
				if !ok {
					// Cancellation and the provider closing events can race.
					if err := callCtx.Err(); err != nil {
						sw.Send(nil, err)
					}
					return
				}
				if sw.Send(e.message, e.err) {
					return
				}
			case <-ticker.C:
				if sw.Send(nil, nil) {
					return
				}
			case <-callCtx.Done():
				sw.Send(nil, callCtx.Err())
				return
			}
		}
	}()
	go func() {
		defer close(events)
		sender := func(content, reasoning *string) error {
			if content == nil && reasoning == nil || content != nil && *content == "[DONE]" {
				return nil
			}
			message := &schema.Message{Role: schema.Assistant}
			if content != nil {
				message.Content = *content
			}
			if reasoning != nil {
				message.ReasoningContent = *reasoning
			}
			select {
			case events <- event{message: message}:
				return nil
			case <-callCtx.Done():
				return callCtx.Err()
			}
		}
		var err error
		if len(m.tools) > 0 {
			cfg := &cm.ModelConfig
			err = cm.ModelDriver.ChatStreamlyWithSender(callCtx, *cm.ModelName, messages, cm.APIConfig, cfg, nil, sender)
			if err == nil {
				err = callCtx.Err()
			}
			if err == nil {
				recordUsageFromResponse(callCtx, cfg.UsageResult, 0)
				if cfg.ToolCallsResult != nil && len(*cfg.ToolCallsResult) > 0 {
					calls, decodeErr := toolCallsFromInternal(*cfg.ToolCallsResult)
					if decodeErr != nil {
						err = decodeErr
					} else {
						select {
						case events <- event{message: &schema.Message{Role: schema.Assistant, ToolCalls: calls}}:
						case <-callCtx.Done():
							return
						}
					}
				}
			}
		} else {
			err = cm.ChatStreamlyWithSender(callCtx, messages, nil, nil, sender)
		}
		if err != nil {
			select {
			case events <- event{err: err}:
			case <-callCtx.Done():
			}
		}
	}()
	return schema.StreamReaderWithConvert(sr, func(message *schema.Message) (*schema.Message, error) {
		if message == nil {
			return nil, schema.ErrNoValue
		}
		return message, nil
	}), nil
}
