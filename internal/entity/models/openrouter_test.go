package models

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
)

func TestOpenRouterChatHTTP(t *testing.T) {
	for _, instance := range []string{"qwen_model", "glm_model"} {
		t.Run(instance, func(t *testing.T) {
			t.Parallel()
			key := "key-" + instance
			history := []Message{{Role: "system", Content: "rules"}, {Role: "assistant", Content: "previous", ReasoningContent: stringPtr("thought")}, {Role: "user", Content: []any{map[string]any{"type": "text", "text": "question"}}}}
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("Authorization") != "Bearer "+key {
					t.Error("credentials crossed instances")
				}
				if r.URL.Path == "/v1/models" {
					if r.Method != http.MethodGet || r.ContentLength > 0 {
						t.Error("invalid discovery request")
					}
					fmt.Fprintf(w, `{"data":[{"id":%q}]}`, instance)
					return
				}
				if r.URL.Path != "/v1/chat/completions" || r.Method != http.MethodPost {
					t.Error("wrong chat endpoint")
				}
				var body map[string]any
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Error(err)
					return
				}
				messages, _ := body["messages"].([]any)
				if len(messages) != 3 || messages[1].(map[string]any)["reasoning"] != "thought" || body["model"] != instance || body["temperature"] != float64(0) || body["max_tokens"] != float64(12) {
					t.Error("history/options lost", body)
				}
				if !reflect.DeepEqual(body["reasoning"], map[string]any{"enabled": false}) || body["thinking"] != nil || body["do_sample"] != nil {
					t.Error("wrong reasoning controls", body)
				}
				if body["stream"] == true {
					fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"reasoning\":\"reason\",\"content\":\"answer\"}}]}\n\ndata: [DONE]\n\n")
				} else {
					fmt.Fprint(w, `{"choices":[{"message":{"content":"answer","reasoning":"reason"}}]}`)
				}
			}))
			defer server.Close()
			urls := map[string]string{"default": server.URL + "/v1/"}
			driver, err := NewModelFactory().CreateModelDriver("OpenRouter", urls, URLSuffix{Chat: "/chat/completions", Models: "models"})
			if err != nil || driver.Name() != "openrouter" {
				t.Fatal(driver, err)
			}
			urls["default"] = "http://invalid.invalid"
			api := &APIConfig{APIKey: &key, Region: stringPtr("")}
			on, off, zero, max := true, false, 0.0, 12
			config := &ChatConfig{Stream: &on, Thinking: &off, Temperature: &zero, MaxTokens: &max}
			response, err := driver.ChatWithMessages(t.Context(), instance, history, api, config, nil)
			if err != nil || response == nil || *response.Answer != "answer" || *response.ReasoningContent != "reason" {
				t.Fatal(response, err)
			}
			config.Stream = &off
			var frames []string
			err = driver.ChatStreamlyWithSender(t.Context(), instance, history, api, config, nil, func(content, reasoning *string) error {
				if reasoning != nil {
					frames = append(frames, *reasoning)
				}
				if content != nil {
					frames = append(frames, *content)
				}
				return nil
			})
			if err != nil || !reflect.DeepEqual(frames, []string{"reason", "answer", "[DONE]"}) {
				t.Fatal(frames, err)
			}
			if names, err := discoveredModelNames(driver.ListModels(t.Context(), api)); err != nil || !reflect.DeepEqual(names, []string{instance}) {
				t.Fatal(names, err)
			}
		})
	}
}

