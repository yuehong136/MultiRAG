package models

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
)

func compatibleEndpoint(t *testing.T, serve http.HandlerFunc) (ModelDriver, *APIConfig) {
	t.Helper()
	key := "fixture"
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer fixture" || r.URL.RawQuery != "" {
			t.Error("unexpected compatible credentials")
		}
		serve(w, r)
	}))
	t.Cleanup(server.Close)
	urls := map[string]string{"default": server.URL + "/gateway"}
	driver, err := NewModelFactory().CreateModelDriver("OpenAI-API-Compatible", urls, URLSuffix{Chat: "chat/completions", Models: "models", Embedding: "embeddings", Rerank: "rerank", ASR: "audio/transcriptions", TTS: "audio/speech"})
	if err != nil || driver.Name() != "OpenAI-API-Compatible" {
		t.Fatalf("compatible driver %T %v", driver, err)
	}
	urls["default"] = "http://127.0.0.1:1"
	return driver, &APIConfig{APIKey: &key}
}

func TestCompatibleEndpointChatAndDiscovery(t *testing.T) {
	var calls atomic.Int32
	driver, api := compatibleEndpoint(t, func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		switch r.URL.Path {
		case "/gateway/v1/models":
			if r.Method != "GET" || r.ContentLength != 0 {
				t.Error("inventory should be a bodyless GET")
			}
			fmt.Fprint(w, `{"data":[{"id":"bge-Reranker"},{"id":"bge"},{"id":"whisper-TTS"},{"id":"tts"},{"id":"OCR-VL"},{"id":"Llava","context_length":0},{"id":"custom"}]}`)
		case "/gateway/v1/chat/completions":
			var body map[string]any
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body["model"] != "custom" || r.Method != "POST" {
				t.Error("chat wire shape")
			}
			if body["stream"] == true {
				fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"content\":\"first \"}}]}\n\ndata: {\"choices\":[{\"delta\":{\"content\":\"second\"}}]}\n\ndata: [DONE]\n\n")
			} else {
				fmt.Fprint(w, `{"choices":[{"message":{"content":"reply"}}]}`)
			}
		default:
			t.Error(r.URL.Path)
			http.Error(w, "unwanted endpoint", 404)
		}
	})
	ctx := t.Context()
	rows, err := driver.ListModels(ctx, api)
	if err != nil || len(rows) != 6 {
		t.Fatal(rows, err)
	}
	for i, want := range [][]string{{"rerank"}, {"embedding"}, {"speech2text"}, {"tts"}, {"chat", "image2text"}, {"chat"}} {
		if !slices.Equal(rows[i].ModelTypes, want) {
			t.Errorf("%s %v", rows[i].Name, rows[i].ModelTypes)
		}
	}
	if *rows[4].MaxTokens != 0 || *rows[5].MaxTokens != 8192 {
		t.Error("discovery window defaults")
	}
	if err := driver.CheckConnection(ctx, api); err != nil || calls.Load() != 2 {
		t.Fatal(err, calls.Load())
	}
	messages := []Message{{Role: "user", Content: "hi"}}
	got, err := driver.ChatWithMessages(ctx, "custom", messages, api, nil, nil)
	if err != nil || got.Answer == nil || *got.Answer != "reply" {
		t.Fatal(got, err)
	}
	text := ""
	if err := driver.ChatStreamlyWithSender(ctx, "custom", messages, api, nil, nil, func(a, b *string) error {
		if a != nil {
			text += *a
		}
		return nil
	}); err != nil || text != "first second[DONE]" {
		t.Fatal(text, err)
	}
	missing := "unknown"
	name := "embed"
	for _, bad := range []*APIConfig{nil, {APIKey: api.APIKey, Region: &missing}} {
		if _, err := driver.Embed(ctx, &name, []string{"t"}, bad, nil, nil); err == nil {
			t.Error("embedding accepted missing credentials or unknown region")
		}
	}
	if calls.Load() != 4 {
		t.Fatal("unexpected outbound calls", calls.Load())
	}
}

