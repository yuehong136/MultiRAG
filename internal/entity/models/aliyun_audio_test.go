package models

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestAliyunVisionAndSpeechCatalog(t *testing.T) {
	p := voiceCatalog(t, "Tongyi-Qianwen")
	if p.URLSuffix.TTS != "api/v1/services/aigc/multimodal-generation/generation" {
		t.Fatal("incorrect native synthesis route")
	}
	for _, model := range p.Models {
		if model.Name == "qwen-tts-flash" {
			t.Fatal("retired speech model")
		}
	}
	for name, typ := range map[string]string{"qwen3-vl-plus": "vision", "qwen3-tts-flash": "tts", "qwen-asr-flash": "asr", "fun-asr": "asr", "fun-asr-flash-2026-06-15": "asr"} {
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

func nativeVoiceWAV() []byte {
	data := make([]byte, 44+480)
	copy(data, "RIFF")
	binary.LittleEndian.PutUint32(data[4:], uint32(len(data)-8))
	copy(data[8:], "WAVEfmt ")
	binary.LittleEndian.PutUint32(data[16:], 16)
	binary.LittleEndian.PutUint16(data[20:], 1)
	binary.LittleEndian.PutUint16(data[22:], 1)
	binary.LittleEndian.PutUint32(data[24:], 24000)
	binary.LittleEndian.PutUint32(data[28:], 48000)
	binary.LittleEndian.PutUint16(data[32:], 2)
	binary.LittleEndian.PutUint16(data[34:], 16)
	copy(data[36:], "data")
	binary.LittleEndian.PutUint32(data[40:], uint32(len(data)-44))
	return data
}

func TestAliyunSpeechProtocolAndSingleWAV(t *testing.T) {
	p := voiceCatalog(t, "Tongyi-Qianwen")
	var requests, downloads atomic.Int32
	audio := nativeVoiceWAV()
	files := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		downloads.Add(1)
		if r.Method != http.MethodGet || r.URL.RequestURI() != "/clip.wav?signature=private" || r.Header.Get("Authorization") != "" || r.Header.Get("Cookie") != "" {
			t.Error("unexpected audio credentials or destination")
		}
		w.Header().Set("Content-Type", "audio/wav")
		w.Write(audio)
	}))
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		requests.Add(1)
		if r.Method != http.MethodPost || r.URL.Path != "/mount/api/v1/services/aigc/multimodal-generation/generation" || r.Header.Get("Authorization") != "Bearer controlled" {
			t.Error("unexpected synthesis request")
		}
		var body struct {
			Model string
			Input map[string]string
		}
		decoder := json.NewDecoder(r.Body)
		decoder.DisallowUnknownFields()
		if err := decoder.Decode(&body); err != nil || body.Model != "qwen3-tts-flash" || body.Input["text"] != "Welcome" {
			t.Errorf("invalid synthesis input %+v %v", body, err)
		}
		switch body.Input["voice"] {
		case "Cherry":
			if len(body.Input) != 2 {
				t.Error("unexpected default voice options")
			}
		case "Serena":
			if body.Input["language_type"] != "English" {
				t.Error("missing language")
			}
		default:
			t.Error("incorrect voice")
		}
		fmt.Fprintf(w, `{"output":{"audio":{"url":%q}}}`, files.URL+"/clip.wav?signature=private")
	}))
	model := "qwen3-tts-flash"
	api := &APIConfig{APIKey: stringPtr("controlled"), Region: stringPtr("office")}
	for _, base := range []string{"/mount", "/mount/compatible-mode/v1", "/mount/api/v1/"} {
		driver := NewAliyunModel(map[string]string{"office": server.URL + base}, p.URLSuffix)
		got, err := driver.AudioSpeech(t.Context(), &model, "Welcome", api, nil, nil)
		if err != nil || got.Format != "wav" || !bytes.Equal(got.Audio, audio) {
			t.Fatalf("speech: %+v %v", got, err)
		}
		stop := errors.New("caller stopped")
		parts := 0
		cfg := &TTSConfig{Voice: "Serena", Params: map[string]any{"language_type": "English"}}
		err = driver.AudioSpeechWithSender(t.Context(), &model, "Welcome", api, cfg, nil, func(result *TTSResponse) error {
			parts++
			if !bytes.Equal(result.Audio, audio) || result.Format != "wav" {
				t.Fatal("invalid WAV frame")
			}
			return stop
		})
		if err != stop || parts != 1 || cfg.Format != "" {
			t.Fatalf("single file callback: %v %d", err, parts)
		}
	}
	if requests.Load() != 6 || downloads.Load() != 6 {
		t.Fatal("duplicate request")
	}
}

