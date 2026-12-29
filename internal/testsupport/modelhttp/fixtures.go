// Package modelhttp routes test-binary provider traffic to owned HTTP fixtures.
package modelhttp

import (
	"errors"
	"net/http"
	"net/netip"
	"testing"
	"time"

	"multirag/internal/utility"
)

type loopbackTransport struct{ *http.Transport }

func (t *loopbackTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	address, err := netip.ParseAddrPort(req.URL.Host)
	if err != nil || !address.Addr().IsLoopback() || address.Port() == 0 {
		return nil, errors.New("expected a loopback model fixture with an explicit port")
	}
	if err := utility.AssertURLSchemeSafe(req.URL.String()); err != nil {
		return nil, err
	}
	return t.Transport.RoundTrip(req)
}

// RouteFixtures installs a loopback-only pool for the lifetime of one test
// binary. Tests of the public policy use fresh, unmodified driver clients.
func RouteFixtures() func() {
	if !testing.Testing() {
		panic("model fixtures require a test binary")
	}
	client := utility.GetSSRFHTTPClient()
	previous := client.Transport
	pool := &loopbackTransport{&http.Transport{MaxIdleConns: 100, MaxIdleConnsPerHost: 10, IdleConnTimeout: 90 * time.Second, ResponseHeaderTimeout: 2 * time.Minute, TLSHandshakeTimeout: 30 * time.Second}}
	client.Transport = pool
	return func() {
		pool.CloseIdleConnections()
		client.Transport = previous
		utility.GetSchemeSafeHTTPClient().CloseIdleConnections()
	}
}
