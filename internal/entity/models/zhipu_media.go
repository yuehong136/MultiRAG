package models

import (
	"context"
	"fmt"
	"net/http"

	"multirag/internal/common"
)

// Media calls use their own context deadline, retaining the configured transport
// without inheriting the legacy client's whole-response timeout for speech streams.
func (z *ZhipuAIModel) mediaClient() *http.Client {
	client := *z.httpClient
	client.Timeout = 0
	return &client
}

func (z *ZhipuAIModel) TranscribeAudio(ctx context.Context, name *string, audio []byte, api *APIConfig, config *ASRConfig, modelUsage *common.ModelUsage) (*ASRResponse, error) {
	api = api.withContext(ctx)

	return multipartASRForm(z.mediaClient(), z.BaseURL, z.URLSuffix.ASR, name, audio, api, config, true)
}

func (z *ZhipuAIModel) AudioSpeech(ctx context.Context, name *string, text string, api *APIConfig, config *TTSConfig, modelUsage *common.ModelUsage) (*TTSResponse, error) {
	api = api.withContext(ctx)

	return openAIBinarySpeech(z.mediaClient(), z.BaseURL, z.URLSuffix.TTS, name, text, api, config, nil)
}

func (z *ZhipuAIModel) AudioSpeechWithSender(ctx context.Context, name *string, text string, api *APIConfig, config *TTSConfig, modelUsage *common.ModelUsage, send func(*TTSResponse) error) error {
	api = api.withContext(ctx)

	if send == nil {
		return fmt.Errorf("speech sender required")
	}
	_, err := openAIBinarySpeech(z.mediaClient(), z.BaseURL, z.URLSuffix.TTS, name, text, api, config, send)
	return err
}

var _ ASRDriver = (*ZhipuAIModel)(nil)
var _ TTSDriver = (*ZhipuAIModel)(nil)
var _ TTSStreamDriver = (*ZhipuAIModel)(nil)
