package models

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"

	"multirag/internal/common"
)

// MinimaxModel implements Minimax text chat and reasoning streams with request cancellation.
type MinimaxModel struct {
	BaseURL    map[string]string
	URLSuffix  URLSuffix
	httpClient *http.Client
}

func NewMinimaxModel(baseURL map[string]string, urlSuffix URLSuffix) *MinimaxModel {
	return &MinimaxModel{
		BaseURL:    baseURL,
		URLSuffix:  urlSuffix,
		httpClient: &http.Client{Transport: hostedModelTransport(), CheckRedirect: rejectModelRedirect},
	}
}

func (m *MinimaxModel) Name() string {
	return "minimax"
}

func (m *MinimaxModel) ChatWithMessages(ctx context.Context, modelName string, messages []Message, apiConfig *APIConfig, modelConfig *ChatConfig, modelUsage *common.ModelUsage) (reply *ChatResponse, callErr error) {
	apiConfig = apiConfig.withContext(ctx)

	defer func() { reportChatUsage(modelUsage, apiConfig, reply, callErr) }()
	return m.chat(modelName, messages, apiConfig, modelConfig)
}

func minimaxChatBody(modelName string, messages []Message, config *ChatConfig, stream bool) (map[string]interface{}, error) {
	modelName = strings.TrimSpace(modelName)
	if modelName == "" {
		return nil, fmt.Errorf("minimax: model name is required")
	}
	body, err := boundChatBody(modelName, messages, config, stream)
	if err != nil {
		return nil, err
	}
	if config != nil && config.Thinking != nil {
		mode := "disabled"
		if *config.Thinking {
			mode = "adaptive"
			body["reasoning_split"] = true
		}
		body["thinking"] = map[string]string{"type": mode}
	}
	return body, nil
}

func (m *MinimaxModel) requestChat(body map[string]interface{}, config *APIConfig) (*http.Response, error) {
	if config == nil || config.APIKey == nil || strings.TrimSpace(*config.APIKey) == "" {
		return nil, fmt.Errorf("minimax: API key is required")
	}
	if m.URLSuffix.Chat == "" {
		return nil, fmt.Errorf("minimax: chat endpoint suffix is missing")
	}
	baseURL, err := resolveModelBaseURL(m.BaseURL, config.Region)
	if err != nil {
		return nil, err
	}
	data, err := json.Marshal(body)
	if err != nil {
		return nil, fmt.Errorf("minimax: encode request: %w", err)
	}
	req, err := http.NewRequestWithContext(requestContext(config), http.MethodPost, joinModelURL(baseURL, m.URLSuffix.Chat), bytes.NewReader(data))
	if err != nil {
		return nil, fmt.Errorf("minimax: create request: %w", err)
	}
	req.Header.Set("Authorization", "Bearer "+strings.TrimSpace(*config.APIKey))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json")
	if body["stream"] == true {
		req.Header.Set("Accept", "text/event-stream")
	}
	resp, err := m.httpClient.Do(req)
	if err != nil {
		return nil, fmt.Errorf("minimax: send request: %w", err)
	}
	if resp.StatusCode != http.StatusOK {
		defer resp.Body.Close()
		return nil, minimaxHTTPError(resp)
	}
	return resp, nil
}

func (m *MinimaxModel) chat(modelName string, messages []Message, apiConfig *APIConfig, config *ChatConfig) (*ChatResponse, error) {
	apiConfig, cancelCall := modelCallConfig(requestContext(apiConfig), apiConfig)
	defer cancelCall()
	body, err := minimaxChatBody(modelName, messages, config, false)
	if err != nil {
		return nil, err
	}
	resp, err := m.requestChat(body, apiConfig)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if config != nil && config.Tools != nil {
		return decodeBoundToolResponse(resp.Body, apiConfig)
	}
	var result struct {
		aliyunChatResponse
		wireUsage
		minimaxStatus
	}
	if err := decodeBoundedModelJSON(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("minimax: decode response: %w", err)
	}
	if err := result.minimaxStatus.err(result.Error); err != nil {
		return nil, err
	}
	if len(result.Error) != 0 && string(result.Error) != "null" {
		return nil, fmt.Errorf("minimax: provider returned an error")
	}
	if len(result.Choices) == 0 || result.Choices[0].Message.Content == nil || *result.Choices[0].Message.Content == "" {
		return nil, fmt.Errorf("minimax: no text answer")
	}
	message := result.Choices[0].Message
	// Reasoning is optional, including when the provider enables thinking by default.
	if message.ReasoningContent != nil {
		reasoning := strings.TrimPrefix(*message.ReasoningContent, "\n")
		message.ReasoningContent = &reasoning
	}
	return &ChatResponse{requestID: result.id(), Answer: message.Content, ReasoningContent: message.ReasoningContent, Usage: extractUsageFromMap(result.Usage)}, nil
}

