package models

import (
	"encoding/json"
	"fmt"
	"net/http"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
)

func TestHostedProviderStreamSelection(t *testing.T) {
	for _, provider := range []string{"Astraflow", "GPUStack", "Tencent Hunyuan", "Mistral", "NovitaAI", "TokenHub", "TokenPony"} {
		t.Run(provider, func(t *testing.T) {
			var calls atomic.Int32
			srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				call := calls.Add(1)
				var body map[string]any
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Error(err)
					w.WriteHeader(400)
					return
				}
				if r.Method != "POST" || body["model"] != "test" || body["stream"] != (call > 1) {
					t.Errorf("request %d: %v", call, body)
				}
				if call == 1 {
					fmt.Fprint(w, "{\"choices\":[{\"message\":{\"role\":\"assistant\",\"content\":\"ok\"}}]}")
					return
				}
				w.Header().Set("Content-Type", "text/event-stream")
				fmt.Fprint(w, "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"ok\"}}]}\n\ndata: [DONE]\n\n")
			}))
			driver, err := NewModelFactory().CreateModelDriver(provider, map[string]string{"default": srv.URL}, URLSuffix{Chat: "chat/completions"})
			if err != nil {
				t.Fatal(err)
			}
			api := &APIConfig{APIKey: stringPtr("test")}
			messages := []Message{{Role: "user", Content: "query"}}
			yes, no := true, false
			var frames []string
			err = driver.ChatStreamlyWithSender(t.Context(), "test", messages, api, &ChatConfig{Stream: &no}, nil, moonshotFrameCollector(&frames))
			if err == nil || !strings.Contains(err.Error(), "stream must be true") || calls.Load() != 0 || len(frames) != 0 {
				t.Fatalf("explicit false reached transport or sender: %v %v", err, frames)
			}
			response, err := driver.ChatWithMessages(t.Context(), "test", messages, api, &ChatConfig{Stream: &yes}, nil)
			if err != nil || response == nil || response.Answer == nil || *response.Answer != "ok" {
				t.Fatalf("non-stream response: %v %v", response, err)
			}
			for _, setting := range []*bool{nil, &yes} {
				frames = nil
				err = driver.ChatStreamlyWithSender(t.Context(), "test", messages, api, &ChatConfig{Stream: setting}, nil, moonshotFrameCollector(&frames))
				if err != nil || !reflect.DeepEqual(frames, []string{"ok", "[DONE]"}) {
					t.Fatalf("streaming: %v %v", err, frames)
				}
			}
			if calls.Load() != 3 {
				t.Errorf("sent %d requests", calls.Load())
			}
		})
	}
}
