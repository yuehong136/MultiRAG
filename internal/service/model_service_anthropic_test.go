package service

import (
	"encoding/json"
	"fmt"
	"net/http"
	"path/filepath"
	"sync/atomic"
	"testing"

	"multirag/internal/common"
	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

func TestAnthropicCatalogBoundChatHTTP(t *testing.T) {
	manager, err := models.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	provider := manager.FindProvider("Anthropic")
	if provider == nil || provider.ModelDriver.Name() != "anthropic" || provider.URLSuffix.Chat != "v1/messages" || len(provider.Models) != 13 {
		t.Fatal("Anthropic catalog/factory missing")
	}
	for _, model := range provider.Models {
		if !model.ModelTypeMap["chat"] || !model.ModelTypeMap["vision"] {
			t.Fatal("catalog capability lost")
		}
	}
	original := provider.URL["default"]
	for _, instance := range []string{"one", "two"} {
		t.Run(instance, func(t *testing.T) {
			t.Parallel()
			var calls atomic.Int32
			fixture := serviceDiscoveryTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				var body map[string]any
				json.NewDecoder(r.Body).Decode(&body)
				if r.URL.Path != "/instance/v1/messages" || r.Header.Get("x-api-key") != "credential-"+instance || body["system"] != "rules" {
					t.Error("native instance binding lost", body)
				}
				limit := float64(64000)
				if instance == "two" && body["stream"] == true {
					limit = 128
				}
				if body["max_tokens"] != limit {
					t.Errorf("wrong generated limit: %v", body["max_tokens"])
				}
				if body["stream"] == true {
					if r.Header.Get("Accept") != "text/event-stream" {
						t.Error("wrong accept")
					}
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprintf(w, `data: {"type":"message_start","message":{"id":"request-%s","usage":{"input_tokens":5}}}

data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"%s"}}

data: {"type":"message_delta","usage":{"output_tokens":2}}

data: {"type":"message_stop"}

`, instance, instance)
					return
				}
				fmt.Fprintf(w, `{"content":[{"type":"thinking","thinking":"reason"},{"type":"text","text":%q}]}`, instance)
			}))
			defer fixture.Close()
			extra, err := EncodeProviderInstanceExtra("office", fixture.URL+"/instance/")
			if err != nil {
				t.Fatal(err)
			}
			driver, api, err := instanceModelDriver(provider, &entity.TenantModelInstance{Status: "active", APIKey: "credential-" + instance, Extra: extra})
			if err != nil {
				t.Fatal(err)
			}
			name := "claude-sonnet-4-5-20250929"
			bound := models.NewChatModel(driver, &name, api)
			preset, err := manager.GetModelByName(provider.Name, name)
			if err != nil {
				t.Fatal(err)
			}
			applyModelChatDefaults(preset, &bound.ModelConfig)
			if bound.ModelConfig.ContextLength != 200000 || bound.ModelConfig.MaxOutput != 64000 {
				t.Fatal(bound.ModelConfig)
			}
			messages := []models.Message{{Role: "system", Content: "rules"}, {Role: "user", Content: "q"}}
			answer, err := bound.ChatWithMessages(t.Context(), messages, nil, nil)
			if err != nil || answer == nil || *answer.Answer != instance || *answer.ReasoningContent != "reason" {
				t.Fatal(answer, err)
			}
			var frames []string
			usage := new(common.ModelUsage)
			requested := 100000
			if instance == "two" {
				requested = 128
			}
			conf := map[string]any{"max_tokens": requested, "thinking": false}
			err = bound.ChatStreamlyWithSender(t.Context(), messages, conf, usage, func(a, _ *string) error {
				if a != nil {
					frames = append(frames, *a)
				}
				return nil
			})
			if err != nil || calls.Load() != 2 || len(frames) != 2 || frames[0] != instance || frames[1] != "[DONE]" || usage.TotalTokens != 7 || usage.RequestID != "request-"+instance {
				t.Fatal("stream lost bound instance", err, calls.Load(), frames, usage)
			}
			if conf["max_tokens"] != requested || *bound.ModelConfig.MaxTokens != 64000 || *preset.MaxOutput != 64000 {
				t.Fatal("shared output settings mutated")
			}
			if provider.URL["default"] != original {
				t.Fatal("catalog mutated")
			}
		})
	}
}
