package service

import (
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"multirag/internal/entity"
	"multirag/internal/entity/models"
)

// Load the real catalogs, resolve two independent service instances, and run
// the bound chat/vector consumers against authenticated HTTP provider fixtures.
func TestAddedProviderCatalogBoundConsumersHTTP(t *testing.T) {
	manager, err := models.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	for _, providerName := range []string{"Cohere", "Fish Audio", "StepFun", "BaiChuan", "Upstage"} {
		provider := manager.FindProvider(providerName)
		if provider == nil {
			t.Fatal("missing catalog", providerName)
		}
		originalURL := provider.URL["default"]
		for _, instance := range []string{"one", "two"} {
			t.Run(providerName+"/"+instance, func(t *testing.T) {
				t.Parallel()
				var calls atomic.Int32
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					calls.Add(1)
					if r.Header.Get("Authorization") != "Bearer "+instance {
						t.Error("credentials crossed instances")
					}
					if !strings.HasPrefix(r.URL.Path, "/instance/") {
						t.Error("instance URL ignored", r.URL.Path)
					}
					path := strings.TrimPrefix(r.URL.Path, "/instance/")
					var body map[string]any
					if r.Method == http.MethodPost {
						if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
							t.Error(err)
						}
					}
					switch path {
					case "v2/chat", "chat/completions":
						if body["stream"] == true {
							if providerName == "Cohere" {
								fmt.Fprint(w, "data: {\"type\":\"content-delta\",\"delta\":{\"message\":{\"content\":{\"text\":\"answer\"}}}}\n\ndata: {\"type\":\"message-end\"}\n\n")
							} else {
								fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"content\":\"answer\"}}]}\n\ndata: [DONE]\n\n")
							}
						} else if providerName == "Cohere" {
							fmt.Fprint(w, `{"message":{"content":[{"type":"text","text":"answer"}]}}`)
						} else {
							fmt.Fprint(w, `{"choices":[{"message":{"content":"answer"}}]}`)
						}
					case "v2/embed":
						if body["input_type"] != "search_query" || body["output_dimension"] != float64(2) {
							t.Error("Cohere config lost", body)
						}
						fmt.Fprint(w, `{"embeddings":{"float":[[0,1],[1,0]]}}`)
					case "embeddings":
						if body["dimensions"] != float64(2) {
							t.Error("dimension lost", body)
						}
						if providerName == "Upstage" && body["model"] != "solar-embedding-1-large-query" {
							t.Error("query model not selected", body)
						}
						fmt.Fprint(w, `{"data":[{"index":1,"embedding":[1,0]},{"index":0,"embedding":[0,1]}]}`)
					case "v2/rerank":
						fmt.Fprint(w, `{"results":[{"index":1,"relevance_score":0.8},{"index":0,"relevance_score":0}]}`)
					case "v1/models":
						fmt.Fprint(w, `{"models":[{"name":"command-model"}]}`)
					case "models":
						fmt.Fprint(w, `{"data":[{"id":"chat-model"}]}`)
					case "model":
						fmt.Fprint(w, `{"items":[{"_id":"voice-id","title":"  Voice "},{},{"_id":" fallback-id ","title":" "}]}`)
					case "wallet/self/api-credit":
						fmt.Fprint(w, `{"credit":0}`)
					default:
						t.Error("unexpected endpoint", path)
						http.NotFound(w, r)
					}
				}))
				address := server.Listener.Addr().String()
				t.Logf("resource-open httptest %s", address)
				t.Cleanup(func() {
					server.Close()
					connection, err := net.DialTimeout("tcp", address, 100*time.Millisecond)
					if err == nil {
						connection.Close()
						t.Errorf("listener remains %s", address)
					}
					t.Logf("resource-closed-readback httptest %s", address)
				})
				region := "office"
				if providerName == "StepFun" {
					region = "china"
					if instance == "two" {
						region = "plan"
					}
					invalid, err := EncodeProviderInstanceExtra("office", server.URL+"/instance/")
					if err != nil {
						t.Fatal(err)
					}
					if driver, _, err := instanceModelDriver(provider, &entity.TenantModelInstance{Status: "active", APIKey: instance, Extra: invalid}); err == nil || driver != nil || calls.Load() != 0 {
						t.Fatal("invalid StepFun region reached a bound driver")
					}
				}
				extra, err := EncodeProviderInstanceExtra(region, server.URL+"/instance/")
				if err != nil {
					t.Fatal(err)
				}
				driver, api, err := instanceModelDriver(provider, &entity.TenantModelInstance{Status: "active", APIKey: instance, Extra: extra})
				if err != nil {
					t.Fatal(err)
				}
				wantName := providerName
				if providerName == "Upstage" || providerName == "StepFun" {
					wantName = strings.ToLower(providerName)
				}
				if driver.Name() != wantName {
					t.Fatal("factory fell back", driver.Name())
				}
				if providerName == "Fish Audio" {
					names, err := driver.ListModels(t.Context(), api)
					if err != nil || (len(names) != 2 || names[0].Name != "Voice" || names[1].Name != "fallback-id") {
						t.Fatal(names, err)
					}
					balance, err := driver.Balance(t.Context(), api)
					if err != nil || balance["credit"] != float64(0) {
						t.Fatal(balance, err)
					}
					if err := driver.CheckConnection(t.Context(), api); err != nil {
						t.Fatal(err)
					}
					name := "voice-id"
					chat := models.NewChatModel(driver, &name, api)
					if response, err := chat.ChatWithMessages(t.Context(), []models.Message{{Role: "user", Content: "q"}}, nil, nil); err == nil || response != nil {
						t.Fatal("unsupported FishAudio chat succeeded")
					}
					if calls.Load() != 3 {
						t.Fatal("unexpected network call", calls.Load())
					}
				} else {
					name := "chat-model"
					chat := models.NewChatModel(driver, &name, api)
					messages := []models.Message{{Role: "user", Content: "q"}}
					if response, err := chat.ChatWithMessages(t.Context(), messages, nil, nil); err != nil || response == nil || *response.Answer != "answer" {
						t.Fatal(response, err)
					}
					var output []string
					if err := chat.ChatStreamlyWithSender(t.Context(), messages, nil, nil, func(answer, reasoning *string) error {
						if answer != nil {
							output = append(output, *answer)
						}
						return nil
					}); err != nil || !reflect.DeepEqual(output, []string{"answer", "[DONE]"}) {
						t.Fatal(output, err)
					}
					if providerName != "StepFun" {
						embeddingName := "solar-embedding-1-large-passage"
						bound := models.NewEmbeddingModel(driver, &embeddingName, api)
						bound.EmbeddingConfig = &models.EmbeddingConfig{Query: true, Dimension: 2}
						data, err := bound.Embed(t.Context(), []string{"a", "b"})
						vectors, decodeErr := models.EmbeddingVectors(data, 2)
						if err != nil || decodeErr != nil || !reflect.DeepEqual(vectors, [][]float64{{0, 1}, {1, 0}}) {
							t.Fatal(data, err, decodeErr)
						}
					}
					if providerName == "Cohere" {
						name := "rerank-model"
						scores, err := models.NewRerankModel(driver, &name, api).Rerank(t.Context(), "q", []string{"a", "b"})
						if err != nil || !reflect.DeepEqual(scores, []float64{0, 0.8}) {
							t.Fatal(scores, err)
						}
					}
					if providerName == "BaiChuan" {
						if names, err := driver.ListModels(t.Context(), api); err == nil || names != nil {
							t.Fatal("unsupported discovery succeeded")
						}
						if err := driver.CheckConnection(t.Context(), api); err == nil {
							t.Fatal("unsupported connection succeeded")
						}
						if calls.Load() != 3 {
							t.Fatal(calls.Load())
						}
					} else {
						if err := driver.CheckConnection(t.Context(), api); err != nil {
							t.Fatal(err)
						}
					}
				}
				if provider.URL["default"] != originalURL || api.Context != nil || *api.APIKey != instance {
					t.Fatal("shared provider or caller configuration mutated")
				}
				t.Logf("%s/%s: %d authenticated real HTTP requests through catalog -> instanceModelDriver -> bound consumers", providerName, instance, calls.Load())
			})
		}
	}
}

