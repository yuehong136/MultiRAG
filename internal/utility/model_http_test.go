package utility

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestSharedChatTransportClonesStandardPool(t *testing.T) {
	original := http.DefaultTransport
	defer func() { http.DefaultTransport = original }()
	standard := &http.Transport{MaxIdleConns: 1, ResponseHeaderTimeout: time.Second}
	http.DefaultTransport = standard
	cloned := newModelPool(false)
	defer cloned.CloseIdleConnections()
	provider := newModelPool(true)
	defer provider.CloseIdleConnections()
	if provider == standard || provider.MaxIdleConns != 100 || provider.MaxIdleConnsPerHost != 10 || provider.ResponseHeaderTimeout != 2*time.Minute {
		t.Fatal("provider pool clone contract lost")
	}
	if cloned == standard || standard.MaxIdleConns != 1 || standard.ResponseHeaderTimeout != time.Second || cloned.MaxIdleConns != 100 || cloned.MaxIdleConnsPerHost != 10 || cloned.ResponseHeaderTimeout != 2*time.Minute {
		t.Fatal("pool cloning/mutation contract lost")
	}
}

func TestModelTransportsAllowSlowHandshakeAndPreserveOverrides(t *testing.T) {
	original := http.DefaultTransport
	defer func() { http.DefaultTransport = original }()
	for _, tc := range []struct{ initial, want time.Duration }{{0, 30}, {10, 30}, {7, 7}, {45, 45}} {
		standard := &http.Transport{TLSHandshakeTimeout: tc.initial * time.Second}
		http.DefaultTransport = standard
		for _, pool := range []*http.Transport{newModelPool(true), newModelPool(false)} {
			pool.CloseIdleConnections()
			if pool.TLSHandshakeTimeout != tc.want*time.Second || standard.TLSHandshakeTimeout != tc.initial*time.Second || pool.ResponseHeaderTimeout != 2*time.Minute {
				t.Fatal("wrong model transport timeout", tc, pool.TLSHandshakeTimeout)
			}
		}
	}
}

type modelRoundTripper func(*http.Request) (*http.Response, error)

func (f modelRoundTripper) RoundTrip(req *http.Request) (*http.Response, error) { return f(req) }

func TestModelTransportPolicyBeforeSend(t *testing.T) {
	for _, address := range []string{"https://model.example:8443/chat", "http://localhost:1234", "https://[::1]"} {
		if err := AssertURLSchemeSafe(address); err != nil {
			t.Errorf("valid service URL: %v", err)
		}
	}
	for _, address := range []string{"", "://", "ftp://service", "https:///chat", "https://user@service", "http://service:88888", "https://service#fragment"} {
		if err := AssertURLSchemeSafe(address); err == nil {
			t.Errorf("unexpected service URL: %q", address)
		}
	}
	for _, address := range []string{"127.0.0.1:443", "[::1]:443", "localhost:443", "invalid"} {
		if err := ssrfDialControl("tcp", address, nil); !errors.Is(err, errModelEndpoint) {
			t.Fatal("invalid model dial", address, err)
		}
	}
	if err := ssrfDialControl("tcp", "8.8.8.8:443", nil); err != nil {
		t.Fatal(err)
	}
	answers := []string{"8.8.8.8"}
	calls := 0
	tr := &modelHTTPTransport{
		lookup: func(_ context.Context, host string) ([]string, error) {
			if host != "model.example" {
				t.Error("incorrect host")
			}
			return answers, nil
		},
		base: modelRoundTripper(func(req *http.Request) (*http.Response, error) {
			calls++
			if req.URL.Host != "model.example:8443" || req.Host != "model.example:8443" {
				t.Error("changed TLS or HTTP authority")
			}
			return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader("ok"))}, nil
		}),
	}
	req, err := http.NewRequestWithContext(t.Context(), "GET", "https://model.example:8443/chat", nil)
	if err != nil {
		t.Fatal(err)
	}
	response, err := tr.RoundTrip(req)
	if err != nil || calls != 1 {
		t.Fatal("controlled transport", err, calls)
	}
	response.Body.Close()
	answers = append(answers, "127.0.0.1")
	if _, err = tr.RoundTrip(req); !errors.Is(err, errModelEndpoint) || calls != 1 {
		t.Fatal("unexpected forwarding", err, calls)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err = tr.RoundTrip(req.WithContext(ctx)); !errors.Is(err, context.Canceled) || calls != 1 {
		t.Fatal("lost cancellation")
	}
}

func TestModelPoolIsolationAndLocalReuse(t *testing.T) {
	hosted, local := GetSSRFHTTPClient(), GetSchemeSafeHTTPClient()
	if hosted == local || hosted.Transport == local.Transport {
		t.Fatal("mixed policies share a pool")
	}
	var wg sync.WaitGroup
	for range 20 {
		wg.Go(func() {
			if hosted != GetSSRFHTTPClient() || local != GetSchemeSafeHTTPClient() {
				t.Error("unstable clients")
			}
		})
	}
	wg.Wait()
	var addresses []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		addresses = append(addresses, r.RemoteAddr)
		w.WriteHeader(http.StatusNoContent)
	}))
	defer server.Close()
	if _, err := hosted.Get(server.URL); !errors.Is(err, errModelEndpoint) {
		t.Fatal("public policy", err)
	}
	defer local.CloseIdleConnections()
	for range 2 {
		res, err := local.Get(server.URL)
		if err != nil {
			t.Fatal(err)
		}
		res.Body.Close()
	}
	if len(addresses) != 2 || addresses[0] != addresses[1] {
		t.Fatal("local connection reuse", addresses)
	}
}

func TestModelPoolDefaultsAndProxyPolicy(t *testing.T) {
	original := http.DefaultTransport
	defer func() { http.DefaultTransport = original }()
	for _, transport := range []http.RoundTripper{nil, (*http.Transport)(nil), modelRoundTripper(func(*http.Request) (*http.Response, error) { return nil, errors.New("test route") })} {
		http.DefaultTransport = transport
		fallback := newModelPool(false)
		if fallback.DialContext == nil || fallback.Proxy != nil || fallback.TLSHandshakeTimeout != 30*time.Second || fallback.ResponseHeaderTimeout != 2*time.Minute || fallback.MaxIdleConnsPerHost != 10 {
			t.Fatal("custom-default fallback lost deadlines")
		}
		fallback.CloseIdleConnections()
		if transport != nil {
			if _, ok := transport.(modelRoundTripper); ok {
				custom := NewDriverHTTPClient(true)
				if _, ok := custom.Transport.(*modelHTTPTransport).base.(modelRoundTripper); !ok {
					t.Fatal("custom local routing dropped")
				}
			}
		}
	}
	standard := &http.Transport{Proxy: http.ProxyFromEnvironment, MaxIdleConns: 1, TLSHandshakeTimeout: 7 * time.Second}
	http.DefaultTransport = standard
	hosted, local := newModelPool(false), newModelPool(true)
	defer hosted.CloseIdleConnections()
	defer local.CloseIdleConnections()
	if hosted.Proxy != nil || local.Proxy == nil || standard.Proxy == nil || standard.MaxIdleConns != 1 || hosted.TLSHandshakeTimeout != 7*time.Second {
		t.Fatal("unexpected proxy or TLS pool configuration")
	}
}
