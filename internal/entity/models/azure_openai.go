package models

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"net/http"
	"net/url"
	"strings"
	"time"

	"multirag/internal/common"
)

const azureOpenAIAPIVersion = "2024-10-21"

// AzureOpenAIModel uses tenant deployment IDs and an endpoint including /openai.
type AzureOpenAIModel struct {
	*DummyModel
	httpClient        *http.Client
	streamIdleTimeout time.Duration
}

func NewAzureOpenAIModel(urls map[string]string, suffix URLSuffix) *AzureOpenAIModel {
	return &AzureOpenAIModel{
		DummyModel:        NewDummyModel(maps.Clone(urls), suffix),
		httpClient:        &http.Client{Transport: hostedModelTransport(), CheckRedirect: rejectModelRedirect},
		streamIdleTimeout: 60 * time.Second,
	}
}

func (a *AzureOpenAIModel) Name() string { return "azure-openai" }

// The instance form stores an explicit version together with its credential.
// Direct clients without a version use the deployment API's default.
func azureRequestCredentials(raw string) (string, string, error) {
	key, version := strings.TrimSpace(raw), azureOpenAIAPIVersion
	if strings.HasPrefix(key, "{") {
		var selected struct {
			Key     string  `json:"api_key"`
			Version *string `json:"api_version"`
		}
		if err := json.Unmarshal([]byte(key), &selected); err != nil {
			return "", "", fmt.Errorf("invalid Azure OpenAI credentials")
		}
		key = strings.TrimSpace(selected.Key)
		if selected.Version != nil {
			version = *selected.Version
		}
	}
	if key == "" || strings.HasPrefix(key, "[") || strings.HasPrefix(key, "{") || strings.ContainsAny(key, "\r\n") {
		return "", "", fmt.Errorf("invalid Azure OpenAI API key")
	}
	if version != "preview" && version != "latest" {
		if _, err := time.Parse(time.DateOnly, strings.TrimSuffix(version, "-preview")); err != nil {
			return "", "", fmt.Errorf("invalid Azure OpenAI API version")
		}
	}
	return key, version, nil
}

func azureOpenAISuffix(suffix, version string) string {
	if suffix == "" {
		return ""
	}
	return suffix + "?api-version=" + url.QueryEscape(version)
}

func azureOpenAIChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]any, error) {
	if stream && config != nil && config.Stream != nil && !*config.Stream {
		return nil, fmt.Errorf("Azure OpenAI: stream must be true")
	}
	body, err := openAIChatBody(name, messages, config, stream)
	delete(body, "model")
	return body, err
}

// adapter never changes the catalog, caller configuration or another deployment.
func (a *AzureOpenAIModel) adapter(deployment string, api *APIConfig) (*openAIChatDriver, *APIConfig, error) {
	var region *string
	if api != nil {
		region = api.Region
	}
	base, err := resolveModelBaseURL(a.BaseURL, region)
	if err != nil {
		return nil, nil, err
	}
	parsed, err := url.Parse(base)
	if err != nil || parsed.Scheme != "http" && parsed.Scheme != "https" || parsed.Host == "" || parsed.User != nil || parsed.RawQuery != "" || parsed.Fragment != "" {
		return nil, nil, fmt.Errorf("invalid Azure OpenAI base URL")
	}
	if deployment != "" {
		if strings.TrimSpace(deployment) != deployment || deployment == "." || deployment == ".." {
			return nil, nil, fmt.Errorf("invalid Azure OpenAI deployment")
		}
		base += "/deployments/" + url.PathEscape(deployment)
	}
	local := APIConfig{}
	if api != nil {
		local = *api
	}
	local.Region = nil
	if local.APIKey == nil {
		return nil, nil, fmt.Errorf("Azure OpenAI API key is required")
	}
	key, version, err := azureRequestCredentials(*local.APIKey)
	if err != nil {
		return nil, nil, err
	}
	local.APIKey = &key
	suffix := URLSuffix{
		Chat:      azureOpenAISuffix(a.URLSuffix.Chat, version),
		Models:    azureOpenAISuffix(a.URLSuffix.Models, version),
		Embedding: azureOpenAISuffix(a.URLSuffix.Embedding, version),
	}
	driver := newOpenAIChatDriver(map[string]string{"default": base}, suffix, a.Name(), azureOpenAIChatBody)
	driver.parser = OpenAIParserConfig
	driver.parser.RequestStreamUsage = version >= "2024-09-01"
	driver.httpClient, driver.authHeader = a.httpClient, apiKeyHeader
	driver.streamIdleTimeout, driver.strictDiscovery = a.streamIdleTimeout, true
	driver.strictStream = true
	driver.azureContentFilter, driver.waitForStreamEOF = true, true
	return driver, &local, nil
}

func (a *AzureOpenAIModel) ChatWithMessages(ctx context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage) (*ChatResponse, error) {
	startUsage(modelUsage, "chat")
	api = api.withContext(ctx)

	if strings.TrimSpace(name) == "" {
		return nil, fmt.Errorf("Azure OpenAI deployment is required")
	}
	driver, local, err := a.adapter(name, api)
	if err != nil {
		return nil, err
	}
	return driver.ChatWithMessages(ctx, name, messages, local, config, modelUsage)
}

func (a *AzureOpenAIModel) ChatStreamlyWithSender(ctx context.Context, name string, messages []Message, api *APIConfig, config *ChatConfig, modelUsage *common.ModelUsage, sender func(*string, *string) error) error {
	resetToolStream(config, modelUsage)
	api = api.withContext(ctx)

	if strings.TrimSpace(name) == "" {
		return fmt.Errorf("Azure OpenAI deployment is required")
	}
	driver, local, err := a.adapter(name, api)
	if err != nil {
		return err
	}
	return driver.ChatStreamlyWithSender(ctx, name, messages, local, config, modelUsage, sender)
}

func (a *AzureOpenAIModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	startUsage(modelUsage, "embedding")
	api = api.withContext(ctx)

	if len(texts) == 0 {
		return []EmbeddingData{}, nil
	}
	if name == nil || strings.TrimSpace(*name) == "" {
		return nil, fmt.Errorf("Azure OpenAI deployment is required")
	}
	driver, local, err := a.adapter(*name, api)
	if err != nil {
		return nil, err
	}
	return embedHTTPWithConfig(a.httpClient, driver.BaseURL, driver.URLSuffix.Embedding, name, texts, local, config, embeddingHTTPOptions{authHeader: "api-key", omitModel: true, usage: modelUsage})
}

func (a *AzureOpenAIModel) ListModels(ctx context.Context, api *APIConfig) ([]ListModelResponse, error) {
	api = api.withContext(ctx)

	driver, local, err := a.adapter("", api)
	if err != nil {
		return nil, err
	}
	return driver.ListModels(ctx, local)
}

func (a *AzureOpenAIModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	api = api.withContext(ctx)

	_, err := a.ListModels(ctx, api)
	return err
}

var _ ModelDriver = (*AzureOpenAIModel)(nil)
