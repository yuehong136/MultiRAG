package models

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"testing"
)

func TestHuggingFaceChatHTTP(t *testing.T) {
	testHostedChatHTTP(t, "HuggingFace", func(t *testing.T, body map[string]any) {
		if !reflect.DeepEqual(body["thinking"], map[string]any{"type": "disabled"}) {
			t.Fatal(body)
		}
		if body["stream"] == true && body["do_sample"] != false {
			t.Fatal(body)
		}
	})
}
func TestHuggingFaceFailuresHTTP(t *testing.T) { testHostedChatFailures(t, "HuggingFace", true) }
func TestHuggingFaceCancelHTTP(t *testing.T)   { testHostedCancellation(t, "HuggingFace", true) }
func TestHuggingFaceEmbeddingHTTP(t *testing.T) {
	for _, body := range []string{`[[1,2],[3,4]]`, `[[0,2],[3,0]]`, `[[null,2],[3,4]]`, `[[1,2],[3,4]] {}`, `[]`, `[[1]]`, `[[1,2],[]]`, `[[1,2],[3]]`, `[[1,2],[1e999,2]]`, `{"error":"private"}`} {
		t.Run(body, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/hf-inference/models/org/model" || r.Header.Get("Authorization") != "Bearer fixture" {
					t.Error(r.URL.Path)
				}
				var request map[string]any
				if err := json.NewDecoder(r.Body).Decode(&request); err != nil {
					t.Error(err)
				}
				if !reflect.DeepEqual(request["inputs"], []any{"a", "b"}) {
					t.Error(request)
				}
				fmt.Fprint(w, body)
			}))
			defer server.Close()
			urls := map[string]string{"default": server.URL + "/v1/"}
			driver := NewHuggingFaceModel(urls, URLSuffix{Embedding: "hf-inference/models"})
			urls["default"] = "http://invalid"
			key, name := "fixture", "org/model"
			vectors, err := embeddingVectorsForTest(driver.Embed(t.Context(), &name, []string{"a", "b"}, &APIConfig{APIKey: &key}, nil, nil))
			if (err == nil) != (body == `[[1,2],[3,4]]` || body == `[[0,2],[3,0]]`) {
				t.Fatal(vectors, err)
			}
		})
	}
}
func TestHuggingFaceDiscoveryHTTP(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/models" || r.Method != "GET" {
			t.Error(r.URL)
		}
		fmt.Fprint(w, `{"data":[{"id":"org/m"}]}`)
	}))
	defer server.Close()
	d := NewHuggingFaceModel(map[string]string{"default": server.URL + "/v1"}, URLSuffix{Models: "models"})
	key := "fixture"
	api := &APIConfig{APIKey: &key}
	names, err := discoveredModelNames(d.ListModels(t.Context(), api))
	if err != nil || !reflect.DeepEqual(names, []string{"org/m"}) {
		t.Fatal(names, err)
	}
	if err := d.CheckConnection(t.Context(), api); err != nil {
		t.Fatal(err)
	}
}
func TestHuggingFaceEmbeddingCancelHTTP(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		r.Body.Close()
		cancel()
		<-r.Context().Done()
	}))
	defer server.Close()
	d := NewHuggingFaceModel(map[string]string{"default": server.URL}, URLSuffix{Embedding: "infer"})
	key, name := "fixture", "org/m"
	_, err := embeddingVectorsForTest(d.Embed(ctx, &name, []string{"a"}, &APIConfig{APIKey: &key, Context: ctx}, nil, nil))
	if !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	if v, err := embeddingVectorsForTest(d.Embed(t.Context(), nil, nil, nil, nil, nil)); err != nil || v == nil || len(v) != 0 {
		t.Fatal(v, err)
	}
	for _, api := range []*APIConfig{nil, {}} {
		if _, err := embeddingVectorsForTest(d.Embed(t.Context(), &name, []string{"a"}, api, nil, nil)); err == nil {
			t.Fatal("missing key accepted")
		}
	}
}

