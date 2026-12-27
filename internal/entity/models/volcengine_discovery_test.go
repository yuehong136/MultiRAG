package models

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"
)

func TestVolcEngineDiscoveryInventory(t *testing.T) {
	for _, test := range []struct {
		name, body string
		status     int
		want       []string
		wantErr    bool
	}{
		{name: "ordered IDs", body: `{"data":[{"id":"doubao-b","owned_by":"bytedance"},{"id":"doubao-a"}]}`, want: []string{"doubao-b", "doubao-a"}},
		{name: "empty inventory", body: `{"data":[]}`, want: []string{}},
		{name: "missing data", body: `{}`, wantErr: true},
		{name: "null data", body: `{"data":null}`, wantErr: true},
		{name: "wrong envelope", body: `{"Models":[{"id":"doubao"}]}`, wantErr: true},
		{name: "missing ID", body: `{"data":[{}]}`, wantErr: true},
		{name: "blank ID", body: `{"data":[{"id":" "}]}`, wantErr: true},
		{name: "padded ID", body: `{"data":[{"id":" doubao"}]}`, wantErr: true},
		{name: "duplicate ID", body: `{"data":[{"id":"doubao"},{"id":"doubao"}]}`, wantErr: true},
		{name: "invalid ID type", body: `{"data":[{"id":1}]}`, wantErr: true},
		{name: "business error", body: `{"data":[],"error":{"message":"private provider failure"}}`, wantErr: true},
		{name: "malformed JSON", body: `{"data":`, wantErr: true},
		{name: "trailing JSON", body: `{"data":[]} {}`, wantErr: true},
		{name: "HTTP failure", body: `private provider failure`, status: http.StatusUnauthorized, wantErr: true},
	} {
		t.Run(test.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodGet || r.URL.Path != "/api/v3/models" || r.Header.Get("Authorization") != "Bearer key" {
					t.Errorf("unexpected discovery request: %s %s", r.Method, r.URL.Path)
				}
				if test.status != 0 {
					w.WriteHeader(test.status)
				}
				fmt.Fprint(w, test.body)
			}))
			defer server.Close()
			driver := NewVolcEngine(map[string]string{"default": server.URL + "/api/v3/"}, URLSuffix{Models: "models"})
			key := `{"ark_api_key":"key","endpoint_id":"ep"}`
			names, err := discoveredModelNames(driver.ListModels(t.Context(), &APIConfig{APIKey: &key}))
			if (err != nil) != test.wantErr || !reflect.DeepEqual(names, test.want) {
				t.Fatalf("ListModels() = %v, %v; want %v, error=%v", names, err, test.want, test.wantErr)
			}
			if err != nil && strings.Contains(err.Error(), "private provider failure") {
				t.Fatal("provider body leaked through discovery error")
			}
		})
	}
}

func TestVolcEngineDiscoveryEndpointValidation(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.URL.Path != "/api/v3/models" {
			t.Errorf("path = %q", r.URL.Path)
		}
		fmt.Fprint(w, `{"data":[]}`)
	}))
	defer server.Close()
	key, empty, unknown := "key", "", "unknown"
	for _, region := range []*string{nil, &empty} {
		driver := NewVolcEngine(map[string]string{"default": server.URL + "/api/v3/"}, URLSuffix{Models: " /models/ "})
		if _, err := discoveredModelNames(driver.ListModels(t.Context(), &APIConfig{APIKey: &key, Region: region})); err != nil {
			t.Fatal(err)
		}
	}
	before := calls.Load()
	for _, test := range []struct {
		name   string
		urls   map[string]string
		suffix string
		config *APIConfig
	}{
		{"nil config", map[string]string{"default": server.URL}, "models", nil},
		{"missing key", map[string]string{"default": server.URL}, "models", &APIConfig{}},
		{"unknown region", map[string]string{"default": server.URL}, "models", &APIConfig{APIKey: &key, Region: &unknown}},
		{"missing default", nil, "models", &APIConfig{APIKey: &key}},
		{"missing suffix", map[string]string{"default": server.URL}, "", &APIConfig{APIKey: &key}},
		{"blank suffix", map[string]string{"default": server.URL}, " / ", &APIConfig{APIKey: &key}},
	} {
		t.Run(test.name, func(t *testing.T) {
			driver := NewVolcEngine(test.urls, URLSuffix{Models: test.suffix})
			if names, err := discoveredModelNames(driver.ListModels(t.Context(), test.config)); err == nil || names != nil {
				t.Fatalf("ListModels() = %v, %v", names, err)
			}
		})
	}
	if calls.Load() != before {
		t.Fatal("invalid configuration reached HTTP")
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	driver := NewVolcEngine(map[string]string{"default": server.URL}, URLSuffix{Models: "models"})
	if _, err := discoveredModelNames(driver.ListModels(ctx, &APIConfig{APIKey: &key, Context: ctx})); !errors.Is(err, context.Canceled) {
		t.Fatalf("cancellation error = %v", err)
	}
}