func TestCompatibleEndpointSpeech(t *testing.T) {
	choices := map[string]string{"CosyVoice/v2": "CosyVoice/v2:anna", "FishAudio": "alex", "fish-speech": "alex", "ChatTTS": "alex", "GPT-SoVITS": "alex", "BERT-VITS2": "alex", "generic": "alloy", "explicit": "override", "from-param": "supplied"}
	var calls atomic.Int32
	driver, api := compatibleEndpoint(t, func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		switch r.URL.Path {
		case "/gateway/v1/audio/transcriptions":
			file, header, err := r.FormFile("file")
			if err != nil {
				t.Error(err)
				return
			}
			defer file.Close()
			raw, _ := io.ReadAll(file)
			if string(raw) != "sample" || header.Filename != "audio."+r.FormValue("model") || r.FormValue("language") != "zh" || r.FormValue("prompt") != "transcribe" || r.FormValue("temperature") != "0" || r.FormValue("stream") != "" {
				t.Error("multipart fields")
			}
			fmt.Fprint(w, `{"text":"识别"}`)
		case "/gateway/v1/audio/speech":
			var body map[string]any
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				t.Error(err)
				return
			}
			model, _ := body["model"].(string)
			if body["voice"] != choices[model] || body["input"] != "raw {a}" || body["stream"] != false || body["response_format"] != "wav" {
				t.Errorf("speech options for %s", model)
			}
			w.Header().Set("Content-Type", "audio/wav")
			fmt.Fprint(w, "RIFFsample")
		default:
			t.Error(r.URL.Path)
		}
	})
	asr, tts := driver.(ASRDriver), driver.(TTSDriver)
	for _, format := range []string{"mp3", "wav"} {
		res, err := asr.TranscribeAudio(t.Context(), &format, []byte("sample"), api, &ASRConfig{Language: []string{"zh"}, Prompt: "transcribe", Format: format, Params: map[string]any{"temperature": 0}}, nil)
		if err != nil || res == nil || res.Text == nil || *res.Text != "识别" {
			t.Fatal(res, err)
		}
	}
	for name := range choices {
		config := &TTSConfig{Format: "wav", Params: map[string]any{}}
		if name == "explicit" || name == "from-param" {
			config.Params["voice"] = "supplied"
		}
		if name == "explicit" {
			config.Voice = "override"
		}
		res, err := tts.AudioSpeech(t.Context(), &name, "raw {a}", api, config, nil)
		if err != nil || string(res.Audio) != "RIFFsample" || res.Format != "wav" || config.Params["input"] != nil {
			t.Fatal(res, err)
		}
	}
	name := "test"
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	for _, tc := range []struct {
		ctx    context.Context
		params map[string]any
	}{{ctx, nil}, {t.Context(), map[string]any{"model": "other"}}, {t.Context(), map[string]any{"stream": true}}} {
		if _, err := tts.AudioSpeech(tc.ctx, &name, "test", api, &TTSConfig{Params: tc.params}, nil); err == nil {
			t.Error("invalid speech request")
		}
		if _, err := asr.TranscribeAudio(tc.ctx, &name, []byte("audio"), api, &ASRConfig{Params: tc.params}, nil); err == nil {
			t.Error("invalid transcription request")
		}
	}
	if calls.Load() != int32(2+len(choices)) {
		t.Error("invalid request reached provider")
	}
}

