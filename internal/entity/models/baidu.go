package models

import (
	"context"
	"fmt"
	"net/http"
	"strings"

	"multirag/internal/common"
)

// BaiduModel implements Qianfan chat, embeddings, reranking and model discovery.
type BaiduModel struct{ *openAIChatDriver }

func NewBaiduModel(baseURL map[string]string, suffix URLSuffix) *BaiduModel {
	d := newOpenAIChatDriver(baseURL, suffix, "BaiduYiyan", baiduChatBody)
	d.waitForStreamEOF = true
	return &BaiduModel{d}
}

func baiduChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]interface{}, error) {
	body, err := openAIChatBody(name, messages, config, stream)
	if err != nil || config == nil {
		return body, err
	}
	addBoundChatTools(body, config, stream)
	if stream && config.DoSample != nil {
		body["do_sample"] = *config.DoSample
	}
	if config.Thinking == nil {
		return body, nil
	}
	lowerName := strings.ToLower(name)
	if strings.HasPrefix(lowerName, "qwen") || strings.HasPrefix(lowerName, "ernie") {
		body["enable_thinking"] = *config.Thinking
		return body, nil
	}
	mode := "disabled"
	if *config.Thinking {
		mode = "enabled"
		if strings.Contains(lowerName, "deepseek-v4") {
			effort := "high"
			if config.Effort != nil {
				effort = *config.Effort
			}
			switch effort {
			case "none", "low", "medium":
				mode = "disabled"
			case "high", "default":
				body["reasoning_effort"] = "high"
			default:
				body["reasoning_effort"] = effort
			}
		}
	}
	body["thinking"] = map[string]string{"type": mode}
	return body, nil
}

func (b *BaiduModel) ChatWithMessages(ctx context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage) (reply *ChatResponse, callErr error) {
	api = api.withContext(ctx)

	defer func() { reportChatUsage(modelUsage, api, reply, callErr) }()
	if config != nil && config.Tools != nil {
		local, cancel := modelCallConfig(ctx, api)
		defer cancel()
		body, err := baiduChatBody(name, messages, config, false)
		if err != nil {
			return nil, err
		}
		response, err := b.request(http.MethodPost, b.URLSuffix.Chat, local, body)
		if err != nil {
			return nil, err
		}
		defer response.Body.Close()
		return decodeBoundToolResponse(response.Body, local)
	}
	response, err := b.openAIChatDriver.ChatWithMessages(ctx, name, messages, api, config, modelUsage)
	if err != nil {
		return nil, err
	}
	if response.ReasoningContent != nil {
		reason := strings.TrimPrefix(*response.ReasoningContent, "\n")
		response.ReasoningContent = &reason
	}
	return response, nil
}

func (b *BaiduModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	local, cancel := modelCallConfig(ctx, api)
	defer cancel()
	return embedHTTPWithConfig(b.httpClient, b.BaseURL, b.URLSuffix.Embedding, name, texts, local, config)
}

func (b *BaiduModel) Rerank(ctx context.Context, name *string, query string, texts []string, api *APIConfig, config *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	api = api.withContext(ctx)

	return rerankHTTP(b.httpClient, b.BaseURL, b.URLSuffix.Rerank, name, query, texts, api, config, map[string]any{"return_documents": nil})
}

var _ ModelDriver = (*BaiduModel)(nil)

func (b *BaiduModel) ChatStreamlyWithSender(ctx context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage, sender func(*string, *string) error) error {
	api = api.withContext(ctx)

	resetToolStream(config, modelUsage)
	if config == nil || config.Tools == nil {
		return b.openAIChatDriver.ChatStreamlyWithSender(ctx, name, messages, api, config, modelUsage, sender)
	}
	if sender == nil {
		return fmt.Errorf("model stream sender is required")
	}
	local, cancel := modelStreamConfig(ctx, api)
	defer cancel()
	body, err := baiduChatBody(name, messages, config, true)
	if err != nil {
		return err
	}
	response, err := b.request(http.MethodPost, b.URLSuffix.Chat, local, body)
	if err != nil {
		return err
	}
	defer response.Body.Close()
	return readIndexedToolStream(response.Body, local, true, sender, config, modelUsage)
}
