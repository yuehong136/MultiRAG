package service

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"image/png"
	"io"
	"net/http"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"multirag/internal/common"
	"multirag/internal/entity/models"
	"multirag/internal/testsupport"
)

func probeTarget(name, kind string) InstanceModelInfo {
	return InstanceModelInfo{Name: name, Types: []string{kind}, MaxTokens: new(int)}
}

func TestProviderVerificationOneReceiptPerModel(t *testing.T) {
	var mu sync.Mutex
	var seen []string
	server := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Model    string
			Messages []struct {
				Role    string
				Content json.RawMessage
			}
			Input     []string
			Query     string
			Documents []string
		}
		if r.Method != "POST" || r.Header.Get("Authorization") != "Bearer private" || json.NewDecoder(r.Body).Decode(&body) != nil {
			t.Error("bad probe request")
			return
		}
		mu.Lock()
		seen = append(seen, body.Model)
		mu.Unlock()
		switch body.Model {
		case "first", "second", "fail", "vision":
			if r.URL.Path != "/v1/chat/completions" || len(body.Messages) != 1 || body.Messages[0].Role != "user" {
				t.Error("chat route")
				return
			}
			if body.Model == "vision" {
				var content []struct {
					Type  string
					Image struct{ URL string } `json:"image_url"`
				}
				if json.Unmarshal(body.Messages[0].Content, &content) != nil || len(content) != 2 || content[1].Type != "image_url" || !strings.HasPrefix(content[1].Image.URL, "data:image/png;base64,") {
					t.Error("missing vision image")
					return
				}
			} else if string(body.Messages[0].Content) != `"Hi"` {
				t.Error("unexpected prompt")
			}
			if body.Model == "fail" {
				http.Error(w, "private", 401)
				return
			}
			fmt.Fprint(w, `{"choices":[{"message":{"content":"OK"}}]}`)
		case "vector", "empty":
			if r.URL.Path != "/v1/embeddings" || len(body.Input) != 1 {
				t.Error("embedding payload")
				return
			}
			if body.Model == "empty" {
				fmt.Fprint(w, `{"data":[{"index":0,"embedding":[]}]}`)
				return
			}
			fmt.Fprint(w, `{"data":[{"index":0,"embedding":[0.25]}]}`)
		case "rank", "bad-score":
			if r.URL.Path != "/v1/rerank" || len(body.Documents) != 1 || body.Query == "" {
				t.Error("rerank payload")
				return
			}
			if body.Model == "bad-score" {
				fmt.Fprint(w, `{"results":[{"index":0,"relevance_score":1e1000}]}`)
				return
			}
			fmt.Fprint(w, `{"results":[{"index":0,"relevance_score":0.6}]}`)
		default:
			t.Error("unknown probe")
		}
	}))
	key := "private"
	api := &models.APIConfig{APIKey: &key}
	driver := models.NewVLLMModel(map[string]string{"default": server.URL + "/v1"}, models.URLSuffix{Chat: "chat/completions", Embedding: "embeddings", Rerank: "rerank"})
	for _, order := range [][]string{{"first", "fail", "second"}, {"fail", "second", "first"}} {
		mu.Lock()
		seen = nil
		mu.Unlock()
		entries := []InstanceModelInfo{probeTarget(order[0], "chat"), probeTarget(order[1], "chat"), probeTarget(order[2], "chat"), probeTarget("vector", "embedding"), probeTarget("rank", "rerank"), probeTarget("vision", "vision"), probeTarget("empty", "embedding"), probeTarget("bad-score", "rerank")}
		report, code, err := verifyProviderModel(t.Context(), driver, api, "VLLM", entries)
		if err != nil || code != common.CodeSuccess || !report.Verified || len(report.Results) != len(entries) {
			t.Fatalf("missing verification %v %v", report, err)
		}
		for i, row := range report.Results {
			failure := slices.Contains([]string{"fail", "empty", "bad-score"}, entries[i].Name)
			if !row.Attempted || row.Verified == failure || row.ModelName != entries[i].Name || strings.Contains(row.Reason, key) {
				t.Fatalf("wrong receipt %d: %#v", i, row)
			}
		}
		mu.Lock()
		names := slices.Clone(seen)
		mu.Unlock()
		slices.Sort(names)
		if !slices.Equal(names, []string{"bad-score", "empty", "fail", "first", "rank", "second", "vector", "vision"}) {
			t.Fatalf("missing calls %v", names)
		}
	}
	if api.Context != nil || api.ModelName != "" {
		t.Fatal("caller config mutated")
	}
	bad := probeTarget("fail", "chat")
	report, code, err := verifyProviderModel(t.Context(), driver, api, "VLLM", []InstanceModelInfo{bad})
	if err == nil || code == common.CodeSuccess || report.Results[0].Verified || strings.Contains(err.Error(), key) {
		t.Fatal("all failures accepted or leaked")
	}
	if report, _, err := verifyProviderModel(t.Context(), driver, api, "VLLM", []InstanceModelInfo{bad, bad}); err == nil || report != nil {
		t.Fatal("duplicate selection accepted")
	}
}