func TestHuggingFaceConfiguredSuffixAndRegionHTTP(t *testing.T) {
	var paths []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		paths = append(paths, r.URL.Path)
		switch r.URL.Path {
		case "/tenant/v1/custom-chat":
			var body map[string]any
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				t.Error(err)
			}
			if body["stream"] == true {
				fmt.Fprint(w, "data: {\"choices\":[{\"delta\":{\"content\":\"ok\"}}]}\n\ndata: [DONE]\n\n")
			} else {
				fmt.Fprint(w, `{"choices":[{"message":{"content":"ok"}}]}`)
			}
		case "/tenant/custom-infer/org/m":
			fmt.Fprint(w, `[[0,1]]`)
		default:
			t.Error(r.URL.Path)
			w.WriteHeader(404)
		}
	}))
	defer server.Close()
	driver := NewHuggingFaceModel(map[string]string{"default": "http://unused.invalid", "office": server.URL + "/tenant/v1/"}, URLSuffix{Chat: "custom-chat", Embedding: "custom-infer"})
	api := &APIConfig{APIKey: stringPtr("fixture"), Region: stringPtr("office")}
	messages := []Message{{Role: "user", Content: "q"}}
	response, err := driver.ChatWithMessages(t.Context(), "m", messages, api, nil, nil)
	if err != nil || response == nil || *response.Answer != "ok" {
		t.Fatal(response, err)
	}
	if err := driver.ChatStreamlyWithSender(t.Context(), "m", messages, api, nil, nil, func(c, r *string) error { return nil }); err != nil {
		t.Fatal(err)
	}
	vectors, err := embeddingVectorsForTest(driver.Embed(t.Context(), stringPtr("org/m"), []string{"a"}, api, nil, nil))
	if err != nil || !reflect.DeepEqual(vectors, [][]float64{{0, 1}}) {
		t.Fatal(vectors, err)
	}
	if !reflect.DeepEqual(paths, []string{"/tenant/v1/custom-chat", "/tenant/v1/custom-chat", "/tenant/custom-infer/org/m"}) {
		t.Fatal(paths)
	}
	invalid := &APIConfig{APIKey: stringPtr("fixture"), Region: stringPtr("unknown")}
	if _, err := driver.Embed(t.Context(), stringPtr("org/m"), []string{"a"}, invalid, nil, nil); err == nil {
		t.Fatal("unknown region fell back")
	}
	if len(paths) != 3 || api.Context != nil || driver.httpClient.Transport != hostedModelTransport() {
		t.Fatal("caller/pool changed")
	}
}

func TestHuggingFaceInferenceInfo(t *testing.T) {
	for _, tc := range []struct {
		kind, modelType, limits string
		want                    int
	}{
		{`{"embedding":{"pooling":"cls"}}`, "embedding", `"max_input_length":512,"max_total_tokens":999`, 512},
		{`{"rerank":{}}`, "rerank", `"max_total_tokens":1024`, 1024},
		{`{"reranker":{}}`, "rerank", `"max_input_length":0,"max_total_tokens":2048`, 2048},
		{`"text-embedding"`, "embedding", `"max_total_tokens":null`, 8192},
		{`"text-generation"`, "chat", `"max_input_length":null`, 8192},
	} {
		t.Run(tc.kind, func(t *testing.T) {
			t.Parallel()
			srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != "GET" || r.URL.Path != "/edge/info" || r.Header.Get("Authorization") != "Bearer "+tc.modelType {
					t.Error("wrong TEI instance")
				}
				fmt.Fprintf(w, `{"model_id":"org/example","model_type":%s,%s}`, tc.kind, tc.limits)
			}))
			defer srv.Close()
			model := NewHuggingFaceModel(map[string]string{"default": srv.URL + "/edge/"}, URLSuffix{Models: "models"})
			rows, err := model.ListModels(t.Context(), &APIConfig{APIKey: &tc.modelType})
			if err != nil || len(rows) != 1 || rows[0].Name != "org/example" || !reflect.DeepEqual(rows[0].ModelTypes, []string{tc.modelType}) || rows[0].MaxTokens == nil || *rows[0].MaxTokens != tc.want {
				t.Fatal("invalid /info translation", rows, err)
			}
		})
	}
}

