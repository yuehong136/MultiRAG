package models

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
)

func TestXunFeiModelIDSpeechCredentialsAndThinkingHTTP(t *testing.T) {
	for _, name := range []string{sparkModel, "spark-x", "private-chat", "Spark-Private"} {
		t.Run(name, func(t *testing.T) {
			calls := 0
			fixture := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls++
				path := "/v2/chat/completions"
				model := name
				if r.URL.Path != path || r.Header.Get("Authorization") != "Bearer password" {
					t.Error("Spark path/credential", r.URL.Path)
				}
				var body map[string]any
				json.NewDecoder(r.Body).Decode(&body)
				if body["model"] != model || !reflect.DeepEqual(body["thinking"], map[string]any{"type": "disabled"}) {
					t.Error("Spark name/thinking", body)
				}
				if body["stream"] == true {
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprint(w, "data: {\"code\":0,\"choices\":[{\"delta\":{\"content\":\"answer\"}}]}\n\ndata: [DONE]\n\n")
				} else {
					fmt.Fprint(w, `{"code":0,"choices":[{"message":{"content":"answer"}}]}`)
				}
			}))
			defer fixture.Close()
			d := NewXunFeiModel(map[string]string{"default": fixture.URL}, URLSuffix{Chat: "v2/chat/completions"})
			key := `{"spark_api_password":" password ","spark_app_id":"app","spark_api_secret":"secret","spark_api_key":"speech"}`
			api := &APIConfig{APIKey: &key}
			config := &ChatConfig{Thinking: anthropicTestPtr(false)}
			response, err := d.ChatWithMessages(t.Context(), name, []Message{{Role: "user", Content: "q"}}, api, config, nil)
			if err != nil || response == nil || *response.Answer != "answer" {
				t.Fatal(response, err)
			}
			if err := d.ChatStreamlyWithSender(t.Context(), name, []Message{{Role: "user", Content: "q"}}, api, config, nil, func(*string, *string) error { return nil }); err != nil {
				t.Fatal(err)
			}
			if calls != 2 || api.Context != nil || !strings.Contains(*api.APIKey, "spark_app_id") || d.URLSuffix.Chat != "v2/chat/completions" {
				t.Fatal("instance mutated", calls)
			}
		})
	}
}

func TestXunFeiCheckConnectionAndStaticDiscovery(t *testing.T) {
	calls := 0
	fixture := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		var body map[string]any
		json.NewDecoder(r.Body).Decode(&body)
		if r.URL.Path != "/v2/chat/completions" || body["model"] != sparkModel || body["max_completion_tokens"] != float64(1) || body["max_tokens"] != nil || r.Header.Get("Authorization") != "Bearer key" {
			t.Error("authenticated minimal Spark connection", r.URL.Path, body)
		}
		fmt.Fprint(w, `{"choices":[{"message":{"content":"ok"}}]}`)
	}))
	defer fixture.Close()
	d := NewXunFeiModel(map[string]string{"default": fixture.URL}, URLSuffix{Chat: "v2/chat/completions"})
	names, err := discoveredModelNames(d.ListModels(t.Context(), nil))
	if err != nil || !reflect.DeepEqual(names, []string{sparkModel}) || calls != 0 {
		t.Fatal(names, err, calls)
	}
	if err := d.CheckConnection(t.Context(), &APIConfig{APIKey: stringPtr("key")}); err != nil || calls != 1 {
		t.Fatal(err, calls)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if names, err := discoveredModelNames(d.ListModels(ctx, &APIConfig{Context: ctx})); !errors.Is(err, context.Canceled) || names != nil {
		t.Fatal(names, err)
	}
}

