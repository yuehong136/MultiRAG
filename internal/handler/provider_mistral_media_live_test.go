package handler_test

import (
	"bytes"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"multirag/internal/common"
	"multirag/internal/entity/models"
	"multirag/internal/service"
	"multirag/internal/testsupport"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
)

func exerciseMistralMedia(t *testing.T, svc *service.ModelProviderService, db *sql.DB, request func(string, string, string, map[string]any) (int, map[string]any)) {
	const (
		provider = "Mistral"
		asr      = "voxtral-mini-latest"
		tts      = "voxtral-mini-tts-2603"
		instance = "voxtral-audio"
		prefix   = "/api/v1/providers/Mistral"
	)
	if code, err := svc.AddModelProvider(t.Context(), provider, "owner"); err != nil || code != common.CodeSuccess {
		t.Fatal(code, err)
	}
	var calls atomic.Int32
	var rotated atomic.Bool
	mp3 := make([]byte, 417)
	copy(mp3, []byte{0xff, 0xfb, 0x90, 0x64})
	vendor := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		expected := "fixture-mistral"
		if rotated.Load() {
			expected = "fixture-rotated"
		}
		if r.Header.Get("Authorization") != "Bearer "+expected {
			t.Error("wrong model token")
		}
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/private/v1/audio/transcriptions":
			if r.FormValue("model") != asr || r.FormValue("voice_id") != "" {
				t.Error("invalid ASR auth or model")
			}
			fmt.Fprint(w, `{"text":"caption"}`)
		case "/private/v1/audio/speech":
			var body map[string]any
			if json.NewDecoder(r.Body).Decode(&body) != nil || body["voice_id"] != "fixture-voice" || body["model"] != tts || body["stream"] != false {
				t.Error("incorrect speech payload")
			}
			fmt.Fprintf(w, `{"audio_data":"%s"}`, base64.StdEncoding.EncodeToString(mp3))
		default:
			t.Error("unregistered path")
		}
	}))
	check := func(method, path, user string, payload map[string]any, success bool) {
		t.Helper()
		status, response := request(method, prefix+path, user, payload)
		if (response["code"] == float64(common.CodeSuccess)) != success || strings.Contains(fmt.Sprint(response), "fixture-") {
			t.Fatalf("Mistral %s %s status=%d code=%v", method, path, status, response["code"])
		}
	}
	base := vendor.URL + "/private/v1"
	check("POST", "/connection", "owner", map[string]any{"api_key": "fixture-mistral", "base_url": base, "model_ids": []string{tts}}, false)
	if calls.Load() != 0 {
		t.Fatal("missing voice contacted provider")
	}
	check("POST", "/instances", "owner", map[string]any{"api_key": `{"api_key":"fixture-mistral","voice_id":"fixture-voice"}`, "base_url": base, "instance_name": instance, "model_ids": []string{asr, tts}}, true)
	if calls.Load() != 2 {
		t.Fatal(calls.Load())
	}
	const edit = "/instances/" + instance
	check("PUT", edit, "other", map[string]any{"api_key": "fixture-other"}, false)
	check("PUT", edit, "owner", map[string]any{"base_url": base + "/other"}, false)
	check("PUT", edit, "owner", map[string]any{"api_key": "fixture-rotated"}, true)
	check("GET", edit+"/models", "owner", nil, true)
	rotated.Store(true)
	var count int
	if err := db.QueryRow(`SELECT count(*) FROM tenant_model_instance i JOIN tenant_model m ON m.instance_id=i.id WHERE i.instance_name=$1 AND i.api_key::jsonb='{"api_key":"fixture-rotated","voice_id":"fixture-voice"}'::jsonb AND m.model_name IN ($2,$3)`, instance, asr, tts).Scan(&count); err != nil || count != 2 {
		t.Fatal("invalid rotation", err, count)
	}
	if _, _, err := svc.AudioSpeech(t.Context(), provider, instance, tts, "other", "secret", nil, nil); err == nil || calls.Load() != 2 {
		t.Fatal("foreign playback")
	}
	result, code, err := svc.AudioSpeech(t.Context(), provider, instance, tts, "owner", "hello", nil, nil)
	if err != nil || code != common.CodeSuccess || !bytes.Equal(result.Audio, mp3) {
		t.Fatal("speech failed", code, err)
	}
	transcript, code, err := svc.TranscribeAudio(t.Context(), provider, instance, asr, "owner", []byte("fixture"), nil, &models.ASRConfig{Format: "wav"})
	if err != nil || code != common.CodeSuccess || transcript.Text == nil || *transcript.Text != "caption" {
		t.Fatal("transcription failed", code, err)
	}
	check("PUT", edit, "owner", map[string]any{"base_url": base + "/other", "api_key": "fixture-alternate"}, true)
	if err := db.QueryRow(`SELECT count(*) FROM tenant_model_instance WHERE instance_name=$1 AND api_key='fixture-alternate'`, instance).Scan(&count); err != nil || count != 1 || calls.Load() != 4 {
		t.Fatal("voice crossed endpoints", err, count, calls.Load())
	}
	if code, err := svc.DropProviderInstances(t.Context(), provider, "owner", []string{instance}); err != nil || code != common.CodeSuccess {
		t.Fatal(err)
	}
}
