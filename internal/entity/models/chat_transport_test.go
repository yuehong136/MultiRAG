package models

import (
	"fmt"
	"net"
	"net/http"
	"net/url"
	"testing"
	"time"

	"multirag/internal/utility"
)

func TestSharedChatTransportUsesExplicitRoundTripper(t *testing.T) {
	originalDefault, originalShared := http.DefaultTransport, utility.GetSSRFHTTPClient().Transport
	defer func() {
		http.DefaultTransport = originalDefault
		utility.GetSSRFHTTPClient().Transport = originalShared
	}()
	fixture := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/embeddings" || r.Header.Get("X-Transport-Witness") != "custom" || r.Header.Get("Authorization") != "Bearer fixture" {
			t.Error("custom routing/auth contract lost", r.URL.Path)
		}
		fmt.Fprint(w, `{"data":[{"index":0,"embedding":[0,1]}]}`)
	}))
	address := fixture.Listener.Addr().String()
	t.Cleanup(func() {
		fixture.Close()
		connection, err := net.DialTimeout("tcp", address, 100*time.Millisecond)
		if err == nil {
			connection.Close()
			t.Error("custom transport fixture listener remains")
		}
	})
	endpoint, _ := url.Parse(fixture.URL)
	underlying := &http.Transport{}
	defer underlying.CloseIdleConnections()
	calls := 0
	http.DefaultTransport = lmStudioTransportFunc(func(request *http.Request) (*http.Response, error) {
		calls++
		forward := request.Clone(request.Context())
		forward.URL.Scheme, forward.URL.Host = endpoint.Scheme, endpoint.Host
		forward.Header.Set("X-Transport-Witness", "custom")
		return underlying.RoundTrip(forward)
	})
	utility.GetSSRFHTTPClient().Transport = http.DefaultTransport
	driver := NewNovitaModel(map[string]string{"default": "http://routing.invalid"}, URLSuffix{Embedding: "embeddings"})
	data, err := driver.Embed(t.Context(), stringPtr("model"), []string{"q"}, &APIConfig{APIKey: stringPtr("fixture")}, &EmbeddingConfig{Dimension: 2}, nil)
	if err != nil || len(data) != 1 || len(data[0].Embedding) != 2 || calls != 1 {
		t.Fatal("actual provider request bypassed custom transport", data, err, calls)
	}
	t.Log("actual authenticated Novita request forwarded through caller routing to", fixture.URL)
}

func TestLongCatConstructorCustomDefaultTransport(t *testing.T) {
	original := http.DefaultTransport
	defer func() { http.DefaultTransport = original }()
	for _, transport := range []http.RoundTripper{customProviderTransport{}, nil, (*http.Transport)(nil)} {
		http.DefaultTransport = transport
		urls := map[string]string{"default": "http://controlled.invalid"}
		longcat := NewLongCatModel(urls, URLSuffix{Chat: "chat"})
		voyage := NewVoyageModel(urls, URLSuffix{Embedding: "embed"})
		urls["default"] = "http://changed.invalid"
		if longcat.httpClient.Transport != utility.GetSSRFHTTPClient().Transport || voyage.httpClient.Transport != hostedModelTransport() || longcat.BaseURL["default"] != "http://controlled.invalid" || voyage.BaseURL["default"] != "http://controlled.invalid" {
			t.Fatal("shared pool or instance isolation lost")
		}

	}
}

func TestLongCatCustomTransportRequestsAndIsolation(t *testing.T) {
	originalDefault, originalShared := http.DefaultTransport, utility.GetSSRFHTTPClient().Transport
	defer func() {
		http.DefaultTransport = originalDefault
		utility.GetSSRFHTTPClient().Transport = originalShared
	}()
	fixture := providerTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Transport-Witness") != "custom" || r.Header.Get("Authorization") != "Bearer key" {
			t.Error("routing/auth lost")
		}
		fmt.Fprint(w, `{"choices":[{"message":{"content":"answer"}}]}`)
	}))
	endpoint, _ := url.Parse(fixture.URL)
	underlying := &http.Transport{}
	defer underlying.CloseIdleConnections()
	calls := 0
	http.DefaultTransport = lmStudioTransportFunc(func(r *http.Request) (*http.Response, error) {
		calls++
		forward := r.Clone(r.Context())
		forward.URL.Scheme, forward.URL.Host = endpoint.Scheme, endpoint.Host
		forward.Header.Set("X-Transport-Witness", "custom")
		return underlying.RoundTrip(forward)
	})
	utility.GetSSRFHTTPClient().Transport = http.DefaultTransport
	urls := map[string]string{"default": "http://routing.invalid"}
	first := NewLongCatModel(urls, URLSuffix{Chat: "chat"})
	second := NewLongCatModel(urls, URLSuffix{Chat: "chat"})
	urls["default"] = "http://changed.invalid"
	if first.httpClient == second.httpClient {
		t.Fatal("clients/pool isolation")
	}
	for _, m := range []*LongCatModel{first, second} {
		if _, err := m.ChatWithMessages(t.Context(), "model", []Message{{Role: "user", Content: "q"}}, &APIConfig{APIKey: stringPtr("key")}, nil, nil); err != nil {
			t.Fatal(err)
		}
	}
	if calls != 2 {
		t.Fatal("custom transport bypassed", calls)
	}
}