func TestXunFeiRejectsInvalidCredentialsAndProviderCode(t *testing.T) {
	d := NewXunFeiModel(map[string]string{"default": "http://unused.invalid"}, URLSuffix{Chat: "chat"})
	calls := 0
	d.httpClient.Transport = lmStudioTransportFunc(func(r *http.Request) (*http.Response, error) { calls++; return nil, errors.New("unexpected request") })
	for _, key := range []string{"", " ", "{bad", `{}`, `{"spark_api_password":null}`, `{"spark_api_password":42}`, `{"spark_api_password":" "}`, `{"spark_api_password":"retired"}`, `["old"]`} {
		api := &APIConfig{APIKey: &key}
		if response, err := d.ChatWithMessages(t.Context(), "spark-x", []Message{{Role: "user", Content: "q"}}, api, nil, nil); err == nil || response != nil || strings.Contains(err.Error(), key) && key != "" && key != " " {
			t.Fatal(response, err)
		}
		if err := d.CheckConnection(t.Context(), api); err == nil {
			t.Fatal("invalid key accepted")
		}
	}
	if calls != 0 {
		t.Fatal("bad credentials reached provider")
	}
	for _, code := range []string{`null`, `1`, `"0"`, `0.5`} {
		fixture := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			var body map[string]any
			json.NewDecoder(r.Body).Decode(&body)
			if body["stream"] == true {
				fmt.Fprintf(w, "data: {\"code\":%s,\"choices\":[{\"delta\":{\"content\":\"invalid\"}}]}\n\ndata: [DONE]\n\n", code)
			} else {
				fmt.Fprintf(w, `{"code":%s,"choices":[{"message":{"content":"invalid"}}]}`, code)
			}
		}))
		d := NewXunFeiModel(map[string]string{"default": fixture.URL}, URLSuffix{Chat: "chat"})
		api := &APIConfig{APIKey: stringPtr("key")}
		if result, err := d.ChatWithMessages(t.Context(), "spark-x", []Message{{Role: "user", Content: "q"}}, api, nil, nil); err == nil || result != nil {
			t.Fatal(result, err)
		}
		done := 0
		if err := d.ChatStreamlyWithSender(t.Context(), "spark-x", []Message{{Role: "user", Content: "q"}}, api, nil, nil, func(c, r *string) error {
			if c != nil && *c == "[DONE]" {
				done++
			}
			return nil
		}); err == nil || done != 0 {
			t.Fatal(err, done)
		}
		fixture.Close()
	}
	if _, err := d.Embed(t.Context(), nil, nil, nil, nil, nil); err == nil {
		t.Fatal("unsupported embedding")
	}
	if _, err := d.Balance(t.Context(), nil); err == nil {
		t.Fatal("unsupported balance")
	}
	if _, ok := any(d).(TTSDriver); ok {
		t.Fatal("invented TTS")
	}
}

func TestXunFeiCatalogDiscoveryAndSelectedVerification(t *testing.T) {
	calls := 0
	fixture := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		var body map[string]any
		if json.NewDecoder(r.Body).Decode(&body) != nil || body["model"] != "custom-account" || body["max_tokens"] != float64(1) || r.Header.Get("Authorization") != "Bearer custom-only" {
			t.Error("verification ignored selected instance")
		}
		fmt.Fprint(w, `{"choices":[{"message":{"content":"ok"}}]}`)
	}))
	defer fixture.Close()
	d := NewXunFeiModel(map[string]string{"default": fixture.URL}, URLSuffix{Chat: "chat/completions"})
	catalog := &ProviderManager{Providers: []Provider{{Name: d.Name(), Models: []*Model{{Name: "custom-account", MaxTokens: 8192}, {Name: "other"}}}}}
	api := &APIConfig{Catalog: catalog, ModelName: "custom-account", APIKey: stringPtr("custom-only")}
	names, err := discoveredModelNames(d.ListModels(t.Context(), api))
	if err != nil || !reflect.DeepEqual(names, []string{"custom-account", "other"}) || calls != 0 {
		t.Fatal(names, err, calls)
	}
	if err := d.CheckConnection(t.Context(), api); err != nil || calls != 1 {
		t.Fatal(err, calls)
	}
	for _, retired := range []string{"Spark-Max", "Spark-Lite", "Spark-Pro", "Spark-Max-32K", "Spark-Pro-128K", "Spark-4.0-Ultra"} {
		if _, err := d.ChatWithMessages(t.Context(), retired, []Message{{Role: "user", Content: "hello"}}, api, nil, nil); err == nil || calls != 1 {
			t.Fatal("old alias should require an updated binding")
		}
	}
	official := NewXunFeiModel(map[string]string{"default": sparkMaaS}, URLSuffix{Chat: "v2/chat/completions"})
	official.httpClient.Transport = lmStudioTransportFunc(func(r *http.Request) (*http.Response, error) { calls++; return nil, errors.New("unexpected request") })
	api.ModelName = "spark-x"
	if err := official.CheckConnection(t.Context(), api); err == nil || calls != 1 {
		t.Fatal("unbound X2 credential sent to another domain")
	}
}

func TestXunFeiGatewayDiscoveryUsesTheCurrentSparkCredential(t *testing.T) {
	received := make(chan string, 3)
	server := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet || r.URL.Path != "/v2/models" || r.Header.Get("api-key") != "" {
			t.Error("wrong request")
		}
		received <- r.Header.Get("Authorization")
		fmt.Fprint(w, `{"data":[{"id":"custom"}]}`)
	}))
	d := NewXunFeiModel(map[string]string{"default": server.URL}, URLSuffix{Models: "v2/models"})
	for _, item := range []struct{ stored, header string }{
		{`{"spark_app_id":"a","spark_api_key":"k","spark_api_secret":"s","spark_api_password":"p"}`, "Bearer p"},
		{"new", "Bearer new"},
	} {
		cfg := &APIConfig{APIKey: &item.stored}
		rows, err := d.ListModels(t.Context(), cfg)
		if err != nil || len(rows) != 1 || rows[0].Name != "custom" || len(received) != 1 || <-received != item.header {
			t.Fatal("wrong discovery or credential", err)
		}
	}
	bad := `{"spark_api_password":"partial"}`
	if _, err := d.ListModels(t.Context(), &APIConfig{APIKey: &bad}); err == nil || len(received) != 0 {
		t.Fatal("invalid credential used")
	}
}
