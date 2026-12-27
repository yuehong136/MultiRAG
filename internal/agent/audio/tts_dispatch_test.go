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

// tts_dispatch_test.go — verifies that NewTTSDispatchFunc translates
// an audio.Synthesize request into the correct
// ModelProviderService.AudioSpeech call shape and surfaces the
// model's audio bytes back to the audio package as a
// SynthesizeResponse.

package audio

import (
	"context"
	"errors"
	"testing"

	"multirag/internal/common"
	models "multirag/internal/entity/models"
)

type fakeTTSDispatcher func(provider, instance, name, user, text string, api *models.APIConfig, cfg *models.TTSConfig) (*models.TTSResponse, common.ErrorCode, error)

func (f fakeTTSDispatcher) AudioSpeech(ctx context.Context, provider, instance, name, user, text string, api *models.APIConfig, cfg *models.TTSConfig) (*models.TTSResponse, common.ErrorCode, error) {
	return f(provider, instance, name, user, text, api, cfg)
}

func TestNewTTSDispatchFunc_HappyPath(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	d := fakeTTSDispatcher(func(provider, instance, name, actor, text string, api *models.APIConfig, cfg *models.TTSConfig) (*models.TTSResponse, common.ErrorCode, error) {
		if provider != "fish" || instance != "prod" || name != "speech" || actor != "actor-1" || text != "hello" {
			t.Fatalf("wrong provider selection or input: %q %q %q %q %q", provider, instance, name, actor, text)
		}
		if api.Context != ctx || cfg.Voice != "speaker" || cfg.Params["lang"] != "en-US" {
			t.Fatalf("wrong TTS options: %#v %#v", api, cfg)
		}
		return &models.TTSResponse{Audio: []byte("wave"), Format: "wav"}, common.CodeSuccess, nil
	})
	fn := NewTTSDispatchFunc(d, nil)
	got, err := fn(ctx, ModelProviderRequest{TenantID: "actor-1", ModelName: "speech@prod@fish", Text: "hello", Voice: "speaker", Lang: "en-US"})
	if err != nil || got == nil || string(got.Audio) != "wave" || got.MediaType != "audio/wav" {
		t.Fatalf("speech = %#v, %v", got, err)
	}
}

func TestNewTTSDispatchFunc_DefaultUsesActorBinding(t *testing.T) {
	d := fakeTTSDispatcher(func(provider, instance, name, actor, text string, api *models.APIConfig, cfg *models.TTSConfig) (*models.TTSResponse, common.ErrorCode, error) {
		if actor != "actor-2" || api.ModelID == nil || *api.ModelID != 42 || cfg.Voice != "" || cfg.Params != nil || provider != "" || instance != "" || name != "" {
			t.Fatalf("wrong default selection: %#v %#v", api, cfg)
		}
		return &models.TTSResponse{Audio: []byte{1}, Format: "mp3"}, common.CodeSuccess, nil
	})
	resolve := func(_ context.Context, actor string) (string, error) {
		if actor != "actor-2" {
			t.Fatalf("wrong actor %q", actor)
		}
		return "42", nil
	}
	fn := NewTTSDispatchFunc(d, resolve)
	got, err := fn(context.Background(), ModelProviderRequest{TenantID: "actor-2", ModelName: "gtts", Text: "hello"})
	if err != nil || got == nil || got.MediaType != "audio/mpeg" {
		t.Fatalf("default speech = %#v, %v", got, err)
	}
}

func TestNewTTSDispatchFunc_Errors(t *testing.T) {
	engineErr := errors.New("engine failed")
	cases := []struct {
		name      string
		result    *models.TTSResponse
		code      common.ErrorCode
		engineErr error
		wantErr   error
	}{
		{"no audio", nil, common.CodeSuccess, nil, ErrSynthesizeEmpty},
		{"driver error", nil, common.CodeSuccess, engineErr, engineErr},
		{"non-success code", nil, common.CodeServerError, nil, nil},
		{"unrecognized format", &models.TTSResponse{Audio: []byte{1}, Format: "unknown"}, common.CodeSuccess, nil, nil},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fn := NewTTSDispatchFunc(fakeTTSDispatcher(func(string, string, string, string, string, *models.APIConfig, *models.TTSConfig) (*models.TTSResponse, common.ErrorCode, error) {
				return tc.result, tc.code, tc.engineErr
			}), nil)
			got, err := fn(context.Background(), ModelProviderRequest{TenantID: "actor", ModelName: "42", Text: "hi"})
			if got != nil || err == nil || tc.wantErr != nil && !errors.Is(err, tc.wantErr) {
				t.Fatalf("speech = %#v, %v", got, err)
			}
		})
	}
}

func TestNewTTSDispatchFunc_UnconfiguredAndCancelled(t *testing.T) {
	if NewTTSDispatchFunc(nil, nil) != nil {
		t.Fatal("nil dispatcher should remain unconfigured")
	}
	fn := NewTTSDispatchFunc(fakeTTSDispatcher(func(string, string, string, string, string, *models.APIConfig, *models.TTSConfig) (*models.TTSResponse, common.ErrorCode, error) {
		t.Fatal("invalid request reached dispatcher")
		return nil, 0, nil
	}), nil)
	if _, err := fn(context.Background(), ModelProviderRequest{TenantID: "actor", Text: "hi"}); !errors.Is(err, ErrTTSEngineNotConfigured) {
		t.Fatalf("missing default: %v", err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := fn(ctx, ModelProviderRequest{TenantID: "actor", ModelName: "42", Text: "hi"}); !errors.Is(err, context.Canceled) {
		t.Fatalf("canceled: %v", err)
	}
}