func (m *MinimaxModel) ChatStreamlyWithSender(ctx context.Context, modelName string, messages []Message, apiConfig *APIConfig, modelConfig *ChatConfig, modelUsage *common.ModelUsage, sender func(*string, *string) error) error {
	apiConfig, cancelCall := modelStreamConfig(ctx, apiConfig)
	defer cancelCall()
	results := resetToolStream(modelConfig, modelUsage)
	var usage chatStreamUsage
	if sender == nil {
		return fmt.Errorf("stream sender is required")
	}
	body, err := minimaxChatBody(modelName, messages, modelConfig, true)
	if err != nil {
		return err
	}
	resp, err := m.requestChat(body, apiConfig)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if modelConfig != nil && modelConfig.Tools != nil {
		return readIndexedToolStream(resp.Body, apiConfig, true, sender, modelConfig, modelUsage)
	}
	scanner := bufio.NewScanner(resp.Body)
	scanner.Buffer(make([]byte, 64*1024), 4*1024*1024)
	receivedAnswer, finished := false, false
	for scanner.Scan() {
		line := scanner.Text()
		if !strings.HasPrefix(line, "data:") {
			continue
		}
		data := strings.TrimSpace(strings.TrimPrefix(line, "data:"))
		if data == "" {
			continue
		}
		if data == "[DONE]" {
			if err := requestContext(apiConfig).Err(); err != nil {
				return err
			}
			if !receivedAnswer {
				return fmt.Errorf("minimax: stream returned no text answer")
			}
			return usage.finish(apiConfig, results, modelUsage, sender)
		}
		var event struct {
			wireUsage
			minimaxStatus
			Choices []struct {
				Delta struct {
					Content          *string `json:"content"`
					ReasoningContent *string `json:"reasoning_content"`
				} `json:"delta"`
				FinishReason *string `json:"finish_reason"`
			} `json:"choices"`
			Error json.RawMessage `json:"error"`
		}
		if err := json.Unmarshal([]byte(data), &event); err != nil {
			return fmt.Errorf("minimax: decode stream: %w", err)
		}
		if err := event.minimaxStatus.err(event.Error); err != nil {
			return err
		}
		if len(event.Error) != 0 && string(event.Error) != "null" {
			return fmt.Errorf("minimax: provider stream error")
		}
		usage.accept(event.wireUsage)
		if len(event.Choices) == 0 {
			continue
		}
		if reason := event.Choices[0].FinishReason; reason != nil && *reason != "" {
			finished = true
		}
		delta := event.Choices[0].Delta
		if delta.ReasoningContent != nil && *delta.ReasoningContent != "" {
			if err := sender(nil, delta.ReasoningContent); err != nil {
				return err
			}
		}
		if delta.Content != nil && *delta.Content != "" {
			if err := sender(delta.Content, nil); err != nil {
				return err
			}
			receivedAnswer = true
		}
	}
	if err := scanner.Err(); err != nil {
		return fmt.Errorf("minimax: read stream: %w", err)
	}
	// Native MiniMax may terminate after finish_reason without an OpenAI [DONE].
	// Wait for EOF so a later provider/transport error still wins over completion.
	if finished && receivedAnswer {
		if err := requestContext(apiConfig).Err(); err != nil {
			return err
		}
		return usage.finish(apiConfig, results, modelUsage, sender)
	}
	return io.ErrUnexpectedEOF
}

func (m *MinimaxModel) Embed(ctx context.Context, modelName *string, texts []string, apiConfig *APIConfig, embeddingConfig *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	return nil, fmt.Errorf("embedding is not implemented for %s", m.Name())
}

