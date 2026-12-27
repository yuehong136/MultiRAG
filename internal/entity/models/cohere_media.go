package models

import "context"

import "multirag/internal/common"

func (c *CoHereModel) TranscribeAudio(ctx context.Context, name *string, audio []byte, api *APIConfig, config *ASRConfig, modelUsage *common.ModelUsage) (*ASRResponse, error) {
	api = api.withContext(ctx)

	return multipartASR(c.httpClient, c.BaseURL, c.URLSuffix.ASR, name, audio, api, config)
}

var _ ASRDriver = (*CoHereModel)(nil)