func TestAliyunSpeechFailureAndCancellation(t *testing.T) {
	p := voiceCatalog(t, "Tongyi-Qianwen")
	model := "qwen3-tts-flash"
	api := &APIConfig{APIKey: stringPtr("controlled")}
	for _, kind := range []string{"unsupported", "mp3", "bad-language", "provider", "error", "malformed", "empty", "bad-url", "failed", "redirect", "invalid", "truncated", "large", "cancel"} {
		t.Run(kind, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
			defer cancel()
			var requests, downloads atomic.Int32
			files := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				downloads.Add(1)
				w.Header().Set("Content-Type", "audio/wav")
				switch kind {
				case "failed":
					http.Error(w, "private", 403)
				case "redirect":
					http.Redirect(w, r, "/unexpected", 302)
				case "invalid":
					w.Write([]byte("not audio"))
				case "truncated":
					w.Write(nativeVoiceWAV()[:46])
				case "large":
					w.Header().Set("Content-Length", fmt.Sprint(MaxMediaBytes+1))
				case "cancel":
					cancel()
					<-r.Context().Done()
				default:
					t.Error("unexpected download")
				}
			}))
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				requests.Add(1)
				switch kind {
				case "provider":
					http.Error(w, "private", 403)
				case "error":
					fmt.Fprintf(w, `{"code":"private","output":{"audio":{"url":%q}}}`, files.URL)
				case "malformed":
					fmt.Fprint(w, `{"private"`)
				case "empty":
					fmt.Fprint(w, `{"output":{}}`)
				case "bad-url":
					fmt.Fprint(w, `{"output":{"audio":{"url":"http://private@"}}}`)
				default:
					fmt.Fprintf(w, `{"output":{"audio":{"url":%q}}}`, files.URL+"/clip.wav?signature=private")
				}
			}))
			driver := NewAliyunModel(map[string]string{"default": server.URL}, p.URLSuffix)
			cfg := &TTSConfig{}
			name := model
			switch kind {
			case "unsupported":
				for _, invalid := range []string{"qwen-tts-flash", "qwen3-tts-instruct-flash-realtime", "qwen3-tts-vc-2026-01-22", "sambert-zhide-v1", ""} {
					if _, err := driver.AudioSpeech(ctx, &invalid, "hi", api, cfg, nil); !errors.Is(err, ErrUnsupportedCapability) {
						t.Fatalf("accepted %q: %v", invalid, err)
					}
				}
				if requests.Load() != 0 {
					t.Fatal("invalid model sent")
				}
				return
			case "mp3":
				cfg.Format = "mp3"
			case "bad-language":
				cfg.Params = map[string]any{"language_type": true}
			}
			err := driver.AudioSpeechWithSender(ctx, &name, "hi", api, cfg, nil, func(*TTSResponse) error { t.Fatal("unexpected audio"); return nil })
			if err == nil || strings.Contains(err.Error(), "private") || strings.Contains(err.Error(), "controlled") {
				t.Fatalf("unexpected failure %v", err)
			}
			if kind == "cancel" && !errors.Is(err, context.Canceled) {
				t.Fatal(err)
			}
			if (kind == "mp3" || kind == "bad-language") && requests.Load() != 0 || downloads.Load() > 1 {
				t.Fatal("unexpected request or redirect")
			}
		})
	}
}
