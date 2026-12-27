package models

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"net/http"
	"net/url"
	"strings"

	"multirag/internal/common"
)

// CoHereModel adapts Cohere V2 chat, embeddings and rerank to ModelDriver.
type CoHereModel struct{ *openAIChatDriver }

func NewCoHereModel(baseURL map[string]string, suffix URLSuffix) *CoHereModel {
	return &CoHereModel{newOpenAIChatDriver(baseURL, suffix, "Cohere", cohereChatBody)}
}

func cohereChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]interface{}, error) {
	body, err := openAIChatBody(name, messages, config, stream)
	if err != nil {
		return nil, err
	}
	delete(body, "top_p")
	delete(body, "stop")
	if choice, ok := body["tool_choice"].(string); ok {
		switch strings.ToUpper(strings.TrimSpace(choice)) {
		case "AUTO", "":
			// Cohere V2 selects tools automatically when no choice is present.
			delete(body, "tool_choice")
		case "REQUIRED", "NONE":
			body["tool_choice"] = strings.ToUpper(strings.TrimSpace(choice))
		default:
			return nil, fmt.Errorf("cohere: invalid tool choice")
		}
	}
	if config == nil || config.Temperature == nil {
		body["temperature"] = 0.3
	}
	if config != nil {
		if config.TopP != nil {
			body["p"] = *config.TopP
		}
		if config.Stop != nil {
			body["stop_sequences"] = *config.Stop
		}
		if config.Thinking != nil {
			mode := "disabled"
			if *config.Thinking {
				mode = "enabled"
			}
			body["thinking"] = map[string]string{"type": mode}
		}
	}
	return body, nil
}

// decodeCoHereJSON rejects trailing JSON as well as malformed response bodies.
func decodeCoHereJSON(reader io.Reader, target any) error {
	decoder := json.NewDecoder(reader)
	if err := decoder.Decode(target); err != nil {
		return err
	}
	var trailing any
	if decoder.Decode(&trailing) != io.EOF {
		return fmt.Errorf("provider response has trailing content")
	}
	return nil
}

