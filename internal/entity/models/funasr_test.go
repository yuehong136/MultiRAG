package models

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"path/filepath"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
)

func voiceCatalog(t *testing.T, provider string) *Provider {
	t.Helper()
	pm, err := NewProviderManager(filepath.Join("..", "..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	p := pm.FindProvider(provider)
	if p == nil || p.ModelDriver == nil || !strings.EqualFold(p.ModelDriver.Name(), provider) {
		t.Fatalf("provider missing or not bound: %s", provider)
	}
	return p
}

func TestFunASRDeployment(t *testing.T) {
	p := voiceCatalog(t, "FunASR")
	if p.URL["default"] != "http://localhost:8000/v1" {
		t.Fatal(p.URL)
	}
	names := []string{"fun-asr-nano", "Fun-ASR-MLT-Nano", "SenseVoiceSmall", "paraformer", "Paraformer-zh-streaming", "Qwen3-ASR", "GLM-ASR-Nano", "Whisper-large-v3", "Whisper-large-v3-turbo", "ct-punc", "fsmn-vad", "cam++", "emotion2vec+large"}
	if len(p.Models) != len(names) {
		t.Fatalf("presets %d", len(p.Models))
	}
	for i, model := range p.Models {
		if model.Name != names[i] || !reflect.DeepEqual(model.ModelTypes, []string{"speech2text"}) {
			t.Fatalf("unexpected FunASR preset %#v", model)
		}
	}
	var calls atomic.Int32
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		switch r.URL.Path {
		case "/v1/models":
			if r.Method != "GET" || r.Header.Get("Authorization") != "" {
				t.Error("incorrect keyless discovery")
			}
			fmt.Fprint(w, `{"data":[{"id":"custom/sensevoice"},{"id":"gpt-4"}]}`)
		case "/v1/audio/transcriptions":
			if r.Method != "POST" || r.Header.Get("Authorization") != "Bearer custom" {
				t.Error("incorrect configured key")
			}
			if r.FormValue("model") != "custom/sensevoice" || r.FormValue("language") != "zh" {
				t.Error("lost model or language")
			}
			file, header, err := r.FormFile("file")
			if err != nil {
				t.Error(err)
				return
			}
			defer file.Close()
			data, err := io.ReadAll(file)
			if err != nil || string(data) != "audio" || header.Filename != "audio.mp3" {
				t.Error(header, err)
			}
			fmt.Fprint(w, `{"text":"recorded"}`)
		default:
			t.Error(r.URL.Path)
		}
	}))
	d := NewFunASRModel(map[string]string{"default": server.URL + "/v1"}, p.URLSuffix)
	api := &APIConfig{}
	rows, err := d.ListModels(t.Context(), api)
	if err != nil || len(rows) != 2 || rows[0].Name != "custom/sensevoice" || api.APIKey != nil {
		t.Fatal(err, rows)
	}
	for _, row := range rows {
		if !reflect.DeepEqual(row.ModelTypes, []string{"speech2text"}) || row.MaxTokens == nil || *row.MaxTokens != 8192 {
			t.Fatal(row)
		}
	}
	if err := d.CheckConnection(t.Context(), nil); err != nil {
		t.Fatal(err)
	}
	key := "custom"
	api.APIKey = &key
	res, err := d.TranscribeAudio(t.Context(), &rows[0].Name, []byte("audio"), api, &ASRConfig{Language: []string{"zh"}, Format: "mp3"}, nil)
	if err != nil || res == nil || *res.Text != "recorded" || key != "custom" {
		t.Fatal(res, err)
	}
	if _, err := d.ChatWithMessages(t.Context(), "gpt-4", nil, api, nil, nil); !errors.Is(err, ErrUnsupportedCapability) {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	api.Context = ctx
	if _, err := d.ListModels(ctx, api); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if calls.Load() != 3 {
		t.Fatal(calls.Load())
	}
}

func TestFunASRDeploymentCredentialsAndPayload(t *testing.T) {
	const text = "speech"
	var calls atomic.Int32
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		switch r.URL.Path {
		case "/gateway/v1/models":
			if r.Header.Get("Authorization") != "Bearer owned" {
				t.Error("key not supplied for authenticated discovery")
			}
			fmt.Fprint(w, `{"data":[]}`)
		case "/gateway/v1/audio/transcriptions":
			if _, exists := r.Header["Authorization"]; exists {
				t.Error("anonymous audio sent authorization")
			}
			if r.FormValue("model") != text || r.FormValue("confidence") != "false" || r.FormValue("offset") != "0" || r.FormValue("prompt") != "字母" {
				t.Error("invalid transcription parameters")
			}
			fmt.Fprint(w, `{"text":""}`)
		default:
			t.Error("unexpected request", r.URL.Path)
		}
	}))
	driver := NewFunASRModel(map[string]string{"default": server.URL + "/gateway/v1"}, URLSuffix{Models: "models", ASR: "audio/transcriptions"})
	key, model := " owned ", " speech "
	api := &APIConfig{APIKey: &key}
	if err := driver.CheckConnection(t.Context(), api); err == nil {
		t.Fatal("empty discovery counted as a connection")
	}
	if _, err := driver.ListModels(t.Context(), api); err == nil {
		t.Fatal("empty deployment list accepted")
	}
	options := &ASRConfig{Params: map[string]any{"confidence": false, "offset": 0}, Prompt: "字母"}
	if response, err := driver.TranscribeAudio(t.Context(), &model, []byte("silent"), nil, options, nil); err != nil || response.Text == nil || *response.Text != "" {
		t.Fatal("expected silent answer", err)
	}
	blank := " "
	for _, bad := range []*string{nil, &blank} {
		if _, err := driver.TranscribeAudio(t.Context(), bad, []byte("x"), nil, nil, nil); err == nil {
			t.Fatal("missing model")
		}
	}
	if _, err := driver.TranscribeAudio(t.Context(), &model, nil, nil, nil, nil); err == nil {
		t.Fatal("empty audio accepted")
	}
	if _, err := driver.TranscribeAudio(t.Context(), &model, []byte("x"), nil, &ASRConfig{Params: map[string]any{"file": "other"}}, nil); err == nil {
		t.Fatal("reserved parameter accepted")
	}
	if calls.Load() != 3 || key != " owned " || model != " speech " {
		t.Fatal("invalid inputs reached provider or arguments mutated", calls.Load())
	}
}

func TestFunASRUploadContentType(t *testing.T) {
	name := "deployed"
	for _, item := range []struct{ format, body, want string }{
		{"wav", "RIFF0123WAVEdata", "audio/wav"},
		{"mp3", "mp3fixture", "application/octet-stream"},
		{"wav", "other", "application/octet-stream"},
	} {
		server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			f, h, err := r.FormFile("file")
			if err != nil {
				t.Error(err)
				return
			}
			defer f.Close()
			if h.Filename != "audio."+item.format || h.Header.Get("Content-Type") != item.want {
				t.Error("wrong file type", h.Filename, h.Header.Get("Content-Type"))
			}
			fmt.Fprint(w, `{"text":"ok"}`)
		}))
		model := NewFunASRModel(map[string]string{"default": server.URL + "/v1"}, URLSuffix{ASR: "audio/transcriptions"})
		if _, err := model.TranscribeAudio(t.Context(), &name, []byte(item.body), nil, &ASRConfig{Format: item.format}, nil); err != nil {
			t.Fatal(err)
		}
	}
}
