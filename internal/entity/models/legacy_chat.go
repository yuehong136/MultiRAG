package models

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"strings"

	"multirag/internal/common"
)

// Only explicitly supplied sampling controls are shared between providers.
func boundChatBody(modelName string, messages []Message, config *ChatConfig, stream bool) (map[string]interface{}, error) {
	if modelName == "" {
		return nil, fmt.Errorf("model name is required")
	}
	if err := ValidateMessages(messages); err != nil {
		return nil, err
	}
	body := map[string]interface{}{
		"model":    modelName,
		"messages": messages,
		"stream":   stream,
	}
	if config == nil {
		return body, nil
	}
	if config.MaxTokens != nil {
		body["max_tokens"] = *config.MaxTokens
	}
	if config.Temperature != nil {
		body["temperature"] = *config.Temperature
	}
	if config.TopP != nil {
		body["top_p"] = *config.TopP
	}
	if config.DoSample != nil {
		body["do_sample"] = *config.DoSample
	}
	if config.Stop != nil {
		body["stop"] = *config.Stop
	}
	addBoundChatTools(body, config, stream)
	return body, nil
}

func thinkingChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]interface{}, error) {
	body, err := boundChatBody(name, messages, config, stream)
	if err != nil {
		return nil, err
	}
	if config != nil && config.Thinking != nil {
		mode := "disabled"
		if *config.Thinking {
			mode = "enabled"
		}
		body["thinking"] = map[string]string{"type": mode}
	}
	return body, nil
}

// Decoder state is local to one HTTP response. Providers that stream tool IDs
// in fragments opt in without weakening the single-ID check on other drivers.
type legacyChatDecoder struct {
	compatible    *openAIChatDriver
	fragmentedIDs bool
	boundTools    map[string]bool
	strictUsage   bool
	requestID     string
	beforeDone    func(hasCalls bool) error
}

func (d *legacyChatDecoder) usage(raw, id json.RawMessage) (*TokenUsage, error) {
	if !d.strictUsage {
		return extractUsageFromMap(raw), nil
	}
	var requestID string
	if len(id) > 0 && json.Unmarshal(id, &requestID) != nil {
		return nil, fmt.Errorf("invalid model request ID")
	}
	if requestID != "" {
		d.requestID = requestID
	}
	var usage *replyUsage
	if len(raw) > 0 && json.Unmarshal(raw, &usage) != nil {
		return nil, fmt.Errorf("invalid token usage")
	}
	return usage.counts()
}

// Plain sampling options may be reused by concurrent callers. Only a tool
// binding or an explicit result receiver opts into request-local writeback.
func resetToolStream(config *ChatConfig, usage *common.ModelUsage) *ChatConfig {
	startUsage(usage, "chat")
	if config == nil || (config.Tools == nil && config.ToolCallsResult == nil && !config.collectUsage && config.UsageResult == nil) {
		return nil
	}
	config.UsageResult = nil
	if config.ToolCallsResult != nil {
		*config.ToolCallsResult = nil
	}
	return config
}

// The legacy provider payload builders keep their own thinking options, while
// their responses share one bounded, typed OpenAI text contract.
func decodeLegacyChatResponse(reader io.Reader) (*ChatResponse, error) {
	return decodeLegacyChatWithTools(reader, false)
}

func decodeLegacyChatWithTools(reader io.Reader, allowTools bool) (*ChatResponse, error) {
	return new(legacyChatDecoder).decode(reader, allowTools)
}

func (d *legacyChatDecoder) decode(reader io.Reader, allowTools bool) (*ChatResponse, error) {
	var response struct {
		minimaxStatus
		Choices []*struct {
			FinishReason *string `json:"finish_reason"`
			Message      *struct {
				ToolCalls []map[string]any `json:"tool_calls"`
				Content   *string          `json:"content"`
				Reasoning *string          `json:"reasoning_content"`
			} `json:"message"`
		} `json:"choices"`
		wireUsage
		Error json.RawMessage `json:"error"`
		Code  json.RawMessage `json:"code"`
	}
	if err := decodeBoundedModelJSON(reader, &response); err != nil {
		return nil, fmt.Errorf("invalid model chat response")
	}
	if err := response.minimaxStatus.err(response.Error); err != nil {
		return nil, err
	}
	if modelResponseHasError(response.Error) {
		return nil, fmt.Errorf("provider returned a chat error")
	}
	if err := validateModelResponseCode(response.Code); err != nil {
		return nil, err
	}
	if len(response.Choices) == 0 {
		return nil, fmt.Errorf("model chat response has no choices")
	}
	for _, choice := range response.Choices {
		if choice != nil && choice.Message != nil && len(choice.Message.ToolCalls) > 0 {
			if !allowTools || choice.FinishReason != nil && *choice.FinishReason != "tool_calls" && *choice.FinishReason != "stop" {
				return nil, fmt.Errorf("unexpected tool call response")
			}
			if _, err := toolCallsFromInternal(choice.Message.ToolCalls); err != nil {
				return nil, err
			}
			if choice.Message.Content == nil {
				choice.Message.Content = new(string)
			}
			continue
		}
		if choice == nil || choice.Message == nil || choice.Message.Content == nil || strings.TrimSpace(*choice.Message.Content) == "" {
			return nil, fmt.Errorf("model chat response has no text answer")
		}
		if err := validateStrictChatFinish(choice.FinishReason); err != nil {
			return nil, err
		}
	}
	counts, err := d.usage(response.Usage, response.RequestID)
	if err != nil {
		return nil, err
	}
	message := response.Choices[0].Message
	return &ChatResponse{requestID: response.id(), Answer: message.Content, ReasoningContent: message.Reasoning, ToolCalls: message.ToolCalls, Usage: counts}, nil
}