func TestVolcEngineLiveModelTypesAndCatalog(t *testing.T) {
	const body = `{"total":10,"has_more":false,"data":[
		{"id":"retired","status":"Shutdown"},
		{"id":"vision","owned_by":"vendor","status":"Retiring","modalities":{"input_modalities":["image","image","audio"],"output_modalities":["text","text","audio"]},"features":{"tools":{"function_calling":true}}},
		{"id":"embed","domain":"Embedding","modalities":{"output_modalities":["text"]}},
		{"id":"task","task_type":["ImageEmbedding","TextEmbedding"],"modalities":{"output_modalities":["audio","text"]}},
		{"id":"output","modalities":{"output_modalities":["embedding"]}},
		{"id":"both","modalities":{"output_modalities":["text","embeddings","embedding"]}},
		{"id":"registered"},
		{"id":"voice","modalities":{"output_modalities":["audio"]}},
		{"id":"image","domain":"ImageGeneration","modalities":{"output_modalities":["image"]}},
		{"id":"video","domain":"VideoGeneration","modalities":{"output_modalities":["audio","video"]}}
	]}`
	peer := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { fmt.Fprint(w, body) }))
	vision := &Model{Name: "vision", ModelTypes: []string{"chat"}, Thinking: &ModelThinking{DefaultValue: true}, Tools: &ModelTools{Support: false}, MaxTokens: 4096}
	dim := 128
	embed := &Model{Name: "registered", ModelTypes: []string{"embedding"}, MaxDimension: &dim, Dimensions: []int{64, 128}}
	api := &APIConfig{APIKey: stringPtr("key"), Catalog: &ProviderManager{modelIndex: map[string]*Model{"vision": vision, "registered": embed}}}
	d := NewVolcEngine(map[string]string{"default": peer.URL}, URLSuffix{Models: "models"})
	got, err := d.ListModels(t.Context(), api)
	names := []string{"vision", "embed", "task", "output", "both", "registered", "voice"}
	types := [][]string{{"chat", "tts", "image2text", "speech2text"}, {"embedding"}, {"embedding"}, {"embedding"}, {"chat", "embedding"}, {"embedding"}, {"tts"}}
	if err != nil || len(got) != len(names) {
		t.Fatal(got, err)
	}
	for i, row := range got {
		if row.Name != names[i] || !reflect.DeepEqual(row.ModelTypes, types[i]) {
			t.Fatal(i, row)
		}
	}
	if got[0].MaxTokens == nil || *got[0].MaxTokens != 4096 || got[0].Thinking == nil || !got[0].Thinking.DefaultValue || got[0].Tools == nil || got[0].Tools.Support {
		t.Fatal("static model declarations lost", got[0])
	}
	if got[5].MaxDimension == nil || *got[5].MaxDimension != 128 || !reflect.DeepEqual(got[5].Dimensions, []int{64, 128}) || len(vision.ModelTypes) != 1 {
		t.Fatal("catalog metadata mutated or lost")
	}
}

func TestVolcEngineInventoryCompleteness(t *testing.T) {
	for _, raw := range []string{
		`{"data":[{"id":"x"}],"has_more":true}`, `{"data":[],"total":1}`, `{"data":[],"next":"cursor"}`, `{"data":[],"next_page":2}`,
		`{"data":[{"id":"x","task_type":"TextEmbedding"}]}`, `{"data":[{"id":"x","task_type":null}]}`, `{"data":[{"id":"x","task_type":["TextEmbedding",null]}]}`,
		`{"data":[{"id":"x","status":false}]}`, `{"data":[{"id":"x","modalities":[]}]}`, `{"data":[{"id":"x","status":"Shutdown"},{"id":"x"}]}`,
		`{"data":[{"id":"x","modalities":{"output_modalities":null}}]}`, `{"data":[{"id":"x","id":"secret"}]}`, `{"data":[],"code":500}`,
	} {
		peer := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { fmt.Fprint(w, raw) }))
		d := NewVolcEngine(map[string]string{"default": peer.URL}, URLSuffix{Models: "models"})
		if got, err := d.ListModels(t.Context(), &APIConfig{APIKey: stringPtr("key")}); err == nil || got != nil || strings.Contains(err.Error(), "secret") {
			t.Fatalf("bad inventory %s produced %v %v", raw, got, err)
		}
	}
}
