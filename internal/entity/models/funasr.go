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
	d.optionalDiscoveryKey = true
	return &FunASRModel{d}
}

func (f *FunASRModel) ListModels(api *APIConfig) ([]ListModelResponse, error) {
	var local APIConfig
	if api != nil {
		local = *api
	}
	// A deployment may share a name with a chat model in the global catalog.
	local.Catalog = nil
	rows, err := f.openAIChatDriver.ListModels(&local)
	if err != nil {
		return nil, err
	}
	if len(rows) == 0 {
		return nil, fmt.Errorf("FunASR returned an empty model list")
	}
	for i := range rows {
		limit := 8192
		rows[i].ModelTypes = []string{"speech2text"}
		rows[i].MaxTokens = &limit
	}
	return rows, nil
}

func (f *FunASRModel) CheckConnection(api *APIConfig) error {
	_, err := f.ListModels(api)
	return err
}

func (f *FunASRModel) TranscribeAudio(name *string, audio []byte, api *APIConfig, config *ASRConfig, modelUsage *common.ModelUsage) (*ASRResponse, error) {
	if name == nil || strings.TrimSpace(*name) == "" {
		return nil, fmt.Errorf("FunASR model required")
	}
	model := strings.TrimSpace(*name)
	options := mediaHTTPOptions{optionalAPIKey: true}
	if (config == nil || config.Format == "" || config.Format == "wav") && len(audio) >= 12 && string(audio[:4]) == "RIFF" && string(audio[8:12]) == "WAVE" {
		options.fileContentType = "audio/wav"
	}
	return multipartASR(f.httpClient, f.BaseURL, f.URLSuffix.ASR, &model, audio, api, config, options)
}
