package models

import (
	"fmt"
	"strings"

	"multirag/internal/common"
)

// FunASRModel only exposes the audio side of a local OpenAI-compatible deployment.
type FunASRModel struct {
	*openAIChatDriver
}

func NewFunASRModel(urls map[string]string, suffix URLSuffix) *FunASRModel {
	d := newOpenAIChatDriver(urls, suffix, "FunASR", func(string, []Message, *ChatConfig, bool) (map[string]any, error) {
		return nil, fmt.Errorf("%w: FunASR chat", ErrUnsupportedCapability)
	})
	d.httpClient.CheckRedirect = rejectModelRedirect
	d.strictDiscovery = true
	return &FunASRModel{d}
}

// The non-secret OpenAI client placeholder must never be saved or sent to another provider.
func funASRConfig(api *APIConfig) *APIConfig {
	var local APIConfig
	if api != nil {
		local = *api
	}
	if local.APIKey == nil || strings.TrimSpace(*local.APIKey) == "" {
		placeholder := "funasr"
		local.APIKey = &placeholder
	}
	return &local
}

func (f *FunASRModel) ListModels(api *APIConfig) ([]ListModelResponse, error) {
	local := funASRConfig(api)
	// A deployment may share a name with a chat model in the global catalog.
	local.Catalog = nil
	rows, err := f.openAIChatDriver.ListModels(local)
	for i := range rows {
		limit := 8192
		rows[i].ModelTypes = []string{"speech2text"}
		rows[i].MaxTokens = &limit
	}
	return rows, err
}

func (f *FunASRModel) CheckConnection(api *APIConfig) error {
	_, err := f.ListModels(api)
	return err
}

func (f *FunASRModel) TranscribeAudio(name *string, audio []byte, api *APIConfig, config *ASRConfig, modelUsage *common.ModelUsage) (*ASRResponse, error) {
	return multipartASR(f.httpClient, f.BaseURL, f.URLSuffix.ASR, name, audio, funASRConfig(api), config)
}
