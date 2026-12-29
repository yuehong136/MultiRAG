package models

import (
	"context"
	"fmt"
	"time"

	"multirag/internal/common"
)

// FuturMixModel implements the documented OpenAI-compatible chat surface.
// Discovery is a static catalog: no undocumented endpoint or paid probe is used.
type FuturMixModel struct{ *openAIChatDriver }

func NewFuturMixModel(urls map[string]string, suffix URLSuffix) *FuturMixModel {
	d := newOpenAIChatDriver(urls, suffix, "futurmix", futurMixChatBody)
	d.parser = OpenAIParserConfig
	d.strictStream, d.terminalWithoutDelta, d.sseEvents = true, true, true
	d.streamIdleTimeout = 60 * time.Second
	d.httpClient.CheckRedirect = rejectModelRedirect
	return &FuturMixModel{d}
}
func futurMixChatBody(name string, messages []Message, config *ChatConfig, stream bool) (map[string]any, error) {
	if err := validateHostedGeneration(config); err != nil {
		return nil, err
	}
	if stream && config != nil && config.Stream != nil && !*config.Stream {
		return nil, fmt.Errorf("futurmix: stream must be true")
	}
	return openAIChatBody(name, messages, config, stream)
}
func (f *FuturMixModel) ListModels(ctx context.Context, api *APIConfig) ([]ListModelResponse, error) {
	return nil, fmt.Errorf("futurmix: dynamic model discovery is unsupported; use the catalog")
}
func (f *FuturMixModel) CheckConnection(ctx context.Context, api *APIConfig) error {
	return fmt.Errorf("%w: futurmix connection check is unsupported", ErrUnsupportedCapability)
}
func (f *FuturMixModel) Embed(ctx context.Context, name *string, texts []string, api *APIConfig, config *EmbeddingConfig, modelUsage *common.ModelUsage) ([]EmbeddingData, error) {
	return nil, fmt.Errorf("futurmix: embedding is unsupported")
}
func (f *FuturMixModel) Rerank(ctx context.Context, name *string, query string, texts []string, api *APIConfig, config *RerankConfig, modelUsage *common.ModelUsage) (*RerankResponse, error) {
	return nil, fmt.Errorf("futurmix: rerank is unsupported")
}
func (f *FuturMixModel) Balance(ctx context.Context, api *APIConfig) (map[string]any, error) {
	return nil, fmt.Errorf("futurmix: balance is unsupported")
}

var _ ModelDriver = (*FuturMixModel)(nil)
