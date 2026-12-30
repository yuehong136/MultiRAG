package models

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"reflect"
	"sync/atomic"
	"testing"
)

// Keep all provider implementations represented by the discovery refactor on
// their configured wire formats while catalog enrichment remains in the service.
func TestCatalogDiscoveryProviderIDsHTTP(t *testing.T) {
	providers := []string{
		"302.AI", "Tongyi-Qianwen", "Astraflow", "Avian", "Azure-OpenAI", "BaiduYiyan", "Cohere", "CometAPI", "DeepInfra", "DeepSeek", "GiteeAI", "Gemini", "GPUStack", "Groq", "HuaweiCloud", "HuggingFace", "Tencent Hunyuan", "Jiekou.AI", "Jina", "LM-Studio", "LocalAI", "LongCat", "Minimax", "Mistral", "ModelScope", "Moonshot", "n1n", "NovitaAI", "NVIDIA", "OpenAI", "OpenRouter", "OrcaRouter", "Perplexity", "PPIO", "Qiniu", "Replicate", "SiliconFlow", "StepFun", "TogetherAI", "TokenHub", "TokenPony", "Upstage", "vllm", "VolcEngine", "xAI", "Xinference", "XunFei Spark", "ZHIPU-AI",
	}
	for _, provider := range providers {
		t.Run(provider, func(t *testing.T) {
			for _, empty := range []bool{false, true} {
				var items []map[string]string
				want := []string{}
				if !empty && provider == "NVIDIA" {
					// Private NIM preserves namespaces and sorts the validated inventory by ID.
					items = []map[string]string{{"id": "namespace/second", "owned_by": "owner"}, {"id": "namespace/first", "owned_by": "owner"}}
					want = []string{"namespace/first", "namespace/second"}
				} else if !empty {
					items = []map[string]string{{"id": "namespace/second@revision", "owned_by": "owner"}, {"id": "namespace/first", "owned_by": "owner"}}
					want = []string{"namespace/second@revision", "namespace/first"}
				} else {
					items = []map[string]string{}
				}
				var payload any = map[string]any{"data": items}
				switch provider {
				case "Avian", "TogetherAI":
					payload = items
				case "Gemini":
					// Google returns resource names, not arbitrary OpenAI-compatible IDs.
					native := make([]map[string]any, 0, len(items))
					for i := range items {
						want[i] = []string{"gemini-second-001", "gemini-first-001"}[i]
						native = append(native, map[string]any{"name": "models/" + want[i], "displayName": "display label", "supportedGenerationMethods": []string{"generateContent"}})
					}
					payload = map[string]any{"models": native}
				case "Cohere", "DeepInfra", "Replicate":
					native := make([]map[string]string, 0, len(items))
					for i, item := range items {
						name := item["id"]
						switch provider {
						case "Cohere":
							native = append(native, map[string]string{"name": name})
						case "DeepInfra":
							native = append(native, map[string]string{"model_name": name})
						case "Replicate":
							name = []string{"second", "first"}[i]
							native = append(native, map[string]string{"owner": "owner", "name": name})
							want[i] = "owner/" + name
						}
					}
					switch provider {
					case "Cohere":
						payload = map[string]any{"models": native}
					case "DeepInfra":
						payload = native
					case "Replicate":
						payload = map[string]any{"results": native}
					}
				}
				var calls atomic.Int32
				server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					calls.Add(1)
					if r.Method != http.MethodGet {
						t.Error("discovery must use GET")
					}
					if provider == "HuggingFace" && r.URL.Path != "/v1/models" {
						t.Errorf("unexpected Hugging Face router endpoint %s", r.URL.Path)
					}
					if err := json.NewEncoder(w).Encode(payload); err != nil {
						t.Error(err)
					}
				}))
				baseURL := server.URL
				if provider == "HuggingFace" {
					// A bare inference endpoint serves /info instead of a router catalog.
					baseURL += "/v1"
				}
				driver, err := NewModelFactory().CreateModelDriver(provider, map[string]string{"default": baseURL}, URLSuffix{Models: "models"})
				if err != nil {
					t.Fatal(err)
				}
				api := &APIConfig{APIKey: stringPtr("fixture")}
				got, err := discoveredModelNames(driver.ListModels(t.Context(), api))
				if err != nil || !reflect.DeepEqual(got, want) {
					t.Fatalf("provider=%s empty=%v: got %#v, %v; want %#v", provider, empty, got, err, want)
				}
				beforeCancel := calls.Load()
				ctx, cancel := context.WithCancel(t.Context())
				cancel()
				if names, err := discoveredModelNames(driver.ListModels(ctx, &APIConfig{APIKey: api.APIKey, Context: ctx})); !errors.Is(err, context.Canceled) || names != nil || calls.Load() != beforeCancel {
					t.Fatal("cancelled discovery published inventory or reached HTTP", names, err)
				}
				if beforeCancel != 1 {
					t.Fatal("discovery made unexpected provider calls", beforeCancel)
				}
				providerResourceRecord(t, map[string]any{"action": "catalog-provider-identity", "provider": provider, "empty": empty, "names": got, "cancelBeforeHTTP": true, "providerCalls": beforeCancel})
			}
		})
	}
}

