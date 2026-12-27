package models

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"multirag/internal/common"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
)

func TestMistralFileAndSpeechRequests(t *testing.T) {
	var calls atomic.Int64
	mp3 := make([]byte, 417)
	copy(mp3, []byte{0xff, 0xfb, 0x90, 0x64})
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.Header.Get("Authorization") != "Bearer local-key" {
			t.Error("credential was not unwrapped")
		}
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/private/v1/audio/transcriptions":
			if err := r.ParseMultipartForm(1 << 16); err != nil {
				t.Error(err)
				return
			}
			f, header, err := r.FormFile("file")
			if err != nil {
				t.Error(err)
				return
			}
			defer f.Close()
			data, _ := io.ReadAll(f)
			if string(data) != "fixture" || header.Filename != "audio.wav" || r.FormValue("model") != "voxtral-mini-latest" || r.FormValue("language") != "en" || r.FormValue("diarize") != "true" || r.FormValue("timestamp_granularities") != `["segment","word"]` || r.FormValue("voice_id") != "" {
				t.Error("invalid ASR request")
			}
			fmt.Fprint(w, `{"text":"hello"}`)
		case "/private/v1/audio/speech":
			var body map[string]any
			if json.NewDecoder(r.Body).Decode(&body) != nil || body["input"] != "speech" || body["model"] != "voxtral-mini-tts-2603" || body["stream"] != false || body["response_format"] != "mp3" || body["voice_id"] != "speaker-1" {
				t.Error("invalid speech request")
			}
			fmt.Fprintf(w, `{"audio_data":"%s"}`, base64.StdEncoding.EncodeToString(mp3))
		case "/private/v1/chat":
			fmt.Fprint(w, `{"id":"speaker-1","choices":[{"message":{"content":"hello"}}],"usage":{"total_tokens":4}}`)
		case "/private/v1/embeddings":
			fmt.Fprint(w, `{"data":[{"index":0,"embedding":[0.1,0.2]}]}`)
		case "/private/v1/ocr":
			fmt.Fprint(w, `{"pages":[{"index":0,"markdown":"read"}]}`)
		default:
			t.Error("unexpected path", r.URL.Path)
		}
	}))
	defer server.Close()
	driver := NewMistralModel(map[string]string{"default": server.URL + "/private/v1"}, URLSuffix{ASR: "audio/transcriptions", TTS: "audio/speech", Chat: "chat", Embedding: "embeddings", OCR: "ocr"})
	api := &APIConfig{APIKey: stringPtr(`{"api_key":"local-key","voice_id":"speaker-1"}`)}
	asr, err := driver.TranscribeAudio(t.Context(), stringPtr(" voxtral-mini-latest "), []byte("fixture"), api, &ASRConfig{Language: []string{"en"}, Params: map[string]any{"diarize": true, "timestamp_granularities": []string{"segment", "word"}}}, nil)
	if err != nil || asr.Text == nil || *asr.Text != "hello" {
		t.Fatal(err)
	}
	tts := stringPtr("voxtral-mini-tts-2603")
	plain := &APIConfig{APIKey: stringPtr("local-key")}
	for _, tc := range []struct {
		api *APIConfig
		cfg *TTSConfig
	}{{api, nil}, {plain, &TTSConfig{Voice: "speaker-1"}}, {plain, &TTSConfig{Params: map[string]any{"voice_id": "speaker-1"}}}} {
		audio, err := driver.AudioSpeech(t.Context(), tts, "speech", tc.api, tc.cfg, nil)
		if err != nil || audio.Format != "mp3" || !bytes.Equal(audio.Audio, mp3) {
			t.Fatal(err)
		}
	}
	var usage common.ModelUsage
	if _, err := driver.ChatWithMessages(t.Context(), "chat", []Message{{Role: "user", Content: "hi"}}, api, nil, &usage); err != nil || usage.RequestID != "" || usage.TotalTokens != 4 {
		t.Fatalf("bad chat authentication or accounting: %v", err)
	}
	if _, err := driver.Embed(t.Context(), stringPtr("mistral-embed"), []string{"hi"}, api, nil, nil); err != nil {
		t.Fatal(err)
	}
	if _, err := driver.OCRFile(t.Context(), stringPtr("mistral-ocr"), []byte("read"), api, nil, nil); err != nil {
		t.Fatal(err)
	}
	if calls.Load() != 7 {
		t.Fatal(calls.Load())
	}
	if _, err := driver.TranscribeAudio(t.Context(), stringPtr("voxtral-mini-transcribe-realtime-2602"), []byte("test"), api, nil, nil); err == nil {
		t.Error("realtime accepted")
	}
	for _, value := range []string{"local-key", `{"api_key":"local-key","voice_id":"bad space"}`, `{"api_key":"secret","api_key":"local-key"}`} {
		if _, err := driver.AudioSpeech(t.Context(), tts, "speech", &APIConfig{APIKey: &value}, nil, nil); err == nil || strings.Contains(err.Error(), "local-key") {
			t.Fatal("bad credential accepted or leaked")
		}
	}
	for _, params := range []map[string]any{{"model": "wrong"}, {"input": "wrong"}, {"ref_audio": "wrong"}, {"stream": true}, {"voice_id": 1}} {
		if _, err := driver.AudioSpeech(t.Context(), tts, "speech", api, &TTSConfig{Params: params}, nil); err == nil {
			t.Fatal("unsafe request")
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := driver.AudioSpeech(ctx, tts, "speech", api, nil, nil); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if calls.Load() != 7 {
		t.Fatal("invalid request called model")
	}
}

func TestMistralRejectsMalformedAudio(t *testing.T) {
	for _, body := range []string{`{}`, `{"audio_data":""}`, `{"audio_data":"not-base64"}`, `{"audio_data":"ZmFrZQ=="}`, `{"audio_data":"SUQzAAAAAAAABA=="}`, `{"audio_data":"//uQZA=="}`, `{"error":"secret","audio_data":"SUQz"}`} {
		server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, body) }))
		driver := NewMistralModel(map[string]string{"default": server.URL}, URLSuffix{TTS: "audio/speech"})
		audio, err := driver.AudioSpeech(t.Context(), stringPtr("tts"), "speech", &APIConfig{APIKey: stringPtr("local-key")}, &TTSConfig{Voice: "speaker-1"}, nil)
		server.Close()
		if audio != nil || err == nil || strings.Contains(err.Error(), "secret") {
			t.Fatal("invalid audio accepted or error leaked")
		}
	}
}
