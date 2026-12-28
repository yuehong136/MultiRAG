package models

import (
	"context"
	"fmt"
	"strings"
	"time"

	"multirag/internal/common"
)

type JieKouAIModel struct{ *openAIChatDriver }

func NewJieKouAIModel(urls map[string]string, suffix URLSuffix) *JieKouAIModel {
	suffix.Chat = strings.Trim(strings.TrimSpace(suffix.Chat), "/")
	suffix.Models = strings.Trim(strings.TrimSpace(suffix.Models), "/")
	suffix.Embedding = strings.Trim(strings.TrimSpace(suffix.Embedding), "/")
	suffix.Rerank = strings.Trim(strings.TrimSpace(suffix.Rerank), "/")
	driver := newOpenAIChatDriver(urls, suffix, "Jiekou.AI", jieKouAIChatBody)
	driver.accept = "application/json"
	driver.strictStream, driver.terminalWithoutDelta = true, true
	driver.streamIdleTimeout = 60 * time.Second
	return &JieKouAIModel{driver}
}

func jieKouAIChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]any, error) {
	// The selected method controls the wire mode, including conflicting options.
	body, err := openAIChatBody(strings.TrimSpace(name), messages, config, stream)
	if err != nil {
		return nil, err
	}
	if stream {
		body["stream_options"] = map[string]bool{"include_usage": true}
	}
	if config != nil {
		if config.Thinking != nil {
			body["enable_thinking"] = *config.Thinking
		}
		if stream && config.DoSample != nil {
			body["do_sample"] = *config.DoSample
		}
	}
	return body, nil
}

// Copy the normalized name; caller-owned configuration may be used concurrently.
func jieKouAIModelName(name *string) *string {
	if name == nil {
		return nil
	}
	value := strings.TrimSpace(*name)
	return &value
}

func (j *JieKouAIModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	api = api.withContext(ctx)

	return embedHTTPWithConfig(j.httpClient, j.BaseURL, j.URLSuffix.Embedding, jieKouAIModelName(name), texts, api, config, embeddingHTTPOptions{usage: modelUsage})
}

func (j *JieKouAIModel) Rerank(ctx context.Context, name *string, query string, texts []string, api *APIConfig, config *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	api = api.withContext(ctx)

	if len(texts) > 0 && strings.TrimSpace(query) == "" {
		startUsage(modelUsage, "rerank")
		return nil, fmt.Errorf("jiekouai: rerank query is required")
	}
	return rerankHTTP(j.httpClient, j.BaseURL, j.URLSuffix.Rerank, jieKouAIModelName(name), strings.TrimSpace(query), texts, api, config, map[string]any{"return_documents": nil}, rerankHTTPOptions{usage: modelUsage})
}

func (j *JieKouAIModel) ListModels(ctx context.Context, api *APIConfig) ([]ListModelResponse, error) {
	api = api.withContext(ctx)

	names, err := listStrictHostedModels(j.openAIChatDriver, api)
	return ParseListModel(api, j.Name(), names, err)
}

func (j *JieKouAIModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	api = api.withContext(ctx)

	_, err := j.ListModels(ctx, api)
	return err
}

var _ ModelDriver = (*JieKouAIModel)(nil)