func TestHuggingFaceInfoFailure(t *testing.T) {
	payload := make(chan string, 1)
	srv := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/info" {
			t.Error("redirect escaped")
			return
		}
		raw := <-payload
		if raw == "redirect" {
			http.Redirect(w, r, "/unsafe", 307)
			return
		}
		fmt.Fprint(w, raw)
	}))
	defer srv.Close()
	model := NewHuggingFaceModel(map[string]string{"default": srv.URL}, URLSuffix{Models: "models"})
	for _, raw := range []string{`{}`, `[]`, `{"model_id":"org/model","model_type":{"other":{}}}`, `{"model_id":"a","model_type":"text-generation","max_input_length":-1}`, `{"model_id":"a","model_type":"text-generation","max_total_tokens":false}`, `{"model_id":"a","model_type":"text-generation"} {}`, "redirect"} {
		payload <- raw
		if _, err := model.ListModels(t.Context(), &APIConfig{}); err == nil || len(payload) > 0 {
			t.Fatal("malformed/redirect response accepted or not requested")
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := model.ListModels(ctx, &APIConfig{}); !errors.Is(err, context.Canceled) {
		t.Fatal("cancellation lost", err)
	}
}

// The server may have sent successful headers before cancellation interrupts the body.
func TestHuggingFaceInferenceBodyCancellation(t *testing.T) {
	for _, operation := range []string{"models", "connection", "rerank"} {
		t.Run(operation, func(t *testing.T) {
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			body := &canceledDiscoveryBody{cancel: cancel}
			model := NewHuggingFaceModel(map[string]string{"default": "https://controlled.invalid"}, URLSuffix{})
			model.httpClient.Transport = providerContractTransport(func(r *http.Request) (*http.Response, error) {
				if r.Body != nil {
					r.Body.Close()
				}
				return &http.Response{StatusCode: http.StatusOK, Header: http.Header{}, Body: body}, nil
			})
			api := &APIConfig{APIKey: stringPtr("fixture")}
			var err error
			switch operation {
			case "models":
				var rows []ListModelResponse
				rows, err = model.ListModels(ctx, api)
				if rows != nil {
					t.Fatal("canceled discovery returned models")
				}
			case "connection":
				err = model.CheckConnection(ctx, api)
			case "rerank":
				var result *RerankResponse
				result, err = model.Rerank(ctx, stringPtr("org/model"), "query", []string{"doc"}, api, nil, nil)
				if result != nil {
					t.Fatal("canceled rerank returned scores")
				}
			}
			if !errors.Is(err, context.Canceled) || !body.closed {
				t.Fatalf("err=%v closed=%v", err, body.closed)
			}
		})
	}
}

func TestHuggingFacePrivateRerank(t *testing.T) {
	const valid = `[{"index":0,"score":0},{"index":1,"score":0.8}]`
	for _, body := range []string{valid, `[{"index":0,"score":0}]`, `[{"index":1,"score":1},{"index":1,"score":1}]`, `[{"index":1,"score":1},{"index":0,"score":null}]`, valid + `{}`} {
		t.Run(body, func(t *testing.T) {
			server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/engine/rerank" || r.Header.Get("Authorization") != "Bearer fixture" || r.Method != "POST" {
					t.Error("wrong reranking target")
				}
				var req struct {
					Query string
					Texts []string
				}
				if err := json.NewDecoder(r.Body).Decode(&req); err != nil || req.Query != "q" || !reflect.DeepEqual(req.Texts, []string{"x", "y"}) {
					t.Error("invalid input")
				}
				fmt.Fprint(w, body)
			}))
			defer server.Close()
			d := NewHuggingFaceModel(map[string]string{"default": server.URL + "/engine/"}, URLSuffix{})
			rows, err := d.Rerank(t.Context(), stringPtr("org/test"), "q", []string{"x", "y"}, &APIConfig{APIKey: stringPtr("fixture")}, &RerankConfig{TopN: 1}, nil)
			if body == valid {
				if err != nil || len(rows.Data) != 1 || rows.Data[0].Index != 1 || rows.Data[0].RelevanceScore != 0.8 {
					t.Fatal(rows, err)
				}
			} else if err == nil {
				t.Fatal("incomplete or ambiguous response accepted")
			}
		})
	}
}