func TestProviderVerificationMedia(t *testing.T) {
	server := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" {
			t.Error("expected a model request")
			return
		}
		switch r.URL.Path {
		case "/v1/audio/transcriptions":
			if r.Header.Get("Authorization") != "" {
				t.Error("unexpected bearer")
			}
			file, header, err := r.FormFile("file")
			if err != nil {
				t.Error("missing recording")
				return
			}
			defer file.Close()
			data, err := io.ReadAll(file)
			if err != nil || !strings.HasPrefix(header.Header.Get("Content-Type"), "audio/") || len(data) != 16044 || string(data[:4]) != "RIFF" || string(data[8:12]) != "WAVE" || binary.LittleEndian.Uint32(data[24:28]) != 16000 || !bytes.Equal(data[44:], make([]byte, 16000)) {
				t.Error("invalid silent WAV")
				return
			}
			if r.FormValue("model") == "missing" {
				fmt.Fprint(w, `{}`)
				return
			}
			fmt.Fprint(w, `{"text":""}`)
		case "/v1/ocr":
			var req struct {
				File     string
				FileType int
			}
			if json.NewDecoder(r.Body).Decode(&req) != nil || req.FileType != 1 {
				t.Error("image type")
				return
			}
			decoded, err := base64.StdEncoding.DecodeString(req.File)
			if err != nil {
				t.Error(err)
				return
			}
			if _, err := png.Decode(bytes.NewReader(decoded)); err != nil {
				t.Error(err)
				return
			}
			fmt.Fprint(w, `{"result":{"layoutParsingResults":[{"markdown":{"text":"page"}}]}}`)
		case "/v1/audio/speech":
			var req struct {
				Model, Input, Voice string
				Format              string `json:"response_format"`
			}
			if json.NewDecoder(r.Body).Decode(&req) != nil {
				t.Error("invalid speech request")
				return
			}
			if strings.HasPrefix(req.Model, "canopylabs/") {
				if req.Format != "wav" || !(req.Input == "hello" && req.Voice == "troy" || req.Input == "مرحبا" && req.Voice == "noura") {
					t.Error("Groq speech payload")
				}
				w.Header().Set("Content-Type", "audio/wav")
			} else {
				if req.Input != "hello" || req.Voice != "alloy" {
					t.Error("OpenAI speech payload")
				}
				w.Header().Set("Content-Type", "audio/mpeg")
			}
			if req.Model != "empty" {
				fmt.Fprint(w, "audio")
			}
		default:
			t.Error("unknown media endpoint")
		}
	}))
	urls := map[string]string{"default": server.URL + "/v1"}
	asr := models.NewFunASRModel(urls, models.URLSuffix{ASR: "audio/transcriptions"})
	groq := models.NewGroqModel(urls, models.URLSuffix{TTS: "audio/speech"})
	tts := models.NewOpenAIModel(urls, models.URLSuffix{TTS: "audio/speech"})
	ocr := models.NewBaiduModel(urls, models.URLSuffix{OCR: "ocr"})
	for _, tc := range []struct {
		d                    models.ModelDriver
		provider, name, kind string
		ok                   bool
	}{
		{asr, "FunASR", "deployed", "speech2text", true}, {asr, "FunASR", "missing", "speech2text", false}, {asr, "FunASR", "forbidden", "chat", false},
		{groq, "Groq", "canopylabs/orpheus-v1-english", "tts", true}, {groq, "Groq", "canopylabs/orpheus-arabic-saudi", "tts", true},
		{tts, "OpenAI", "tts-1", "tts", true}, {tts, "OpenAI", "empty", "tts", false}, {ocr, "BaiduYiyan", "image", "ocr", true}, {tts, "OpenAI", "no-driver", "ocr", false},
	} {
		key := "private"
		if tc.d == asr {
			key = ""
		}
		report, code, err := verifyProviderModel(t.Context(), tc.d, &models.APIConfig{APIKey: &key}, tc.provider, []InstanceModelInfo{probeTarget(tc.name, tc.kind)})
		if (code == common.CodeSuccess) != tc.ok || (err == nil) != tc.ok || (report != nil && report.Verified) != tc.ok {
			t.Errorf("bad %s result %v, %v", tc.name, report, err)
		}
	}
}

func TestProviderVerificationCancellation(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	var calls atomic.Int32
	closed := make(chan struct{}, 6)
	server := testsupport.NewHTTP(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		if calls.Add(1) == 4 {
			cancel()
		}
		<-r.Context().Done()
		closed <- struct{}{}
	}))
	driver := models.NewVLLMModel(map[string]string{"default": server.URL + "/v1"}, models.URLSuffix{Chat: "chat/completions"})
	entries := make([]InstanceModelInfo, 6)
	for i := range entries {
		entries[i] = probeTarget(fmt.Sprint(i), "chat")
	}
	report, _, err := verifyProviderModel(ctx, driver, &models.APIConfig{}, "VLLM", entries)
	if !errors.Is(err, context.Canceled) || report != nil || calls.Load() != 4 {
		t.Fatal("cancelled verification was not bounded", err)
	}
	for range 4 {
		select {
		case <-closed:
		case <-time.After(2 * time.Second):
			t.Fatal("provider not cancelled")
		}
	}
	for _, driver := range []models.ModelDriver{&models.BuiltinModel{}, &models.XunFeiModel{}} {
		if _, err := checkWithoutInference(t.Context(), &models.APIConfig{}, driver); err == nil || !strings.Contains(err.Error(), "unsupported") {
			t.Fatal("CLI issued an implicit model probe")
		}
	}
}
