package models

import (
	"encoding/json"
	"fmt"
	"net/http"
	"testing"
)

func TestSiliconFlowThinkingPayload(t *testing.T) {
	for _, stream := range []bool{false, true} {
		for _, tc := range []struct {
			name string
			set  *bool
			want *bool
		}{
			{"Qwen3/32B", nil, new(false)}, {"other", nil, nil}, {"Qwen3/32B", new(true), new(true)}, {"other", new(false), new(false)},
		} {
			t.Run(fmt.Sprintf("%s-stream-%v", tc.name, stream), func(t *testing.T) {
				srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					var body map[string]any
					if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
						t.Error(err)
					}
					got, ok := body["enable_thinking"]
					if ok != (tc.want != nil) || ok && got != *tc.want {
						t.Errorf("thinking field = %v, present %v", got, ok)
					}
					if _, found := body["thinking"]; found {
						t.Error("unexpected thinking object")
					}
					if stream {
						fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"content\":\"yes\"}}]}\n\ndata: [DONE]\n\n")
					} else {
						fmt.Fprint(w, `{"choices":[{"message":{"content":"yes"}}]}`)
					}
				}))
				driver := NewSiliconFlowModel(map[string]string{"default": srv.URL}, URLSuffix{Chat: "chat/completions"})
				api := &APIConfig{APIKey: stringPtr("test")}
				msgs := []Message{{Role: "user", Content: "q"}}
				cfg := &ChatConfig{Thinking: tc.set}
				var err error
				if stream {
					err = driver.ChatStreamlyWithSender(t.Context(), tc.name, msgs, api, cfg, nil, func(*string, *string) error { return nil })
				} else {
					_, err = driver.ChatWithMessages(t.Context(), tc.name, msgs, api, cfg, nil)
				}
				if err != nil {
					t.Fatal(err)
				}
			})
		}
	}
}
