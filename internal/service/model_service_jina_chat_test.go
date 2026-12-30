package service

import (
	"encoding/json"
	"fmt"
	"multirag/internal/common"
	"net/http"
	"path/filepath"
	"testing"

	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

func TestJinaCatalogBoundChatHTTP(t *testing.T) {
	manager, err := models.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	provider := manager.FindProvider("Jina")
	if provider == nil {
		t.Fatal("Jina catalog missing")
	}
	found := false
	for _, model := range provider.Models {
		if model.Name == "jina-vlm" && model.ModelTypeMap["chat"] && model.MaxTokens == 32768 {
			found = true
		}
	}
	if !found {
		t.Fatal("Jina chat catalog missing")
	}
	for _, instance := range []string{"one", "two"} {
		t.Run(instance, func(t *testing.T) {
			t.Parallel()
			fixture := registeredModelServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/custom/chat/completions" || r.Header.Get("Authorization") != "Bearer "+instance {
					t.Error("instance binding lost")
				}
				var req struct{ Stream bool }
				if json.NewDecoder(r.Body).Decode(&req) != nil {
					t.Error("invalid JSON")
					return
				}
				if req.Stream {
					fmt.Fprintf(w, "data: "+`{"choices":[{"delta":{"content":%q},"finish_reason":"stop"}],"usage":{"total_tokens":3}}`+"\n\ndata: [DONE]\n\n", instance)
					return
				}
				fmt.Fprintf(w, `{"choices":[{"message":{"content":%q}}]}`, instance)
			}))
			extra, err := EncodeProviderInstanceExtra("deepsearch", fixture.URL+"/custom/")
			if err != nil {
				t.Fatal(err)
			}
			driver, api, err := instanceModelDriver(provider, &entity.TenantModelInstance{Status: "active", APIKey: instance, Extra: extra})
			if err != nil {
				t.Fatal(err)
			}
			name := "jina-vlm"
			answer, err := models.NewChatModel(driver, &name, api).ChatWithMessages(t.Context(), []models.Message{{Role: "user", Content: "q"}}, nil, nil)
			if err != nil || answer == nil || answer.Answer == nil || *answer.Answer != instance {
				t.Fatal(answer, err)
			}
			var stream string
			var usage common.ModelUsage
			err = models.NewChatModel(driver, &name, api).ChatStreamlyWithSender(t.Context(), []models.Message{{Role: "user", Content: "q"}}, nil, &usage, func(answer, _ *string) error {
				if answer != nil {
					stream += *answer
				}
				return nil
			})
			if err != nil || stream != instance+"[DONE]" || usage.TotalTokens != 3 {
				t.Fatal("stream binding", stream, err, usage)
			}
		})
	}
}
