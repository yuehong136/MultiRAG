package models

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"testing"
)

func TestRAGconChat(t *testing.T) {
	testHostedChatHTTP(t, "RAGcon", nil)
}

func TestRAGconCapabilities(t *testing.T) {
	p := voiceCatalog(t, "RAGcon")
	if p.URL["default"] != "https://connect.ragcon.com/v1" {
		t.Fatal(p.URL)
	}
	key, model := "credential", "deployment"
	api := &APIConfig{APIKey: &key}
	srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer credential" {
			t.Error("authorization lost")
		}
		var payload map[string]any
		if r.Method == "POST" && !strings.Contains(r.URL.Path, "transcriptions") {
			if err := json.NewDecoder(r.Body).Decode(&payload); err != nil || payload["model"] != model {
				t.Error(payload, err)
			}
		}
		switch r.URL.Path {
		case "/relay/v1/models":
			fmt.Fprint(w, `{"data":[{"id":"deployment"}]}`)
		case "/relay/v1/embeddings":
			if payload["dimensions"] != float64(2) {
				t.Error(payload)
			}
			fmt.Fprint(w, `{"data":[{"index":1,"embedding":[3,4]},{"index":0,"embedding":[1,2]}],"usage":{"total_tokens":5}}`)
		case "/relay/v1/rerank":
			if payload["query"] != "find" || payload["top_n"] != float64(1) {
				t.Error(payload)
			}
			fmt.Fprint(w, `{"results":[{"index":1,"relevance_score":0.9}]}`)
		case "/relay/v1/audio/transcriptions":
			if r.FormValue("language") != "zh" || r.FormValue("model") != model {
				t.Error("invalid multipart")
			}
			if r.FormValue("stream") == "true" {
				w.Header().Set("Content-Type", "text/event-stream")
				fmt.Fprint(w, `data: {"type":"transcript.text.delta","delta":"hello"}

data: {"type":"transcript.text.done","text":"hello"}

`)
				return
			}
			fmt.Fprint(w, `{"text":"hello"}`)
		case "/relay/v1/audio/speech":
			if payload["voice"] != "alloy" || payload["input"] != "speak" {
				t.Error(payload)
			}
			w.Header().Set("Content-Type", "audio/mpeg")
			fmt.Fprint(w, "ID3voice")
		default:
			t.Error(r.URL.Path)
		}
	}))
	urls := map[string]string{"default": srv.URL + "/relay/v1"}
	driver, err := NewModelFactory().CreateModelDriver("ragcon", urls, p.URLSuffix)
	if err != nil {
		t.Fatal(err)
	}
	d := driver.(*RAGconModel)
	urls["default"] = "http://127.0.0.1:1"
	rows, err := d.ListModels(t.Context(), api)
	if err != nil || len(rows) != 1 || rows[0].Name != model {
		t.Fatal(rows, err)
	}
	if err := d.CheckConnection(t.Context(), api); err != nil {
		t.Fatal(err)
	}
	if _, err := d.Balance(t.Context(), api); !errors.Is(err, ErrUnsupportedCapability) {
		t.Fatal(err)
	}
	docs := []string{"zero", "one"}
	vectors, err := d.Embed(t.Context(), &model, docs, api, &EmbeddingConfig{Dimension: 2}, nil)
	if err != nil || len(vectors) != 2 || vectors[0].Embedding[1] != 2 || vectors[1].Embedding[1] != 4 {
		t.Fatal(vectors, err)
	}
	ranked, err := d.Rerank(t.Context(), &model, "find", docs, api, &RerankConfig{TopN: 1}, nil)
	if err != nil || len(ranked.Data) != 1 || ranked.Data[0].Index != 1 || ranked.Data[0].RelevanceScore != 0.9 {
		t.Fatal(ranked, err)
	}
	if v, e := d.Embed(t.Context(), &model, nil, api, nil, nil); e != nil || len(v) != 0 {
		t.Fatal(v, e)
	}
	if v, e := d.Rerank(t.Context(), &model, "find", nil, api, nil, nil); e != nil || len(v.Data) != 0 {
		t.Fatal(v, e)
	}
	cfg := &ASRConfig{Language: []string{"zh"}}
	result, err := d.TranscribeAudio(t.Context(), &model, []byte("voice"), api, cfg, nil)
	if err != nil || *result.Text != "hello" {
		t.Fatal(result, err)
	}
	var text string
	err = d.TranscribeAudioWithSender(t.Context(), &model, []byte("voice"), api, cfg, nil, func(part *ASRResponse) error { text += *part.Text; return nil })
	if err != nil || text != "hello" {
		t.Fatal(text, err)
	}
	synth := &TTSConfig{Voice: "alloy", Format: "mp3"}
	sound, err := d.AudioSpeech(t.Context(), &model, "speak", api, synth, nil)
	if err != nil || string(sound.Audio) != "ID3voice" {
		t.Fatal(sound, err)
	}
	var speech []byte
	err = d.AudioSpeechWithSender(t.Context(), &model, "speak", api, synth, nil, func(part *TTSResponse) error { speech = append(speech, part.Audio...); return nil })
	if err != nil || string(speech) != "ID3voice" {
		t.Fatal(string(speech), err)
	}
	stop := errors.New("done")
	if err = d.AudioSpeechWithSender(t.Context(), &model, "speak", api, synth, nil, func(*TTSResponse) error { return stop }); !errors.Is(err, stop) {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	api.Context = ctx
	if _, err = d.TranscribeAudio(ctx, &model, []byte("audio"), api, cfg, nil); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
}

func TestRAGconRejectsInvalidResponses(t *testing.T) {
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasSuffix(r.URL.Path, "speech") {
			w.WriteHeader(503)
			fmt.Fprint(w, "private body")
			return
		}
		fmt.Fprint(w, `{"data":[{"id":"a"},{"id":"a"}],"results":[{"index":9,"relevance_score":1}]}`)
	}))
	d := NewRAGconModel(map[string]string{"default": server.URL}, voiceCatalog(t, "RAGcon").URLSuffix)
	model, key := "fixture", "credential"
	api := &APIConfig{APIKey: &key}
	if _, err := d.ListModels(t.Context(), api); err == nil {
		t.Fatal("duplicate deployment accepted")
	}
	if _, err := d.Rerank(t.Context(), &model, "query", []string{"doc"}, api, nil, nil); err == nil {
		t.Fatal("out-of-range rank")
	}
	if _, err := d.TranscribeAudio(t.Context(), &model, []byte("audio"), api, nil, nil); err == nil {
		t.Fatal("missing transcript")
	}
	if _, err := d.AudioSpeech(t.Context(), &model, "text", api, &TTSConfig{Voice: "alloy"}, nil); err == nil || strings.Contains(err.Error(), "private body") {
		t.Fatal(err)
	}
}