func TestOpenRouterReasoningRequests(t *testing.T) {
	for _, tc := range []struct {
		name   string
		config *ChatConfig
		want   any
	}{
		{"omitted", nil, nil},
		{"empty effort", &ChatConfig{Effort: stringPtr("")}, nil},
		{"default effort", &ChatConfig{Effort: stringPtr("default")}, nil},
		{"enabled", &ChatConfig{Thinking: new(true)}, map[string]any{"enabled": true}},
		{"disabled", &ChatConfig{Thinking: new(false)}, map[string]any{"enabled": false}},
		{"effort only", &ChatConfig{Effort: stringPtr("high")}, map[string]any{"effort": "high"}},
		{"effort overrides enabled", &ChatConfig{Thinking: new(true), Effort: stringPtr("high")}, map[string]any{"effort": "high"}},
		{"effort overrides disabled", &ChatConfig{Thinking: new(false), Effort: stringPtr("high")}, map[string]any{"effort": "high"}},
		{"empty keeps disabled", &ChatConfig{Thinking: new(false), Effort: stringPtr("")}, map[string]any{"enabled": false}},
		{"default keeps enabled", &ChatConfig{Thinking: new(true), Effort: stringPtr("default")}, map[string]any{"enabled": true}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			key := "fixture"
			requests := make(chan map[string]any, 2)
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost || r.URL.Path != "/v1/chat/completions" || r.Header.Get("Authorization") != "Bearer "+key {
					t.Errorf("unexpected OpenRouter request: %s %s", r.Method, r.URL.Path)
				}
				var body map[string]any
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Errorf("request JSON: %v", err)
					http.Error(w, "invalid request", http.StatusBadRequest)
					return
				}
				requests <- body
				if body["stream"] == true {
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"reasoning\":\"first\"}}]}\n\ndata: {\"choices\":[{\"delta\":{\"content\":\"answer\"}}]}\n\ndata: [DONE]\n\n")
					return
				}
				fmt.Fprint(w, `{"choices":[{"message":{"content":"answer","reasoning":"first"}}]}`)
			}))
			defer server.Close()
			driver := NewOpenRouterModel(map[string]string{"default": server.URL + "/v1"}, URLSuffix{Chat: "chat/completions", AsyncChat: "unexpected"})
			messages := []Message{{Role: "user", Content: "q"}}
			api := &APIConfig{APIKey: &key}
			// OpenAI-shaped IDs must still use the OpenRouter reasoning object.
			modelName := "gpt-5"
			bound := NewChatModel(driver, &modelName, api)
			if tc.config != nil {
				bound.ModelConfig = *tc.config
			}
			answer, err := bound.ChatWithMessages(t.Context(), messages, nil, nil)
			if err != nil || answer.Answer == nil || *answer.Answer != "answer" {
				t.Fatalf("chat = %v, error = %v", answer, err)
			}
			var frames []string
			err = bound.ChatStreamlyWithSender(t.Context(), messages, nil, nil, func(content, reasoning *string) error {
				if reasoning != nil {
					frames = append(frames, *reasoning)
				}
				if content != nil {
					frames = append(frames, *content)
				}
				return nil
			})
			if err != nil || !reflect.DeepEqual(frames, []string{"first", "answer", "[DONE]"}) {
				t.Fatalf("stream frames = %v, error = %v", frames, err)
			}
			for _, stream := range []bool{false, true} {
				body := <-requests
				reasoning, present := body["reasoning"]
				_, legacyEffort := body["reasoning_effort"]
				_, legacyThinking := body["thinking"]
				if body["stream"] != stream || present != (tc.want != nil) || !reflect.DeepEqual(reasoning, tc.want) || legacyEffort || legacyThinking {
					t.Errorf("stream=%t: body = %v, expected reasoning %v and no legacy keys", stream, body, tc.want)
				}
			}
		})
	}
}

func TestOpenRouterFailuresHTTP(t *testing.T) { testHostedChatFailures(t, "OpenRouter", false) }
func TestOpenRouterCancelHTTP(t *testing.T)   { testHostedCancellation(t, "OpenRouter", false) }

func TestOpenRouterDiscoveryFailures(t *testing.T) {
	for _, body := range []string{`{}`, `{"data":null}`, `{"data":[{}]}`, `{"data":[{"id":123}]}`, `{"error":"private-body","data":[]}`} {
		t.Run(body, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { fmt.Fprint(w, body) }))
			defer server.Close()
			driver := NewOpenRouterModel(map[string]string{"default": server.URL}, URLSuffix{Models: "models"})
			if _, err := discoveredModelNames(driver.ListModels(t.Context(), &APIConfig{APIKey: stringPtr("key")})); err == nil || strings.Contains(err.Error(), "private-body") {
				t.Fatal(err)
			}
		})
	}
}

func TestProviderEmptyRegionChatHTTP(t *testing.T) {
	for _, provider := range []string{"Tongyi-Qianwen", "DeepSeek", "GiteeAI", "SiliconFlow", "Moonshot", "NVIDIA", "OpenAI", "OpenRouter", "VolcEngine", "XAI", "ZHIPU-AI", "LM-Studio", "VLLM"} {
		t.Run(provider, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/chat/completions" {
					t.Error("empty region did not select default", r.URL.Path)
				}
				var body map[string]any
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Error(err)
				}
				if body["stream"] == true {
					fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"content\":\"answer\"}}]}\n\ndata: [DONE]\n\n")
				} else {
					fmt.Fprint(w, `{"choices":[{"message":{"content":"answer","reasoning_content":"reason"}}]}`)
				}
			}))
			defer server.Close()
			driver, _ := NewModelFactory().CreateModelDriver(provider, map[string]string{"default": server.URL}, URLSuffix{Chat: "chat/completions"})
			api := &APIConfig{APIKey: stringPtr("key"), Region: stringPtr("")}
			history := []Message{{Role: "user", Content: "q"}}
			response, err := driver.ChatWithMessages(t.Context(), "model", history, api, nil, nil)
			if err != nil || response == nil || *response.Answer != "answer" {
				t.Fatal(response, err)
			}
			if err := driver.ChatStreamlyWithSender(t.Context(), "model", history, api, nil, nil, func(*string, *string) error { return nil }); err != nil {
				t.Fatal(err)
			}
		})
	}
}