func modelResponseHasError(raw json.RawMessage) bool {
	return len(raw) != 0 && string(raw) != "null"
}

// readLegacyChatStream requires complete SSE frames and validates every event
// before delivering its content. A provider terminal, a visible text answer and
// successful sender calls are all required before forwarding [DONE].
func readLegacyChatStream(reader io.Reader, api *APIConfig, requireDone bool, config *ChatConfig, usage *common.ModelUsage, sender func(*string, *string) error) error {
	var results *ChatConfig
	if config != nil && config.collectUsage {
		results = &ChatConfig{}
	}
	err := readLegacyChatWithTools(reader, api, requireDone, sender, results, usage)
	if results != nil {
		config.UsageResult = results.UsageResult
	}
	return err
}

func readLegacyChatWithTools(reader io.Reader, api *APIConfig, requireDone bool, sender func(*string, *string) error, config *ChatConfig, modelUsage *common.ModelUsage) error {
	return new(legacyChatDecoder).stream(reader, api, requireDone, sender, config, modelUsage)
}

// readIndexedToolStream accepts identity fragments only while their function
// names are still incomplete. Other providers keep their own ID contracts.
func readIndexedToolStream(reader io.Reader, api *APIConfig, requireDone bool, sender func(*string, *string) error, config *ChatConfig, usage *common.ModelUsage) error {
	var decoder legacyChatDecoder
	if config != nil && config.Tools != nil {
		decoder.boundTools = boundToolNames(config.Tools)
	}
	return decoder.stream(reader, api, requireDone, sender, config, usage)
}

// IDs have no standard delimiter. Once a name identifies a bound tool,
// another ID for the same index is a conflict, not a continuation.
func (d *legacyChatDecoder) continuesName(current, part string) bool {
	if d.boundTools[current] {
		return false
	}
	prefix := current + part
	for name := range d.boundTools {
		if strings.HasPrefix(name, prefix) {
			return true
		}
	}
	return false
}

func (d *legacyChatDecoder) appendToolDelta(current *openAIToolDelta, part openAIToolDelta) error {
	if part.Type != "" && part.Type != "function" {
		return fmt.Errorf("unsupported streamed tool call type")
	}
	name := part.Function.Name
	if d.boundTools != nil {
		if current.Function.Name == name && d.boundTools[name] {
			name = ""
		}
		if current.ID == part.ID {
			part.ID = ""
		}
		changingID := part.ID != "" && current.ID != ""
		changingName := name != "" && current.Function.Name != ""
		if (changingID || changingName) && !d.continuesName(current.Function.Name, name) {
			return fmt.Errorf("conflicting streamed tool identity")
		}
	} else if !d.fragmentedIDs && current.ID != "" && part.ID != "" {
		if current.ID != part.ID {
			return fmt.Errorf("conflicting streamed tool call ID")
		}
		part.ID = ""
	}
	current.ID += part.ID
	current.Function.Name += name
	current.Function.Arguments += part.Function.Arguments
	return nil
}

