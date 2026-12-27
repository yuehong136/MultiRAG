//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

// tts_dispatch.go — TTS dispatcher interface for the audio package.
//
// The audio package's ModelProviderFunc contract (see
// model_provider_synthesizer.go) is a function-typed seam that the
// production boot (cmd/multirag_server.go) plugs in. This file extracts
// the dispatch logic into a small `TTSDispatcher` interface so the
// dispatch can be unit-tested without the audio package depending on
// internal/service. The interface is the minimum surface the audio
// package needs:
//
//   - Synthesize: a single method that the model's audio driver
//     actually exposes (see internal/entity/models/types.go:32-33
//     BaseModel.AudioSpeech); everything else (provider lookup,
//     tenant resolution, fallback model selection) is the model's
//     own internal responsibility.
//
// The audio package does not import internal/service directly; it
// takes a TTSDispatcher (typically the *service.ModelProviderService
// instance installed at boot). The function returns a non-nil
// SynthesizeResponse on success and a non-nil error on every
// failure path; the audio package's caller (modelProviderSynthesizer)
// maps nil-error-with-empty-audio to ErrSynthesizeEmpty and nil-
// error-with-non-empty-audio to a clean pass.

package audio

import (
	"context"
	"fmt"
	"strconv"
	"strings"

	"multirag/internal/common"
	modelModule "multirag/internal/entity/models"
)

// TTSDispatcher is the model service method used to synthesize speech.
type TTSDispatcher interface {
	AudioSpeech(ctx context.Context, provider, instance, name, user, text string, api *modelModule.APIConfig, config *modelModule.TTSConfig) (*modelModule.TTSResponse, common.ErrorCode, error)
}

// NewTTSDispatchFunc translates Canvas voice settings into the existing model
// selection contract. defaultModel resolves the authenticated actor's default.
func NewTTSDispatchFunc(d TTSDispatcher, defaultModel func(context.Context, string) (string, error)) ModelProviderFunc {
	if d == nil {
		return nil
	}
	return func(ctx context.Context, req ModelProviderRequest) (*SynthesizeResponse, error) {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		if req.TenantID == "" {
			return nil, ErrTTSEngineNotConfigured
		}
		selector := req.ModelName
		if selector == "" || selector == string(EngineGTTS) {
			if defaultModel == nil {
				return nil, ErrTTSEngineNotConfigured
			}
			var err error
			selector, err = defaultModel(ctx, req.TenantID)
			if err != nil {
				return nil, fmt.Errorf("audio: resolve default TTS model: %w", err)
			}
			if selector == "" {
				return nil, ErrTTSEngineNotConfigured
			}
		}
		apiConfig := &modelModule.APIConfig{Context: ctx}
		var provider, instance, name string
		switch {
		case modelModule.IsRegisteredModelID(selector):
			apiConfig.RegisteredModelID = selector
		default:
			if id, err := strconv.ParseInt(selector, 10, 64); err == nil && id > 0 {
				apiConfig.ModelID = &id
			} else {
				parts := strings.Split(selector, "@")
				if len(parts) != 3 || strings.TrimSpace(parts[0]) == "" || strings.TrimSpace(parts[1]) == "" || strings.TrimSpace(parts[2]) == "" {
					return nil, ErrTTSUnsupportedEngine
				}
				name, instance, provider = parts[0], parts[1], parts[2]
			}
		}

		ttsConfig := &modelModule.TTSConfig{Voice: req.Voice}
		if req.Lang != "" {
			ttsConfig.Params = map[string]any{"lang": req.Lang}
		}
		resp, code, err := d.AudioSpeech(ctx, provider, instance, name, req.TenantID, req.Text, apiConfig, ttsConfig)
		if err != nil {
			return nil, fmt.Errorf("audio: TTS model-provider dispatch: %w", err)
		}
		if code != common.CodeSuccess {
			return nil, fmt.Errorf("audio: TTS model-provider dispatch: code=%d", code)
		}
		if resp == nil || len(resp.Audio) == 0 {
			return nil, ErrSynthesizeEmpty
		}
		mediaType := map[string]string{
			"mp3": "audio/mpeg", "wav": "audio/wav", "opus": "audio/ogg",
			"flac": "audio/flac", "aac": "audio/aac", "pcm": "audio/pcm",
		}[resp.Format]
		if mediaType == "" {
			return nil, fmt.Errorf("audio: unsupported TTS response format %q", resp.Format)
		}
		return &SynthesizeResponse{Audio: resp.Audio, MediaType: mediaType}, nil
	}
}
