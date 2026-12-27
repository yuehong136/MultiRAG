package models

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

func TestNVIDIAChatHTTP(t *testing.T) {
	testHostedChatHTTP(t, "NVIDIA", func(t *testing.T, body map[string]any) {
		if !reflect.DeepEqual(body["thinking"], map[string]any{"type": "disabled"}) {
			t.Error("explicit thinking=false lost")
		}
		if body["stream"] == true {
			if body["do_sample"] != false {
				t.Error("stream do_sample=false lost")
			}
		} else if body["do_sample"] != nil {
			t.Error("stream-only option emitted")
		}
	})
}
func TestNVIDIAFailuresHTTP(t *testing.T) { testHostedChatFailures(t, "NVIDIA", true) }
func TestNVIDIACancelHTTP(t *testing.T)   { testHostedCancellation(t, "NVIDIA", true) }

func TestNVIDIADiscoveryOptionalKeyHTTP(t *testing.T) {
	for _, key := range []*string{nil, stringPtr(""), stringPtr("fixture")} {
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method != http.MethodGet || r.URL.Path != "/nim/models" || r.ContentLength > 0 {
				t.Errorf("invalid discovery request: %s %s", r.Method, r.URL.Path)
			}
			want := ""
			if key != nil && *key != "" {
				want = "Bearer " + *key
			}
			if r.Header.Get("Authorization") != want {
				t.Error("incorrect discovery authorization")
			}
			fmt.Fprint(w, `{"data":[{"id":"nvidia/model"}]}`)
		}))
		driver := NewNVIDIAModel(map[string]string{"default": server.URL + "/nim/"}, URLSuffix{Models: "models", Chat: "chat/completions"})
		configs := []*APIConfig{{APIKey: key, Region: stringPtr("")}}
		if key == nil {
			configs = append(configs, nil)
		}
		for _, api := range configs {
			names, err := discoveredModelNames(driver.ListModels(t.Context(), api))
			if err != nil || !reflect.DeepEqual(names, []string{"nvidia/model"}) {
				t.Fatal(names, err)
			}
			if err := driver.CheckConnection(t.Context(), api); err != nil {
				t.Fatal(err)
			}
		}
		if key == nil || *key == "" {
			if _, err := driver.ChatWithMessages(t.Context(), "model", []Message{{Role: "user", Content: "q"}}, configs[0], nil, nil); err == nil {
				t.Fatal("optional discovery key weakened chat authentication")
			}
		}
		server.Close()
	}
	missing := NewNVIDIAModel(nil, URLSuffix{Models: "models"})
	if err := missing.CheckConnection(t.Context(), nil); err == nil {
		t.Fatal("missing URL succeeded")
	}
}

func TestNVIDIAThinkingAndUnsupportedBalance(t *testing.T) {
	history := []Message{{Role: "user", Content: "q"}}
	for _, mode := range []string{"omitted", "enabled", "disabled"} {
		t.Run(mode, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/local/v1/chat/completions" {
					t.Error("wrong custom endpoint")
				}
				fmt.Fprint(w, `{"choices":[{"message":{"content":"<think>reason</think>answer"}}]}`)
			}))
			defer server.Close()
			driver := NewNVIDIAModel(map[string]string{"default": server.URL + "/local/v1/"}, URLSuffix{Chat: "chat/completions"})
			config := &ChatConfig{ModelClass: stringPtr("qwen3")}
			if mode != "omitted" {
				on := mode == "enabled"
				config.Thinking = &on
			}
			for _, stream := range []bool{false, true} {
				body, err := nvidiaChatBody("qwen3", history, config, stream)
				if err != nil {
					t.Fatal(err)
				}
				if mode == "omitted" {
					if body["thinking"] != nil {
						t.Fatal("thinking default changed")
					}
				} else if !reflect.DeepEqual(body["thinking"], map[string]string{"type": mode}) {
					t.Fatal(body)
				}
				if body["temperature"] != nil {
					t.Fatal("unrequested temperature default")
				}
			}
			key := "fixture"
			response, err := driver.ChatWithMessages(t.Context(), "qwen3", history, &APIConfig{APIKey: &key}, config, nil)
			if err != nil || *response.Answer != "answer" || *response.ReasoningContent != "reason" {
				t.Fatal(response, err)
			}
		})
	}
	driver := NewNVIDIAModel(nil, URLSuffix{})
	for _, call := range []func() error{
		func() error { _, e := driver.Balance(t.Context(), nil); return e },
	} {
		if err := call(); err == nil {
			t.Fatal("NVIDIA unsupported method succeeded")
		}
	}
	// Installing NVIDIA must keep the previous OpenAI driver live.
	openai, err := NewModelFactory().CreateModelDriver("OpenAI", nil, URLSuffix{})
	if _, ok := openai.(*OpenAIModel); err != nil || !ok {
		t.Fatal("OpenAI factory was regressed", openai, err)
	}
}

