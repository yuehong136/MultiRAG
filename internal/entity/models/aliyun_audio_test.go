package models

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
)

func TestAliyunVisionAndSpeechCatalog(t *testing.T) {
	p := voiceCatalog(t, "Tongyi-Qianwen")
	for name, typ := range map[string]string{"qwen3-vl-plus": "vision", "qwen-tts-flash": "tts", "qwen-asr-flash": "asr", "fun-asr": "asr", "fun-asr-flash-2026-06-15": "asr"} {
		seen := 0
		for _, m := range p.Models {
			if m.Name == name {
				seen++
				if !slices.Contains(m.ModelTypes, typ) || typ == "vision" && (m.MaxTokens != 256000 || !slices.Contains(m.ModelTypes, "chat") || m.Tools == nil || !m.Tools.Support) {
					t.Error(m)
				}
			}
		}
		if seen != 1 {
			t.Error("missing or duplicated", name)
		}
	}
}

func TestAliyunNativeASR(t *testing.T) {
	p := voiceCatalog(t, "Tongyi-Qianwen")
	key, model, region := "fixture", "fun-asr-flash-2026-06-15", "office"
	api := &APIConfig{APIKey: &key, Region: &region}
	var calls atomic.Int32
	srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.Header.Get("Authorization") != "Bearer fixture" || r.URL.Path != "/office/api/v1/services/aigc/multimodal-generation/generation" {
			t.Error(r.URL.Path)
		}
		var body struct {
			Model string
			Input struct {
				Messages []struct {
					Role    string
					Content []map[string]any
				}
			}
			Parameters map[string]any
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
			return
		}
		if body.Model != model || len(body.Input.Messages) != 1 || body.Input.Messages[0].Role != "user" || len(body.Input.Messages[0].Content) != 1 || len(body.Parameters) != 1 || body.Parameters["format"] != "mp3" {
			t.Error(body)
			return
		}
		part := body.Input.Messages[0].Content[0]
		input, ok := part["input_audio"].(map[string]any)
		if !ok || part["type"] != "input_audio" || input["data"] != "data:audio/mpeg;base64,dGVzdA==" {
			t.Error(part)
		}
		switch r.Header.Get("X-DashScope-SSE") {
		case "enable":
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprint(w, `data: {"text":"你"}

data: {"output":{"text":"你好"}}

data: [DONE]

`)
		case "disable":
			fmt.Fprint(w, `{"output":{"text":"  你好  "}}`)
		default:
			t.Error("missing stream header")
		}
	}))
	config := &ASRConfig{Format: "mp3"}
	for _, root := range []string{"/office", "/office/compatible-mode/v1", "/office/api/v1/"} {
		d := NewAliyunModel(map[string]string{region: srv.URL + root}, p.URLSuffix)
		result, err := d.TranscribeAudio(t.Context(), &model, []byte("test"), api, config, nil)
		if err != nil || *result.Text != "你好" {
			t.Fatal(result, err)
		}
		var chunks []string
		err = d.TranscribeAudioWithSender(t.Context(), &model, []byte("test"), api, config, nil, func(part *ASRResponse) error { chunks = append(chunks, *part.Text); return nil })
		if err != nil || strings.Join(chunks, "") != "你好" || len(chunks) != 2 {
			t.Fatal(chunks, err)
		}
		stop := errors.New("stop early")
		err = d.TranscribeAudioWithSender(t.Context(), &model, []byte("test"), api, config, nil, func(*ASRResponse) error { return stop })
		if !errors.Is(err, stop) {
			t.Fatal(err)
		}
	}
	d := NewAliyunModel(map[string]string{region: srv.URL + "/office"}, p.URLSuffix)
	other := "qwen3-asr-flash"
	if _, err := d.TranscribeAudio(t.Context(), &other, []byte("test"), api, config, nil); !errors.Is(err, ErrUnsupportedCapability) {
		t.Fatal(err)
	}
	if _, err := d.TranscribeAudio(t.Context(), &model, make([]byte, (10<<20)/4*3+1), api, config, nil); err == nil {
		t.Fatal("oversized audio")
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	api.Context = ctx
	if _, err := d.TranscribeAudio(ctx, &model, []byte("test"), api, config, nil); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if calls.Load() != 9 {
		t.Fatal(calls.Load())
	}
}

func TestAliyunNativeASRRejected(t *testing.T) {
	key, model := "fixture", "fun-asr-flash"
	srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-DashScope-SSE") == "enable" {
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprint(w, `data: {"code":"bad","message":"private-diagnostics"}

`)
		} else {
			fmt.Fprint(w, `{"output":{}}`)
		}
	}))
	d := NewAliyunModel(map[string]string{"default": srv.URL}, URLSuffix{ASR: "native"})
	api := &APIConfig{APIKey: &key}
	if _, err := d.TranscribeAudio(t.Context(), &model, []byte("audio"), api, nil, nil); err == nil {
		t.Fatal("missing transcript")
	}
	err := d.TranscribeAudioWithSender(t.Context(), &model, []byte("audio"), api, nil, nil, func(*ASRResponse) error { t.Fatal("delivered failed result"); return nil })
	if err == nil || strings.Contains(err.Error(), "private-diagnostics") {
		t.Fatal(err)
	}
}
