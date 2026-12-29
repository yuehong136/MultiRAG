package models

import (
	"encoding/json"
	"fmt"
	"net/http"
	"testing"
)

func TestQwen3RequiredThinkingOnWire(t *testing.T) {
	requests := make(chan map[string]any, 1)
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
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
	urls := map[string]string{"default": server.URL}
	suffix := URLSuffix{Chat: "chat/completions"}
	api := &APIConfig{APIKey: stringPtr("fixture")}
	messages := []Message{{Role: "user", Content: "source"}}
	for _, provider := range []struct {
		driver ModelDriver
		nested bool
	}{
		{NewVLLMModel(urls, suffix), true},
		{NewOpenAIAPICompatibleModel(urls, suffix), true},
		{NewAliyunModel(urls, suffix), false},
		{NewSiliconFlowModel(urls, suffix), false},
	} {
		t.Run(provider.driver.Name(), func(t *testing.T) {
			for _, tc := range []struct {
				name     string
				selected *bool
				want     bool
			}{
				{"qwen3-8b", nil, false},
				{"vendor/QwEn3-32B", boolPtr(true), true},
				{"QwEn3-MAX-PREVIEW", boolPtr(false), true},
				{"qwen3.8-2.4T-A95B", nil, true},
			} {
				for _, stream := range []bool{false, true} {
					cfg := &ChatConfig{Thinking: tc.selected}
					var err error
					if stream {
						err = provider.driver.ChatStreamlyWithSender(t.Context(), tc.name, messages, api, cfg, nil, func(*string, *string) error { return nil })
					} else {
						_, err = provider.driver.ChatWithMessages(t.Context(), tc.name, messages, api, cfg, nil)
					}
					if err != nil {
						t.Fatal(err)
					}
					var body map[string]any
					select {
					case body = <-requests:
					default:
						t.Fatal("missing request")
					}
					flag, hasTop := body["enable_thinking"]
					template, hasTemplate := body["chat_template_kwargs"].(map[string]any)
					if provider.nested {
						flag = template["enable_thinking"]
					}
					if hasTop == provider.nested || hasTemplate != provider.nested || flag != tc.want || body["thinking"] != nil {
						t.Fatalf("%s stream=%v: %v", tc.name, stream, body)
					}
					if cfg.Thinking != tc.selected || tc.name == "QwEn3-MAX-PREVIEW" && *tc.selected {
						t.Fatal("caller controls were changed")
					}
				}
			}
		})
	}
}