func nvidiaTestCatalogResponse(t *testing.T, value any) *http.Response {
	t.Helper()
	raw, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	return &http.Response{StatusCode: http.StatusOK, Header: make(http.Header), Body: io.NopCloser(bytes.NewReader(raw))}
}

func TestNVIDIAActiveHostedCatalog(t *testing.T) {
	catalog, err := NewProviderManager(filepath.Join("..", "..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	today := time.Now().UTC()
	resource := func(name, cutoff string, paid bool) map[string]any {
		entitlement := "Free Endpoint"
		if paid {
			entitlement = "Paid"
		}
		row := map[string]any{"displayName": name, "labels": []any{map[string]any{"key": "nimType", "values": []string{entitlement}}, map[string]any{"key": "publisher", "unresolvedValues": []string{" Demo_AI "}}}}
		if cutoff != "" {
			row["attributes"] = []any{map[string]any{"key": "DEPRECATION", "value": cutoff}}
		}
		return row
	}
	for _, mode := range []string{"page500", "page501", "missing", "short", "drift", "repeat", "missing-total", "error", "empty", "cancel", "no-key"} {
		t.Run(mode, func(t *testing.T) {
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			model := NewNVIDIAModel(map[string]string{"default": "https://integrate.api.nvidia.com/v1/"}, URLSuffix{Models: "models"})
			pages := 0
			model.httpClient.Transport = lmStudioTransportFunc(func(r *http.Request) (*http.Response, error) {
				if r.Method != "GET" || r.Header.Get("Accept") != "application/json" || mode == "no-key" {
					t.Fatal("unexpected request")
				}
				if r.URL.Host == "integrate.api.nvidia.com" {
					if r.URL.Path != "/v1/models" || r.Header.Get("Authorization") != "Bearer secret" {
						t.Fatal("inventory arguments")
					}
					names := []string{" demo-ai/future ", "demo-ai/future", "demo-ai/current", "demo-ai/due", "demo-ai/old", "demo-ai/bad", "demo-ai/paid", "other/current", ""}
					rows := make([]ModelListItem, len(names))
					for i, name := range names {
						rows[i].ID = name
					}
					return nvidiaTestCatalogResponse(t, ModelList{Models: rows}), nil
				}
				if r.URL.Host != "api.ngc.nvidia.com" || r.URL.Path != "/v2/search/catalog/resources/ENDPOINT" || r.Header.Get("Authorization") != "" || r.Header.Get("Cookie") != "" || r.URL.Query().Get("q") != fmt.Sprintf(`{"page":%d,"pageSize":500}`, pages) || r.URL.Query().Get("group-labels-by-labelset") != "true" {
					t.Fatal("NGC leaked credentials or malformed request")
				}
				pages++
				if pages > 2 {
					t.Fatal("unexpected page")
				}
				switch mode {
				case "missing":
					return nvidiaTestCatalogResponse(t, map[string]any{}), nil
				case "cancel":
					cancel()
					return nil, context.Canceled
				case "error":
					return nil, errors.New("secret private")
				}
				rows := make([]any, 500)
				rows[0] = resource("current", "", false)
				rows[1] = resource("bad", "tomorrow", false)
				rows[2] = resource("paid", "", true)
				rows[3] = resource("old", "01/02/2020", false)
				rows[4] = resource("due", today.Format("01/02/2006"), false)
				future := resource("future", today.AddDate(0, 0, 1).Format("01/02/2006"), false)
				total := 501
				switch mode {
				case "page500":
					rows[499] = future
					total = 500
				case "empty":
					rows = nil
					total = 0
				case "short":
					rows = rows[:4]
				case "repeat":
					total = 1000
				case "drift":
					total = 1001 - pages
				default:
					if pages == 2 {
						rows = []any{future}
					}
				}
				group := map[string]any{"groupValue": "ENDPOINT", "resources": rows, "totalCount": total}
				if mode == "missing-total" {
					delete(group, "totalCount")
				}
				return nvidiaTestCatalogResponse(t, map[string]any{"results": []any{map[string]string{"groupValue": "OTHER"}, group}}), nil
			})
			api := &APIConfig{APIKey: stringPtr("secret"), Catalog: catalog}
			if mode == "no-key" {
				api.APIKey = nil
			}
			names, err := discoveredModelNames(model.ListModels(ctx, api))
			if mode == "page500" || mode == "page501" {
				if err != nil || !reflect.DeepEqual(names, []string{"demo-ai/current", "demo-ai/future"}) || (pages == 1) != (mode == "page500") {
					t.Fatal(names, err, pages)
				}
			} else if err == nil || strings.Contains(err.Error(), "secret") || strings.Contains(err.Error(), "private") || (mode == "cancel" && !errors.Is(err, context.Canceled)) {
				t.Fatal("expected sanitized failure or parent cancellation", err)
			}
			if api.Context != nil {
				t.Fatal("mutated call settings")
			}
		})
	}
}

func TestNVIDIARemotePresetMetadata(t *testing.T) {
	catalog, err := NewProviderManager(filepath.Join("..", "..", "..", "configs", "models"))
	if err != nil {
		t.Fatal(err)
	}
	model := NewNVIDIAModel(map[string]string{"default": "https://nim.invalid/v1"}, URLSuffix{Models: "models"})
	model.httpClient.Transport = lmStudioTransportFunc(func(r *http.Request) (*http.Response, error) {
		if r.URL.Host != "nim.invalid" || r.Header.Get("Authorization") != "" {
			t.Fatal("unexpected network destination")
		}
		return nvidiaTestCatalogResponse(t, ModelList{Models: []ModelListItem{{ID: "private/embed"}, {ID: " meta/llama-3.2-11b-vision-instruct "}, {ID: "private/embed"}, {ID: "nvidia/llama-3.3-nemotron-super-49b-v1.5"}}}), nil
	})
	rows, err := model.ListModels(t.Context(), &APIConfig{Catalog: catalog})
	if err != nil || len(rows) != 3 || !reflect.DeepEqual(rows[0].ModelTypes, []string{"chat", "vision"}) || *rows[0].MaxTokens != 131072 || rows[1].Thinking == nil || !rows[1].Tools.Support || rows[2].Name != "private/embed" || rows[2].ModelTypes[0] != "embedding" {
		t.Fatal(rows, err)
	}
	rows[0].ModelTypes[0] = "mutated"
	fresh, _ := catalog.GetModelByName("NVIDIA", rows[0].Name)
	if fresh.ModelTypes[0] != "chat" {
		t.Fatal("response changed shared metadata")
	}
}

func TestNVIDIADedicatedRetrievalEndpoints(t *testing.T) {
	for name, suffix := range map[string]string{
		"nvidia/embed-qa-4":                             "embeddings",
		"nvidia/llama-3.2-nv-rerankqa-1b-v1":            "llama-3_2-nv-rerankqa-1b-v1/reranking",
		"nvidia/llama-3.2-nemoretriever-500m-rerank-v2": "llama-3_2-nemoretriever-500m-rerank-v2/reranking",
	} {
		for _, hosted := range []bool{true, false} {
			base, want := "https://integrate.api.nvidia.com/v1", "https://ai.api.nvidia.com/v1/retrieval/nvidia/"+suffix
			if !hosted {
				base = "https://private.test/nim/v1"
				want = base + "/ranking"
				if suffix == "embeddings" {
					want = base + "/embeddings"
				}
			}
			d := NewNVIDIAModel(map[string]string{"default": base}, URLSuffix{Embedding: "embeddings", Rerank: "ranking"})
			d.httpClient.Transport = lmStudioTransportFunc(func(r *http.Request) (*http.Response, error) {
				if r.URL.String() != want {
					t.Fatal("endpoint", r.URL)
				}
				return nvidiaTestCatalogResponse(t, map[string]any{"rankings": []any{map[string]any{"index": 0, "logit": 0}}, "data": []any{map[string]any{"index": 0, "embedding": []float64{1, 2}}}}), nil
			})
			api := &APIConfig{APIKey: stringPtr("fixture")}
			var err error
			if suffix == "embeddings" {
				_, err = d.Embed(t.Context(), &name, []string{"q"}, api, nil, nil)
			} else {
				_, err = d.Rerank(t.Context(), &name, "q", []string{"d"}, api, nil, nil)
			}
			if err != nil {
				t.Fatal(err)
			}
		}
	}
}
