package models

import (
	"net/http"
	"testing"
	"time"
)

func TestN1NDefaultTransportLifecycle(t *testing.T) {
	original := http.DefaultTransport
	defer func() { http.DefaultTransport = original }()
	standard := &http.Transport{MaxIdleConns: 3, ResponseHeaderTimeout: time.Second}
	for _, transport := range []http.RoundTripper{standard, customProviderTransport{}, nil, (*http.Transport)(nil)} {
		http.DefaultTransport = transport
		if standard.MaxIdleConns != 3 || standard.ResponseHeaderTimeout != time.Second {
			t.Fatal("mutated caller pool")
		}
		before := hostedModelTransport()
		urls := map[string]string{"default": "http://controlled.invalid"}
		driver := NewN1NModel(urls, URLSuffix{Chat: "chat"})
		urls["default"] = "http://changed.invalid"
		if driver.httpClient.Transport != before || driver.httpClient.Timeout != 0 || driver.BaseURL["default"] != "http://controlled.invalid" {
			t.Fatal("N1N shared pool or instance isolation lost")
		}
	}
}