func TestCompatibleEndpointRejectsBadResponses(t *testing.T) {
	for _, result := range []string{"", `{"error":"private-detail"}`, `{"data":[{"id":"invalid@tenant"}]}`, `{"data":[{"id":"same"},{"id":"same"}]}`, `{"data":[],"total":1}`, `{"data":[],"has_more":true}`, `{"data":[],"next":"page"}`, `{"data":[{"id":"model","max_tokens":-1}]}`, "redirect", "unavailable"} {
		d, api := compatibleEndpoint(t, func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path == "/external" {
				t.Error("followed redirect")
				return
			}
			switch result {
			case "redirect":
				http.Redirect(w, r, "/external", 307)
			case "unavailable":
				http.Error(w, "private-detail", 500)
			default:
				w.Header().Set("Content-Type", "application/json")
				fmt.Fprint(w, result)
			}
		})
		name := "model"
		_, e1 := d.ListModels(t.Context(), api)
		_, e2 := d.(ASRDriver).TranscribeAudio(t.Context(), &name, []byte("audio"), api, nil, nil)
		_, e3 := d.(TTSDriver).AudioSpeech(t.Context(), &name, "test", api, nil, nil)
		for _, err := range []error{e1, e2, e3} {
			if err == nil || strings.Contains(err.Error(), "private-detail") {
				t.Error("accepted or exposed invalid provider result")
			}
		}
	}
}

func TestCompatibleEndpointVersionAndCredentials(t *testing.T) {
	for _, base := range []string{"/paas/v4", "/gateway/v1/", "/custom/v1beta2"} {
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path != strings.TrimSuffix(base, "/")+"/models" {
				t.Error(r.URL.Path)
			}
			fmt.Fprint(w, `{"data":[{"id":"local"}]}`)
		}))
		t.Cleanup(server.Close)
		d, err := NewModelFactory().CreateModelDriver("OpenAI-API-Compatible", map[string]string{"default": server.URL + base}, URLSuffix{Models: "models"})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := d.ListModels(t.Context(), nil); err != nil {
			t.Fatal(err)
		}
	}
	for _, input := range []string{"key", `{"api_key":"key","is_tools":false}`} {
		if got, err := CompatibleAccessToken(input); err != nil || got != "key" {
			t.Error("valid credential refused")
		}
	}
	for _, input := range []string{"new\nline", `{"api_key":10}`, `{"api_key":"key","is_tools":1}`, `{"api_key":"key","extra":true}`, `{"api_key":"key","api_key":"other"}`} {
		if _, err := CompatibleAccessToken(input); err == nil {
			t.Error("invalid credential accepted")
		}
	}
}

func TestCompatibleRequestScopedChat(t *testing.T) {
	var calls atomic.Int32
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var req struct {
			Options map[string]bool `json:"chat_template_kwargs"`
			Model   string
		}
		if json.NewDecoder(r.Body).Decode(&req) != nil || req.Model != "qwen3" || req.Options == nil || req.Options["enable_thinking"] || r.URL.Path != "/gateway/v2/chat/completions" {
			t.Error("wrong qwen request")
		}
		if got := r.Header.Get("Authorization"); (calls.Add(1) == 1 && got != "") || (calls.Load() == 2 && got != "Bearer fixture") {
			t.Error("wrong authorization")
		}
		fmt.Fprint(w, `{"choices":[{"message":{"content":"answer"}}],"usage":{"total_tokens":3}}`)
	}))
	model := NewOpenAIAPICompatibleModel(map[string]string{"default": server.URL + "/gateway/v2"}, URLSuffix{Chat: "chat/completions"})
	for i, key := range []string{"", `{"api_key":"fixture","is_tools":true}`, `{"api_key":"private","extra":false}`} {
		reply, err := model.ChatWithMessages(t.Context(), "qwen3", []Message{{Role: "user", Content: "ask"}}, &APIConfig{APIKey: &key}, nil, nil)
		if i == 2 {
			if err == nil || strings.Contains(err.Error(), "private") || calls.Load() != 2 {
				t.Fatal("invalid credentials forwarded")
			}
		} else if err != nil || reply.Usage == nil || reply.Usage.TotalTokens != 3 {
			t.Fatal(reply, err)
		}
	}
}