func (c *CoHereModel) ChatWithMessages(ctx context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage) (reply *ChatResponse, callErr error) {
	defer func() { reportChatUsage(modelUsage, api, reply, callErr) }()
	api = api.withContext(ctx)

	body, err := cohereChatBody(name, messages, config, false)
	if err != nil {
		return nil, err
	}
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	resp, err := c.request(http.MethodPost, c.URLSuffix.Chat, local, body)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var result struct {
		ID      string      `json:"id"`
		Usage   cohereUsage `json:"usage"`
		Message struct {
			ToolCalls []map[string]any `json:"tool_calls"`
			Content   []struct {
				Type     string `json:"type"`
				Text     string `json:"text"`
				Thinking string `json:"thinking"`
			} `json:"content"`
		} `json:"message"`
		Error        json.RawMessage `json:"error"`
		FinishReason string          `json:"finish_reason"`
	}
	if err := decodeCoHereJSON(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("cohere: decode chat: %w", err)
	}
	if strings.HasPrefix(strings.ToUpper(result.FinishReason), "ERROR") || len(result.Error) > 0 && string(result.Error) != "null" {
		return nil, fmt.Errorf("cohere: provider chat error")
	}
	var answer, reasoning strings.Builder
	for _, block := range result.Message.Content {
		if block.Type == "thinking" {
			reasoning.WriteString(block.Thinking)
		} else if block.Type == "text" {
			answer.WriteString(block.Text)
		}
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	calls := result.Message.ToolCalls
	if err := validateNativeToolCalls(config, calls); err != nil {
		return nil, err
	}
	if len(calls) > 0 && result.FinishReason != "TOOL_CALLS" && result.FinishReason != "COMPLETE" {
		return nil, fmt.Errorf("cohere: incomplete tool response")
	}
	counts, err := result.Usage.Tokens.counts()
	if err != nil {
		return nil, err
	}
	if len(calls) == 0 && (strings.TrimSpace(answer.String()) == "" || result.FinishReason == "TOOL_CALLS") {
		return nil, fmt.Errorf("cohere: no text answer")
	}
	a, r := answer.String(), reasoning.String()
	return &ChatResponse{requestID: result.ID, Answer: &a, ReasoningContent: &r, ToolCalls: calls, Usage: counts}, nil
}

type cohereUsage struct {
	Tokens *replyUsage `json:"tokens"`
}

// A V2 message-end can report the same cumulative snapshot in multiple places.
func cohereStreamCounts(snapshots ...cohereUsage) (*TokenUsage, error) {
	for _, snapshot := range snapshots {
		counts, err := snapshot.Tokens.counts()
		if err != nil {
			return nil, err
		}
		if counts != nil && counts.TotalTokens > 0 {
			return counts, nil
		}
	}
	return nil, nil
}

// Cohere streams a single native call per event with its own top-level
// index. A call cannot be published before its end and the final message-end.
type cohereCall struct {
	ID       string `json:"id"`
	Type     string `json:"type"`
	Function struct {
		Name      string `json:"name"`
		Arguments string `json:"arguments"`
	} `json:"function"`
	closed bool
	args   strings.Builder
}

func (c *CoHereModel) ChatStreamlyWithSender(ctx context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage, sender func(*string, *string) error) error {
	results := resetToolStream(config, modelUsage)
	api, cancelCall := modelStreamConfig(ctx, api)
	defer cancelCall()
	if sender == nil {
		return fmt.Errorf("cohere: stream sender is required")
	}
	body, err := cohereChatBody(name, messages, config, true)
	if err != nil {
		return err
	}
	resp, err := c.request(http.MethodPost, c.URLSuffix.Chat, api, body)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	scanner := bufio.NewScanner(resp.Body)
	scanner.Buffer(make([]byte, 64*1024), 4*1024*1024)
	receivedAnswer := false
	var calls []*cohereCall
	for scanner.Scan() {
		if err := requestContext(api).Err(); err != nil {
			return err
		}
		line := scanner.Text()
		if !strings.HasPrefix(line, "data:") {
			continue
		}
		data := strings.TrimSpace(strings.TrimPrefix(line, "data:"))
		if data == "" {
			continue
		}
		var event struct {
			Index    *int        `json:"index"`
			Type     string      `json:"type"`
			Usage    cohereUsage `json:"usage"`
			Response struct {
				Usage cohereUsage `json:"usage"`
			} `json:"response"`
			Delta struct {
				Usage   cohereUsage `json:"usage"`
				Message struct {
					Call    *cohereCall `json:"tool_calls"`
					Content struct {
						Text     string `json:"text"`
						Thinking string `json:"thinking"`
					} `json:"content"`
				} `json:"message"`
				FinishReason string `json:"finish_reason"`
			} `json:"delta"`
			Error json.RawMessage `json:"error"`
		}
		if err := json.Unmarshal([]byte(data), &event); err != nil {
			return fmt.Errorf("cohere: decode stream: %w", err)
		}
		if event.Type == "error" || len(event.Error) > 0 && string(event.Error) != "null" {
			return fmt.Errorf("cohere: provider stream error")
		}
		switch event.Type {
		case "tool-plan-delta":
			// Planning metadata is not part of the public answer.
		case "tool-call-start", "tool-call-delta", "tool-call-end":
			if results == nil || config.Tools == nil || event.Index == nil || *event.Index < 0 {
				return fmt.Errorf("cohere: unexpected tool event")
			}
			index, fragment := *event.Index, event.Delta.Message.Call
			if event.Type == "tool-call-start" {
				if index != len(calls) || fragment == nil || fragment.ID == "" || fragment.Type != "function" || fragment.Function.Name == "" {
					return fmt.Errorf("cohere: invalid tool call start")
				}
				fragment.args.WriteString(fragment.Function.Arguments)
				calls = append(calls, fragment)
				continue
			}
			if index >= len(calls) || calls[index].closed {
				return fmt.Errorf("cohere: unknown tool call index")
			}
			call := calls[index]
			if event.Type == "tool-call-end" {
				call.closed = true
			} else {
				if fragment == nil || fragment.ID != "" && fragment.ID != call.ID || fragment.Function.Name != "" && fragment.Function.Name != call.Function.Name {
					return fmt.Errorf("cohere: invalid tool argument event")
				}
				call.args.WriteString(fragment.Function.Arguments)
			}
		case "message-end":
			reason := strings.ToUpper(event.Delta.FinishReason)
			if len(calls) == 0 && (!receivedAnswer || reason == "TOOL_CALLS") || strings.HasPrefix(reason, "ERROR") {
				return fmt.Errorf("cohere: stream returned no complete text answer")
			}
			if len(calls) > 0 && reason != "TOOL_CALLS" && reason != "COMPLETE" {
				return fmt.Errorf("cohere: incomplete tool stream")
			}
			var result []map[string]any
			for _, call := range calls {
				if !call.closed {
					return io.ErrUnexpectedEOF
				}
				result = append(result, map[string]any{"id": call.ID, "type": call.Type, "function": map[string]any{"name": call.Function.Name, "arguments": call.args.String()}})
			}
			if err := validateNativeToolCalls(config, result); err != nil {
				return err
			}
			counts, err := cohereStreamCounts(event.Response.Usage, event.Delta.Usage, event.Usage)
			if err != nil {
				return err
			}
			return finishToolStream(results, result, counts, modelUsage, sender)
		case "content-delta":
			content := event.Delta.Message.Content
			if content.Thinking != "" {
				if err := sender(nil, &content.Thinking); err != nil {
					return err
				}
			}
			if err := requestContext(api).Err(); err != nil {
				return err
			}
			if content.Text != "" {
				if err := sender(&content.Text, nil); err != nil {
					return err
				}
				receivedAnswer = receivedAnswer || strings.TrimSpace(content.Text) != ""
			}
		case "message-start", "content-start", "content-end", "citation-start", "citation-end":
			// Metadata events do not contain answer text.
		default:
			return fmt.Errorf("cohere: unsupported stream event")
		}
	}
	if err := requestContext(api).Err(); err != nil {
		return err
	}
	if err := scanner.Err(); err != nil {
		return err
	}
	return io.ErrUnexpectedEOF
}

func (c *CoHereModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	api = api.withContext(ctx)

	startUsage(modelUsage, "embedding")
	if len(texts) == 0 {
		return []EmbeddingData{}, nil
	}
	if name == nil || strings.TrimSpace(*name) == "" {
		return nil, fmt.Errorf("cohere: embedding model name is required")
	}
	dimension := 0
	if config != nil {
		dimension = config.Dimension
	}
	if dimension < 0 {
		return nil, fmt.Errorf("cohere: embedding dimension must be non-negative")
	}
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	var total common.ModelUsage
	completeUsage := modelUsage != nil
	vectors := make([][]float64, 0, len(texts))
	for start := 0; start < len(texts); start += 32 {
		end := min(start+32, len(texts))
		body := map[string]any{"model": *name, "texts": texts[start:end], "input_type": "search_document", "embedding_types": []string{"float"}}
		if config != nil && config.Query {
			body["input_type"] = "search_query"
		}
		if config != nil && config.Dimension > 0 {
			body["output_dimension"] = config.Dimension
		}
		resp, err := c.request(http.MethodPost, c.URLSuffix.Embedding, local, body)
		if err != nil {
			return nil, err
		}
		var result struct {
			ID         string      `json:"id"`
			Meta       cohereUsage `json:"meta"`
			Embeddings struct {
				Float [][]*float64 `json:"float"`
			} `json:"embeddings"`
			Error json.RawMessage `json:"error"`
		}
		decodeErr := decodeCoHereJSON(resp.Body, &result)
		resp.Body.Close()
		if decodeErr != nil {
			return nil, fmt.Errorf("cohere: decode embeddings: %w", decodeErr)
		}
		if len(result.Error) > 0 && string(result.Error) != "null" || len(result.Embeddings.Float) != end-start {
			return nil, fmt.Errorf("cohere: embedding count mismatch or provider error")
		}
		for _, raw := range result.Embeddings.Float {
			if len(raw) == 0 {
				return nil, fmt.Errorf("cohere: empty embedding")
			}
			if dimension == 0 {
				dimension = len(raw)
			}
			if len(raw) != dimension {
				return nil, fmt.Errorf("cohere: inconsistent embedding dimensions")
			}
			vector := make([]float64, len(raw))
			for i, value := range raw {
				if value == nil || math.IsInf(*value, 0) || math.IsNaN(*value) {
					return nil, fmt.Errorf("cohere: invalid embedding value")
				}
				vector[i] = *value
			}
			vectors = append(vectors, vector)
		}
		if completeUsage {
			counts, err := result.Meta.Tokens.counts()
			if err != nil {
				return nil, err
			}
			completeUsage = counts != nil
			counts.addRound(&total)
			total.RequestID = safeRequestID(result.ID, api)
		}
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	if completeUsage {
		modelUsage.RequestID = total.RequestID
		(&TokenUsage{PromptTokens: total.InputTokens, CompletionTokens: total.OutputTokens, TotalTokens: total.TotalTokens}).report(modelUsage)
	}
	return embeddingData(vectors), nil
}

func (c *CoHereModel) Rerank(ctx context.Context, name *string, query string, texts []string, api *APIConfig, config *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	api = api.withContext(ctx)

	return rerankHTTP(c.httpClient, c.BaseURL, c.URLSuffix.Rerank, name, query, texts, api, config, nil, rerankHTTPOptions{usage: modelUsage, metaTokens: true})
}

func (c *CoHereModel) ListModels(ctx context.Context, api *APIConfig) ([]ListModelResponse, error) {
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	names := []string{}
	seenTokens := map[string]bool{}
	token := ""
	for {
		suffix := c.URLSuffix.Models
		if token != "" {
			separator := "?"
			if strings.Contains(suffix, "?") {
				separator = "&"
			}
			suffix += separator + "page_token=" + url.QueryEscape(token)
		}
		resp, err := c.request(http.MethodGet, suffix, local, nil)
		if err != nil {
			return nil, err
		}
		var result struct {
			Models *[]struct {
				Name string `json:"name"`
			} `json:"models"`
			Next  string          `json:"next_page_token"`
			Error json.RawMessage `json:"error"`
		}
		decodeErr := decodeCoHereJSON(resp.Body, &result)
		resp.Body.Close()
		if decodeErr != nil {
			return nil, decodeErr
		}
		if result.Models == nil || len(result.Error) > 0 && string(result.Error) != "null" {
			return nil, fmt.Errorf("cohere: missing model list or provider error")
		}
		for _, item := range *result.Models {
			if strings.TrimSpace(item.Name) == "" {
				return nil, fmt.Errorf("cohere: invalid model name")
			}
			names = append(names, item.Name)
		}
		if err := requestContext(local).Err(); err != nil {
			return nil, err
		}
		if result.Next == "" {
			return ParseListModel(api, c.Name(), names, nil)
		}
		if seenTokens[result.Next] {
			return nil, fmt.Errorf("cohere: repeated model page token")
		}
		seenTokens[result.Next] = true
		token = result.Next
	}
}

func (c *CoHereModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	api = api.withContext(ctx)

	_, err := c.ListModels(ctx, api)
	return err
}

var _ ModelDriver = (*CoHereModel)(nil)
