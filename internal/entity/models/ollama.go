package models

import (
	"bufio"
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"maps"
	"net/http"
	"strings"
	"time"

	"multirag/internal/common"
)

// OllamaModel uses the native chat protocol, including NDJSON streaming.
type OllamaModel struct {
	*DummyModel
	httpClient        *http.Client
	streamIdleTimeout time.Duration
}

func NewOllamaModel(baseURL map[string]string, suffix URLSuffix) *OllamaModel {
	return &OllamaModel{DummyModel: NewDummyModel(maps.Clone(baseURL), suffix), httpClient: &http.Client{Transport: localModelTransport(), CheckRedirect: rejectModelRedirect}, streamIdleTimeout: 60 * time.Second}
}
func (o *OllamaModel) Name() string { return "Ollama" }

func ollamaBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]any, error) {
	if strings.TrimSpace(name) == "" {
		return nil, fmt.Errorf("ollama: model name is required")
	}
	if err := validateHostedGeneration(config); err != nil {
		return nil, err
	}
	if err := ValidateMessages(messages); err != nil {
		return nil, err
	}
	history := make([]map[string]any, 0, len(messages))
	toolNames := make(map[string]string)
	for _, message := range messages {
		role := message.Role
		if role == "model" {
			role = "assistant"
		}
		item := map[string]any{"role": role}
		if message.ReasoningContent != nil {
			item["thinking"] = *message.ReasoningContent
		}
		if len(message.ToolCalls) > 0 {
			if role != "assistant" {
				return nil, fmt.Errorf("ollama: tool request requires assistant role")
			}
			calls, err := toolCallsFromInternal(message.ToolCalls)
			if err != nil {
				return nil, err
			}
			native := make([]map[string]any, 0, len(calls))
			for _, call := range calls {
				toolNames[call.ID] = call.Function.Name
				native = append(native, map[string]any{"function": map[string]any{"name": call.Function.Name, "arguments": json.RawMessage(call.Function.Arguments)}})
			}
			item["tool_calls"] = native
		}
		if role == "tool" {
			name, ok := toolNames[message.ToolCallID]
			if !ok {
				return nil, fmt.Errorf("ollama: tool result has no matching request")
			}
			item["tool_name"] = name
		}
		if message.Content == nil && len(message.ToolCalls) > 0 {
			item["content"] = ""
		} else if text, ok := message.Content.(string); ok {
			item["content"] = text
		} else {
			parts, err := ContentParts(message.Content)
			if err != nil {
				return nil, err
			}
			var texts, images []string
			for _, part := range parts {
				switch part["type"] {
				case "text":
					texts = append(texts, part["text"].(string))
				case "image_url":
					raw := part["image_url"].(map[string]any)["url"].(string)
					_, data, err := imageData(raw)
					if err != nil {
						return nil, fmt.Errorf("ollama: images require base64 data URLs; remote image fetching is not supported")
					}
					images = append(images, base64.StdEncoding.EncodeToString(data))
				default:
					return nil, fmt.Errorf("ollama: unsupported content part %s", part["type"])
				}
			}
			item["content"] = strings.Join(texts, "\n")
			if len(images) > 0 {
				item["images"] = images
			}
		}
		history = append(history, item)
	}
	body := map[string]any{"model": name, "messages": history, "stream": stream}
	options := map[string]any{}
	if config != nil {
		if config.Tools != nil && (config.ToolChoice == nil || !strings.EqualFold(*config.ToolChoice, "none")) {
			body["tools"] = config.Tools
		}
		if config.MaxTokens != nil {
			options["num_predict"] = *config.MaxTokens
		}
		if config.Temperature != nil {
			options["temperature"] = *config.Temperature
		}
		if config.TopP != nil {
			options["top_p"] = *config.TopP
		}
		if config.Stop != nil {
			options["stop"] = *config.Stop
		}
		if config.Thinking != nil {
			body["think"] = *config.Thinking
		}
		if config.Effort != nil && *config.Effort != "" && *config.Effort != "default" && (config.Thinking == nil || *config.Thinking) {
			body["think"] = *config.Effort
		}
	}
	if len(options) > 0 {
		body["options"] = options
	}
	return body, nil
}
func (o *OllamaModel) request(method, suffix string, api *APIConfig, body any) (*http.Response, error) {
	var region *string
	if api != nil {
		region = api.Region
	}
	base, err := resolveModelBaseURL(o.BaseURL, region)
	if err != nil {
		return nil, err
	}
	if suffix == "" {
		return nil, fmt.Errorf("ollama: endpoint suffix is missing")
	}
	var reader io.Reader
	if body != nil {
		data, err := json.Marshal(body)
		if err != nil {
			return nil, err
		}
		reader = bytes.NewReader(data)
	}
	req, err := http.NewRequestWithContext(requestContext(api), method, joinModelURL(base, suffix), reader)
	if err != nil {
		return nil, err
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if api != nil && api.APIKey != nil && strings.TrimSpace(*api.APIKey) != "" {
		req.Header.Set("Authorization", "Bearer "+strings.TrimSpace(*api.APIKey))
	}
	response, err := o.httpClient.Do(req)
	if err != nil {
		return nil, fmt.Errorf("ollama request: %w", err)
	}
	if response.StatusCode != http.StatusOK {
		response.Body.Close()
		return nil, fmt.Errorf("ollama: HTTP %d", response.StatusCode)
	}
	return response, nil
}

type ollamaResponse struct {
	Message struct {
		Content   *string `json:"content"`
		Thinking  *string `json:"thinking"`
		ToolCalls []struct {
			ID       string `json:"id"`
			Function struct {
				Name      string                     `json:"name"`
				Arguments map[string]json.RawMessage `json:"arguments"`
			} `json:"function"`
		} `json:"tool_calls"`
	} `json:"message"`
	PromptEvalCount *int            `json:"prompt_eval_count"`
	EvalCount       *int            `json:"eval_count"`
	Done            bool            `json:"done"`
	Error           json.RawMessage `json:"error"`
}

// Native tool arguments are objects. Convert once at the boundary and provide
// stable IDs for the tool loop when Ollama omits them.
func (r *ollamaResponse) appendCalls(calls []map[string]any) ([]map[string]any, error) {
	for _, call := range r.Message.ToolCalls {
		id := call.ID
		if id == "" {
			id = fmt.Sprintf("call_%d", len(calls))
		}
		arguments := "{}"
		if call.Function.Arguments != nil {
			raw, err := json.Marshal(call.Function.Arguments)
			if err != nil {
				return nil, err
			}
			arguments = string(raw)
		}
		calls = append(calls, map[string]any{"id": id, "type": "function", "function": map[string]any{"name": call.Function.Name, "arguments": arguments}})
	}
	return calls, nil
}

func (r *ollamaResponse) usage() (*TokenUsage, error) {
	return (&replyUsage{Prompt: r.PromptEvalCount, Completion: r.EvalCount}).counts()
}

func (o *OllamaModel) ChatWithMessages(ctx context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage) (reply *ChatResponse, callErr error) {
	defer func() { reportChatUsage(modelUsage, api, reply, callErr) }()
	api = api.withContext(ctx)

	body, err := ollamaBody(name, messages, config, false)
	if err != nil {
		return nil, err
	}
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	response, err := o.request(http.MethodPost, o.URLSuffix.Chat, local, body)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	var payload ollamaResponse
	if err := decodeBoundedModelJSON(response.Body, &payload); err != nil {
		return nil, err
	}
	if len(payload.Error) > 0 && string(payload.Error) != "null" {
		return nil, fmt.Errorf("ollama: provider error")
	}
	result := &ChatResponse{Answer: payload.Message.Content, ReasoningContent: payload.Message.Thinking}
	if !payload.Done {
		return nil, io.ErrUnexpectedEOF
	}
	result.ToolCalls, err = payload.appendCalls(nil)
	if err != nil {
		return nil, err
	}
	if err := validateNativeToolCalls(config, result.ToolCalls); err != nil {
		return nil, err
	}
	result.Usage, err = payload.usage()
	if err != nil {
		return nil, err
	}
	if err := ValidateChatResponse(result); err != nil && len(result.ToolCalls) == 0 {
		return nil, err
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	return result, nil
}

func (o *OllamaModel) ChatStreamlyWithSender(parent context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage, sender func(*string, *string) error) (streamErr error) {
	results := resetToolStream(config, modelUsage)
	defer func() {
		if streamErr != nil {
			resetToolStream(results, modelUsage)
		}
	}()
	api, cancelCall := modelStreamConfig(parent, api)
	defer cancelCall()
	if sender == nil {
		return fmt.Errorf("ollama: sender is required")
	}
	body, err := ollamaBody(name, messages, config, true)
	if err != nil {
		return err
	}
	ctx, cancel := context.WithCancelCause(requestContext(api))
	defer cancel(nil)
	local := APIConfig{Context: ctx}
	if api != nil {
		local = *api
		local.Context = ctx
	}
	api = &local
	timeout := o.streamIdleTimeout
	if timeout <= 0 {
		timeout = 60 * time.Second
	}
	idleErr := fmt.Errorf("ollama: stream idle timeout: %w", context.DeadlineExceeded)
	timer := time.AfterFunc(timeout, func() { cancel(idleErr) })
	defer func() {
		timer.Stop()
		if context.Cause(ctx) == idleErr {
			streamErr = idleErr
		}
	}()
	response, err := o.request(http.MethodPost, o.URLSuffix.Chat, api, body)
	if err != nil {
		return err
	}
	defer response.Body.Close()
	scanner := bufio.NewScanner(&activeModelStream{ReadCloser: response.Body, active: func() { timer.Reset(timeout) }})
	scanner.Buffer(make([]byte, 64*1024), 4*1024*1024)
	var calls []map[string]any
	received := false
	for {
		var payload ollamaResponse
		if !scanner.Scan() {
			if err := requestContext(api).Err(); err != nil {
				return err
			}
			if err := scanner.Err(); err != nil {
				return err
			}
			return io.ErrUnexpectedEOF
		}
		if strings.TrimSpace(scanner.Text()) == "" {
			continue
		}
		if err := requestContext(api).Err(); err != nil {
			return err
		}
		if err := json.Unmarshal(scanner.Bytes(), &payload); err != nil {
			return err
		}
		if len(payload.Error) > 0 && string(payload.Error) != "null" {
			return fmt.Errorf("ollama: provider stream error")
		}
		calls, err = payload.appendCalls(calls)
		if err != nil {
			return err
		}
		if r := payload.Message.Thinking; r != nil && *r != "" {
			if err := sender(nil, r); err != nil {
				return err
			}
		}
		if err := requestContext(api).Err(); err != nil {
			return err
		}
		if c := payload.Message.Content; c != nil && *c != "" {
			received = received || strings.TrimSpace(*c) != ""
			if err := sender(c, nil); err != nil {
				return err
			}
		}
		if payload.Done {
			if err := validateNativeToolCalls(config, calls); err != nil {
				return err
			}
			if !received && len(calls) == 0 {
				return fmt.Errorf("ollama: stream returned no answer")
			}
			if err := requestContext(api).Err(); err != nil {
				return err
			}
			counts, err := payload.usage()
			if err != nil {
				return err
			}
			return finishToolStream(results, calls, counts, modelUsage, sender)
		}
	}
}
func (o *OllamaModel) ListModels(ctx context.Context, api *APIConfig) ([]ListModelResponse, error) {
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	response, err := o.request(http.MethodGet, o.URLSuffix.Models, local, nil)
	if err != nil {
		return nil, err
	}
	defer response.Body.Close()
	var payload struct {
		Models *[]struct {
			Name  string `json:"name"`
			Model string `json:"model"`
		} `json:"models"`
		Error json.RawMessage `json:"error"`
	}
	if err := decodeBoundedModelJSON(response.Body, &payload); err != nil {
		return nil, err
	}
	if payload.Models == nil || (len(payload.Error) > 0 && string(payload.Error) != "null") {
		return nil, fmt.Errorf("ollama: invalid model list")
	}
	names := make([]string, 0, len(*payload.Models))
	seen := make(map[string]bool, len(*payload.Models))
	for _, model := range *payload.Models {
		name := strings.TrimSpace(model.Name)
		if name == "" {
			name = strings.TrimSpace(model.Model)
		}
		if name == "" {
			continue
		}
		if seen[name] {
			return nil, fmt.Errorf("ollama: duplicate model name")
		}
		seen[name] = true
		names = append(names, name)
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	return ParseListModel(api, o.Name(), names, nil)
}
func (o *OllamaModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	api = api.withContext(ctx)
	_, err := o.ListModels(ctx, api)
	return err
}

// Embed uses the native batch endpoint. Explicit OpenAI-compatible endpoints
// remain usable by existing configured instances.
func (o *OllamaModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	api = api.withContext(ctx)

	if strings.Trim(o.URLSuffix.Embedding, "/") != "api/embed" {
		return embedHTTPWithConfig(o.httpClient, o.BaseURL, o.URLSuffix.Embedding, name, texts, api, config, embeddingHTTPOptions{optionalAPIKey: true, fallbackRegion: true})
	}
	if len(texts) == 0 {
		return []EmbeddingData{}, nil
	}
	if name == nil || strings.TrimSpace(*name) == "" {
		return nil, fmt.Errorf("ollama: embedding model required")
	}
	dimension := 0
	if config != nil {
		dimension = config.Dimension
	}
	if dimension < 0 {
		return nil, fmt.Errorf("embedding dimension must be non-negative")
	}
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	result := make([]EmbeddingData, 0, len(texts))
	for start := 0; start < len(texts); start += 32 {
		end := min(start+32, len(texts))
		body := map[string]any{"model": *name, "input": texts[start:end]}
		if config != nil && config.Dimension > 0 {
			body["dimensions"] = config.Dimension
		}
		resp, err := o.request(http.MethodPost, o.URLSuffix.Embedding, local, body)
		if err != nil {
			return nil, err
		}
		var raw struct {
			Embeddings [][]*float64    `json:"embeddings"`
			Error      json.RawMessage `json:"error"`
		}
		err = decodeBoundedModelJSON(resp.Body, &raw)
		resp.Body.Close()
		if err != nil {
			return nil, fmt.Errorf("ollama: invalid embedding response: %w", err)
		}
		if len(raw.Error) > 0 && string(raw.Error) != "null" {
			return nil, fmt.Errorf("ollama: embedding provider error")
		}
		if len(raw.Embeddings) != end-start {
			return nil, fmt.Errorf("ollama: embedding count mismatch")
		}
		for i, values := range raw.Embeddings {
			if dimension == 0 {
				dimension = len(values)
			}
			if len(values) != dimension || dimension == 0 {
				return nil, fmt.Errorf("ollama: inconsistent embedding dimensions")
			}
			vector := make([]float64, len(values))
			for j, value := range values {
				if value == nil {
					return nil, fmt.Errorf("ollama: missing embedding value")
				}
				vector[j] = *value
			}
			if err := ValidateEmbeddings([][]float64{vector}, 1); err != nil {
				return nil, err
			}
			result = append(result, EmbeddingData{Index: start + i, Embedding: vector})
		}
	}
	if err := requestContext(local).Err(); err != nil {
		return nil, err
	}
	return result, nil
}