func (m *MinimaxModel) ListModels(ctx context.Context, apiConfig *APIConfig) ([]ListModelResponse, error) {
	apiConfig, cancelCall := modelCallConfig(ctx, apiConfig)
	defer cancelCall()
	if apiConfig == nil || apiConfig.APIKey == nil || strings.TrimSpace(*apiConfig.APIKey) == "" {
		return nil, fmt.Errorf("minimax: API key is required")
	}
	if m.URLSuffix.Models == "" {
		return nil, fmt.Errorf("minimax: models endpoint suffix is missing")
	}
	baseURL, err := resolveModelBaseURL(m.BaseURL, apiConfig.Region)
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(requestContext(apiConfig), http.MethodGet, joinModelURL(baseURL, m.URLSuffix.Models), http.NoBody)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Authorization", "Bearer "+strings.TrimSpace(*apiConfig.APIKey))
	resp, err := m.httpClient.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, minimaxHTTPError(resp)
	}
	var result struct {
		minimaxStatus
		Error json.RawMessage  `json:"error"`
		Data  *[]ModelListItem `json:"data"`
	}
	if err := decodeBoundedModelJSON(resp.Body, &result); err != nil {
		return nil, fmt.Errorf("minimax: decode model list: %w", err)
	}
	if err := result.minimaxStatus.err(result.Error); err != nil {
		return nil, err
	}
	if len(result.Error) != 0 && string(result.Error) != "null" {
		return nil, fmt.Errorf("minimax: provider returned an error")
	}
	if result.Data == nil {
		return nil, fmt.Errorf("minimax: missing model list")
	}
	names := make([]string, 0, len(*result.Data))
	for _, model := range *result.Data {
		if strings.TrimSpace(model.ID) == "" {
			return nil, fmt.Errorf("minimax: missing model ID")
		}
		names = append(names, strings.TrimSpace(model.ID))
	}
	return ParseListModel(apiConfig, m.Name(), names, nil)
}

func (m *MinimaxModel) Balance(ctx context.Context, apiConfig *APIConfig) (map[string]interface{}, error) {
	return nil, fmt.Errorf("balance query is not implemented for %s", m.Name())
}

func (m *MinimaxModel) CheckConnection(ctx context.Context, apiConfig *APIConfig) error {
	apiConfig = apiConfig.withContext(ctx)

	names, err := m.ListModels(ctx, apiConfig)
	if err != nil {
		return err
	}
	if len(names) == 0 {
		return fmt.Errorf("minimax: empty model list")
	}
	return nil
}

func (m *MinimaxModel) Rerank(ctx context.Context, modelName *string, query string, texts []string, apiConfig *APIConfig, rerankConfig *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	return nil, fmt.Errorf("%s: rerank is not supported", m.Name())
}

// MiniMax returns business errors even on HTTP 200. Keep retry signals and
// numeric codes, never the provider's free-form text or the request body.
type minimaxStatus struct {
	BaseResponse *struct {
		StatusCode int    `json:"status_code"`
		StatusMsg  string `json:"status_msg"`
	} `json:"base_resp"`
}

func modelLimitReason(message string) string {
	value := strings.ToLower(message)
	switch {
	case strings.Contains(value, "frequency limit"):
		return "frequency limit reached (rate limit)"
	case strings.Contains(value, "rate limit"), strings.Contains(value, "rate_limit"), strings.Contains(value, "too many requests"), strings.TrimSpace(value) == "429":
		return "rate limit exceeded"
	}
	return ""
}

func (s minimaxStatus) err(raw json.RawMessage) error {
	if base := s.BaseResponse; base != nil && base.StatusCode != 0 {
		reason := modelLimitReason(base.StatusMsg)
		if reason == "" {
			reason = "provider error"
		}
		return fmt.Errorf("minimax: %s (status_code %d)", reason, base.StatusCode)
	}
	if modelResponseHasError(raw) {
		var detail struct {
			Message string          `json:"message"`
			Type    string          `json:"type"`
			Code    json.RawMessage `json:"code"`
		}
		if json.Unmarshal(raw, &detail) == nil {
			for _, value := range []string{detail.Message, detail.Type, strings.Trim(string(detail.Code), `"`)} {
				if reason := modelLimitReason(value); reason != "" {
					return fmt.Errorf("provider: %s", reason)
				}
			}
		}
	}
	return nil
}

func minimaxHTTPError(resp *http.Response) error {
	var body struct {
		minimaxStatus
		Error json.RawMessage `json:"error"`
	}
	if raw, err := io.ReadAll(io.LimitReader(resp.Body, 64<<10)); err == nil && json.Unmarshal(raw, &body) == nil {
		if err := body.minimaxStatus.err(body.Error); err != nil {
			return fmt.Errorf("minimax HTTP %d: %w", resp.StatusCode, err)
		}
	}
	return fmt.Errorf("minimax: request failed (HTTP %d)", resp.StatusCode)
}