func TestNVIDIARejectsReservedCatalogSeparator(t *testing.T) {
	var calls atomic.Int32
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.Method != http.MethodGet || r.URL.Path != "/nim/models" {
			t.Errorf("unexpected discovery request: %s %s", r.Method, r.URL.Path)
		}
		if _, err := w.Write([]byte(`{"data":[{"id":"namespace/first"},{"id":"namespace/second@revision"}]}`)); err != nil {
			t.Error(err)
		}
	}))
	driver := NewNVIDIAModel(map[string]string{"default": server.URL + "/nim"}, URLSuffix{Models: "models"})
	rows, err := driver.ListModels(t.Context(), &APIConfig{APIKey: stringPtr("fixture")})
	if err == nil || err.Error() != "invalid compatible model ID" || rows != nil || calls.Load() != 1 {
		t.Fatalf("invalid private NIM inventory: rows=%v err=%v calls=%d", rows, err, calls.Load())
	}
}

func TestCatalogJinaAndQwenRequireCallableIDs(t *testing.T) {
	for _, provider := range []string{"Jina", "Tongyi-Qianwen"} {
		t.Run(provider, func(t *testing.T) {
			for _, tc := range []struct {
				body string
				want string
			}{
				{`{"data":[{"id":"ns/name@rev","name":"display label","owned_by":"owner"}]}`, "ns/name@rev"},
				{`{"output":{"models":[{"model_name":"old"}]}}`, ""},
				{`{"data":[{"name":"not an ID"}]}`, ""},
				{`{"data":[{"id":"valid"},{"id":"  "}]}`, ""},
				{`{"data":[{"id":"x"},{"id":"x"}]}`, ""},
				{`{"error":{"message":"upstream"},"data":[]}`, ""},
			} {
				suffix := "v1/models"
				if provider == "Tongyi-Qianwen" {
					suffix = "compatible-mode/v1/models"
				}
				srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.Method != "GET" || r.URL.Path != "/"+suffix || r.Header.Get("Authorization") != "Bearer model-key" {
						t.Error("unexpected model discovery request", r.Method, r.URL.Path)
					}
					_, _ = w.Write([]byte(tc.body))
				}))
				driver, err := NewModelFactory().CreateModelDriver(provider, map[string]string{"default": srv.URL}, URLSuffix{Models: suffix})
				if err != nil {
					t.Fatal(err)
				}
				key := "model-key"
				rows, err := driver.ListModels(t.Context(), &APIConfig{APIKey: &key})
				if tc.want == "" {
					if err == nil || len(rows) != 0 {
						t.Errorf("malformed list accepted %s", tc.body)
					}
				} else if err != nil || len(rows) != 1 || rows[0].Name != tc.want {
					t.Fatalf("wrong callable ID %v, %v", rows, err)
				}
			}
		})
	}
}