func (d *legacyChatDecoder) stream(reader io.Reader, api *APIConfig, requireDone bool, sender func(*string, *string) error, config *ChatConfig, modelUsage *common.ModelUsage) error {
	var counts *TokenUsage
	startUsage(modelUsage, "chat")
	if config != nil {
		config.UsageResult = nil
	}
	if sender == nil {
		return fmt.Errorf("model stream sender is required")
	}
	scanner := bufio.NewScanner(reader)
	scanner.Buffer(make([]byte, 64*1024), 4*1024*1024)
	receivedAnswer, finished := false, false
	var toolChoice int
	var calls map[int]*openAIToolDelta
	if config != nil && config.Tools != nil {
		calls = make(map[int]*openAIToolDelta)
	}
	toolFinish := false
	var extractor novitaThinkExtractor
	emit := func(content, reasoning string) error {
		if err := requestContext(api).Err(); err != nil {
			return err
		}
		if reasoning != "" {
			if err := sender(nil, &reasoning); err != nil {
				return err
			}
		}
		if err := requestContext(api).Err(); err != nil {
			return err
		}
		if content != "" {
			if err := sender(&content, nil); err != nil {
				return err
			}
			receivedAnswer = receivedAnswer || strings.TrimSpace(content) != ""
		}
		return nil
	}
	complete := func() error {
		if err := requestContext(api).Err(); err != nil {
			return err
		}
		if d.compatible != nil && d.compatible.inlineThink {
			if tail := extractor.Flush(); tail != nil {
				if err := emit(tail.content, tail.reasoning); err != nil {
					return err
				}
			}
		}
		if toolFinish && len(calls) == 0 {
			return fmt.Errorf("missing streamed tool calls")
		}
		var result []map[string]any
		if len(calls) > 0 {
			result = make([]map[string]any, 0, len(calls))
			for i := 0; i < len(calls); i++ {
				call := calls[i]
				if call == nil {
					return fmt.Errorf("missing streamed tool call index")
				}
				if d.boundTools != nil && !d.boundTools[call.Function.Name] {
					return fmt.Errorf("incomplete or unbound streamed tool name")
				}
				result = append(result, map[string]any{"id": call.ID, "type": "function", "function": map[string]any{"name": call.Function.Name, "arguments": call.Function.Arguments}})
			}
			if _, err := toolCallsFromInternal(result); err != nil {
				return err
			}
		} else if !receivedAnswer {
			return fmt.Errorf("model stream returned no text answer")
		}
		if d.beforeDone != nil {
			if err := d.beforeDone(len(result) > 0); err != nil {
				return err
			}
		}
		if err := requestContext(api).Err(); err != nil {
			return err
		}
		if err := finishToolStream(config, result, counts, modelUsage, sender); err != nil {
			return err
		}
		if modelUsage != nil {
			modelUsage.RequestID = safeRequestID(d.requestID, api)
		}
		return nil
	}
	for {
		if err := requestContext(api).Err(); err != nil {
			return err
		}
		data, ok, err := nextOpenAIStreamData(scanner, true)
		if ctxErr := requestContext(api).Err(); ctxErr != nil {
			return ctxErr
		}
		if err != nil {
			return err
		}
		if !ok {
			if finished && !requireDone {
				return complete()
			}
			return io.ErrUnexpectedEOF
		}
		if strings.TrimSpace(data) == "" {
			continue
		}
		if data == "[DONE]" {
			return complete()
		}
		var event struct {
			minimaxStatus
			FinishReason *string                `json:"finish_reason"`
			Choices      *[]*openAIStreamChoice `json:"choices"`
			Error        json.RawMessage        `json:"error"`
			wireUsage
			Code json.RawMessage `json:"code"`
		}
		if err := json.Unmarshal([]byte(data), &event); err != nil {
			return fmt.Errorf("invalid model stream event")
		}
		if err := event.minimaxStatus.err(event.Error); err != nil {
			return err
		}
		if modelResponseHasError(event.Error) {
			return fmt.Errorf("provider returned a stream error")
		}
		if err := validateModelResponseCode(event.Code); err != nil {
			return err
		}
		if id := event.id(); !d.strictUsage && id != "" {
			d.requestID = id
		}
		if usage, err := d.usage(event.Usage, event.RequestID); err != nil {
			return err
		} else if usage != nil {
			counts = usage
		}
		if d.compatible != nil && d.compatible.rootFinishReason && event.FinishReason != nil && *event.FinishReason != "" {
			if err := validateStrictChatFinish(event.FinishReason); err != nil {
				return err
			}
			if event.Choices == nil || len(*event.Choices) == 0 {
				return complete()
			}
			if choice := (*event.Choices)[0]; choice != nil && choice.FinishReason == nil {
				choice.FinishReason = event.FinishReason
			}
		}
		if event.Choices == nil {
			return fmt.Errorf("model stream event is missing choices")
		}
		if len(*event.Choices) == 0 {
			// OpenAI-compatible providers may emit a final usage-only event.
			var usage map[string]json.RawMessage
			if len(event.Usage) == 0 || json.Unmarshal(event.Usage, &usage) != nil || usage == nil {
				return fmt.Errorf("model stream event has no choices")
			}
			continue
		}
		var content, reasoning string
		for index, choice := range *event.Choices {
			if choice == nil {
				return fmt.Errorf("invalid model stream choice")
			}
			if calls != nil && choice.FinishReason != nil && *choice.FinishReason == "tool_calls" {
				toolFinish = true
			} else if err := validateStrictChatFinish(choice.FinishReason); err != nil {
				return err
			} else if choice.FinishReason != nil && *choice.FinishReason == "length" && (len(calls) > 0 || choice.Delta != nil && len(choice.Delta.ToolCalls) > 0) {
				return fmt.Errorf("truncated tool call")
			}
			if choice.Delta == nil && (choice.FinishReason == nil || *choice.FinishReason == "") {
				return fmt.Errorf("invalid model stream delta")
			}
			if delta := choice.Delta; delta != nil {
				var text, thought string
				if d.compatible != nil {
					var err error
					text, thought, err = d.compatible.decodeContent(delta.Content)
					if err != nil {
						return err
					}
					if err := d.compatible.normalizeReasoning(delta); err != nil {
						return err
					}
					if d.compatible.reasoningAlias && delta.RouterReasoning != nil && (!d.compatible.reasoningFallback || delta.Reasoning == nil || *delta.Reasoning == "") {
						thought = *delta.RouterReasoning + thought
					}
				} else if raw := delta.Content; len(raw) > 0 && string(raw) != "null" {
					if json.Unmarshal(raw, &text) != nil {
						return fmt.Errorf("invalid model stream content")
					}
				}
				if delta.Reasoning != nil {
					thought = *delta.Reasoning + thought
				}
				if finished && (text != "" || thought != "") {
					return fmt.Errorf("model stream continued after completion")
				}
				if index == 0 {
					content, reasoning = text, thought
				}
			}
		}
		choice := (*event.Choices)[0]
		if choice.Delta != nil {
			delta := choice.Delta
			for _, fragment := range delta.ToolCalls {
				if calls == nil || finished || fragment.Index == nil || *fragment.Index < 0 || *fragment.Index >= 128 {
					return fmt.Errorf("unexpected tool call fragment")
				}
				if len(calls) > 0 && toolChoice != choice.Index {
					return fmt.Errorf("conflicting streamed tool choice")
				}
				toolChoice = choice.Index
				index := *fragment.Index
				current := calls[index]
				if current == nil {
					current = &openAIToolDelta{}
					calls[index] = current
				}
				if err := d.appendToolDelta(current, fragment); err != nil {
					return err
				}
			}
			if d.compatible != nil && d.compatible.inlineThink {
				if err := emit("", reasoning); err != nil {
					return err
				}
				for _, segment := range extractor.Feed(content) {
					if err := emit(segment.content, segment.reasoning); err != nil {
						return err
					}
				}
			} else if err := emit(content, reasoning); err != nil {
				return err
			}
		}
		finished = finished || choice.FinishReason != nil && *choice.FinishReason != ""
	}
}

