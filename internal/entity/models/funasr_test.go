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
	var calls atomic.Int32
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		switch r.URL.Path {
		case "/v1/models":
			if r.Method != "GET" || r.Header.Get("Authorization") != "Bearer funasr" {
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
	rows, err := d.ListModels(api)
	if err != nil || len(rows) != 2 || rows[0].Name != "custom/sensevoice" || api.APIKey != nil {
		t.Fatal(err, rows)
	}
	for _, row := range rows {
		if !reflect.DeepEqual(row.ModelTypes, []string{"speech2text"}) || row.MaxTokens == nil || *row.MaxTokens != 8192 {
			t.Fatal(row)
		}
	}
	if err := d.CheckConnection(nil); err != nil {
		t.Fatal(err)
	}
	key := "custom"
	api.APIKey = &key
	res, err := d.TranscribeAudio(&rows[0].Name, []byte("audio"), api, &ASRConfig{Language: []string{"zh"}, Format: "mp3"}, nil)
	if err != nil || res == nil || *res.Text != "recorded" || key != "custom" {
		t.Fatal(res, err)
	}
	if _, err := d.ChatWithMessages("gpt-4", nil, api, nil, nil); !errors.Is(err, ErrUnsupportedCapability) {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	api.Context = ctx
	if _, err := d.ListModels(api); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if calls.Load() != 3 {
		t.Fatal(calls.Load())
	}
}