func TestStepFunRegionalCatalogAndKeyBoundary(t *testing.T) {
	manager, err := models.NewProviderManager(filepath.Join("..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	provider := manager.FindProvider("StepFun")
	if provider == nil || !reflect.DeepEqual(provider.URL, map[string]string{"default": "https://api.stepfun.ai/v1", "china": "https://api.stepfun.com/v1", "plan": "https://api.stepfun.com/step_plan/v1"}) {
		t.Fatal("missing StepFun regional endpoints")
	}
	for region, url := range provider.URL {
		for other, endpoint := range provider.URL {
			if validRegionalEndpoint(provider, &providerInstanceExtra{Region: region, BaseURL: endpoint + "/"}) != (region == other) {
				t.Fatal("incorrect regional override", region, other)
			}
		}
		for _, base := range []string{"", url, "https://private.invalid/v1"} {
			e := providerInstanceExtra{Region: region, BaseURL: base}
			want := base
			if want == "" {
				want = url
			}
			if got, err := e.endpoint(provider); err != nil || got != want || !validRegionalEndpoint(provider, &e) {
				t.Fatal("StepFun endpoint resolution", region, got, err)
			}
		}
	}
	extra, err := EncodeProviderInstanceExtra("default", "")
	if err != nil {
		t.Fatal(err)
	}
	for _, base := range []string{"https://api.stepfun.com/step_plan/v10", "http://api.stepfun.com/step_plan/v1", "https://api.stepfun.com:8443/step_plan/v1", "https://API.STEPFUN.COM/v1", "https://api.stepfun.com./v1", "https://api.stepfun.com/step_plan/v1?key=bad"} {
		if validRegionalEndpoint(provider, &providerInstanceExtra{Region: "plan", BaseURL: base}) {
			t.Fatal("invalid Step Plan endpoint accepted", base)
		}
	}
	original := entity.TenantModelInstance{Status: "active", APIKey: "first", Extra: extra}
	for _, edit := range []InstanceChange{{Region: new("china")}, {Region: new("plan")}, {BaseURL: new("https://private.invalid/v1")}} {
		row := original
		if err := edit.apply(&row, "StepFun", false); err == nil {
			t.Fatal("reused previous credential")
		}
		edit.Key = new("next")
		if err := edit.apply(&row, "StepFun", false); err != nil || row.APIKey != "next" {
			t.Fatal("rotation rejected")
		}
	}
}