// addBoundChatTools leaves the normal provider sampling defaults intact.
func addBoundChatTools(body map[string]any, config *ChatConfig, stream bool) {
	if config == nil || config.Tools == nil {
		return
	}
	body["tools"] = config.Tools
	choice := "auto"
	if config.ToolChoice != nil {
		choice = *config.ToolChoice
	}
	body["tool_choice"] = choice
	if stream {
		config.UsageResult = nil
		if config.ToolCallsResult != nil {
			*config.ToolCallsResult = nil
		}
	}
}

func decodeBoundToolResponse(reader io.Reader, api *APIConfig) (*ChatResponse, error) {
	response, err := decodeLegacyChatWithTools(reader, true)
	if ctxErr := requestContext(api).Err(); ctxErr != nil {
		return nil, ctxErr
	}
	if err != nil {
		return nil, err
	}
	if response.ReasoningContent != nil {
		reason := strings.TrimPrefix(*response.ReasoningContent, "\n")
		response.ReasoningContent = &reason
	}
	return response, nil
}

func decodeIndexedToolResponse(reader io.Reader, api *APIConfig, tools any) (*ChatResponse, error) {
	response, err := decodeBoundToolResponse(reader, api)
	if err != nil {
		return nil, err
	}
	if _, err := validateBoundToolCalls(response.ToolCalls, tools); err != nil {
		return nil, err
	}
	return response, nil
}

// Commit the call list and cumulative usage only after the terminal write succeeds.
func finishToolStream(config *ChatConfig, calls []map[string]any, counts *TokenUsage, modelUsage *common.ModelUsage, sender func(*string, *string) error) error {
	if err := finishUsageStream(config, counts, modelUsage, sender); err != nil {
		return err
	}
	if len(calls) > 0 {
		if config.ToolCallsResult == nil {
			config.ToolCallsResult = &calls
		} else {
			*config.ToolCallsResult = calls
		}
	}
	return nil
}

func validateNativeToolCalls(config *ChatConfig, calls []map[string]any) error {
	if len(calls) == 0 {
		return nil
	}
	if config == nil || config.Tools == nil || config.ToolChoice != nil && strings.EqualFold(*config.ToolChoice, "none") {
		return fmt.Errorf("unexpected model tool call")
	}
	_, err := validateBoundToolCalls(calls, config.Tools)
	return err
}
