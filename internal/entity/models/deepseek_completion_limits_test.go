package models

import (
	"encoding/json"
	"fmt"
	"net/http"
	"testing"
)

func TestDeepSeekCompletionLimitsOnWire(t *testing.T) {
	requests := make(chan map[string]any, 4)
	srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
			w.WriteHeader(400)
			return
		}
		requests <- body
		if body["stream"] == true {
			fmt.Fprint(w, "data: "+`{"choices":[{"delta":{"content":"OK"},"finish_reason":"stop"}]}`+"\n\ndata: [DONE]\n\n")
			return
		}
		fmt.Fprint(w, `{"choices":[{"message":{"role":"assistant","content":"OK"},"finish_reason":"stop"}],"usage":{"total_tokens":2}}`)
	}))
	driver := newDeepSeekForTest(srv.URL)
	api := &APIConfig{APIKey: stringPtr("fixture")}
	messages := []Message{{Role: "user", Content: "source"}}
	limit := 32768
	for _, stream := range []bool{false, true} {
		for _, cap := range []*int{nil, &limit} {
			cfg := &ChatConfig{MaxTokens: cap}
			var err error
			if stream {
				err = driver.ChatStreamlyWithSender(t.Context(), "deepseek-v4-flash", messages, api, cfg, nil, func(*string, *string) error { return nil })
			} else {
				_, err = driver.ChatWithMessages(t.Context(), "deepseek-v4-flash", messages, api, cfg, nil)
			}
			if err != nil {
				t.Fatal(err)
			}
			body := <-requests
			if _, ok := body["max_completion_tokens"]; ok {
				t.Fatal("unexpected max_completion_tokens")
			}
			got, ok := body["max_tokens"]
			if ok != (cap != nil) || ok && got != float64(limit) {
				t.Fatalf("stream %v unexpected cap %v", stream, got)
			}
		}
	}
}
