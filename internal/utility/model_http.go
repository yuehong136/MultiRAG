package utility

import (
	"context"
	"errors"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"strings"
	"sync"
	"syscall"
	"time"
)

var errModelEndpoint = errors.New("model endpoint is not permitted")

// AssertURLSchemeSafe is for explicitly self-hosted model services. Keep
// credentials in request headers, never in an endpoint or a redirect URL.
func AssertURLSchemeSafe(rawURL string) error {
	parsed, err := url.Parse(rawURL)
	if err != nil || rawURL != strings.TrimSpace(rawURL) || parsed.User != nil || parsed.Fragment != "" ||
		parsed.Opaque != "" || parsed.Hostname() == "" || (parsed.Scheme != "http" && parsed.Scheme != "https") {
		return errModelEndpoint
	}
	if port := parsed.Port(); port != "" {
		if _, err := net.LookupPort("tcp", port); err != nil {
			return errModelEndpoint
		}
	}
	return nil
}

// Check the concrete address chosen by net.Dialer before opening a socket.
// Keep this independent of request validation and its DNS answer.
func ssrfDialControl(_, address string, _ syscall.RawConn) error {
	host, _, err := net.SplitHostPort(address)
	if err != nil {
		return errModelEndpoint
	}
	ip, err := netip.ParseAddr(host)
	if err != nil || !IsPublicAddress(ip) {
		return errModelEndpoint
	}
	return nil
}

func newModelPool(allowPrivate bool) *http.Transport {
	var pool *http.Transport
	if standard, ok := http.DefaultTransport.(*http.Transport); ok && standard != nil {
		pool = standard.Clone()
	} else {
		pool = &http.Transport{Proxy: http.ProxyFromEnvironment, ExpectContinueTimeout: time.Second}
	}
	dialer := &net.Dialer{Timeout: 30 * time.Second, KeepAlive: 30 * time.Second}
	if !allowPrivate {
		// A proxy would resolve the destination itself. TLS-specific dials
		// would also skip the dialer's check of the actual remote address.
		pool.Proxy = nil
		pool.Dial, pool.DialTLS, pool.DialTLSContext = nil, nil, nil
		dialer.Control = ssrfDialControl
	}
	if !allowPrivate || pool.DialContext == nil {
		pool.DialContext = dialer.DialContext
	}
	if pool.TLSHandshakeTimeout == 0 || pool.TLSHandshakeTimeout == 10*time.Second {
		pool.TLSHandshakeTimeout = 30 * time.Second
	}
	pool.MaxIdleConns = 100
	pool.MaxIdleConnsPerHost = 10
	pool.IdleConnTimeout = 90 * time.Second
	pool.ResponseHeaderTimeout = 2 * time.Minute
	return pool
}

type modelHTTPTransport struct {
	base         http.RoundTripper
	allowPrivate bool
	lookup       func(context.Context, string) ([]string, error)
}

func (t *modelHTTPTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	if err := t.validate(req); err != nil {
		if req.Body != nil {
			req.Body.Close()
		}
		return nil, err
	}
	return t.base.RoundTrip(req)
}

func (t *modelHTTPTransport) validate(req *http.Request) error {
	// RoundTrip runs for every hop, including redirects and reused sockets.
	if err := req.Context().Err(); err != nil {
		return err
	}
	if t.allowPrivate {
		if err := AssertURLSchemeSafe(req.URL.String()); err != nil {
			return err
		}
	} else if _, _, err := assertURLSafe(req.Context(), req.URL.String(), t.lookup); err != nil {
		if ctxErr := req.Context().Err(); ctxErr != nil {
			return ctxErr
		}
		return errModelEndpoint
	}
	return nil
}

func (t *modelHTTPTransport) CloseIdleConnections() {
	if closer, ok := t.base.(interface{ CloseIdleConnections() }); ok {
		closer.CloseIdleConnections()
	}
}

// NewDriverHTTPClient creates an isolated pool. Normal callers share one of
// the two process pools below and set deadlines or redirect rules on a copy.
func NewDriverHTTPClient(allowPrivate bool) *http.Client {
	var base http.RoundTripper = newModelPool(allowPrivate)
	if _, standard := http.DefaultTransport.(*http.Transport); allowPrivate && !standard && http.DefaultTransport != nil {
		base = http.DefaultTransport
	}
	return &http.Client{Transport: &modelHTTPTransport{base: base, allowPrivate: allowPrivate, lookup: net.DefaultResolver.LookupHost}}
}

var publicModelClient = sync.OnceValue(func() *http.Client { return NewDriverHTTPClient(false) })
var localModelClient = sync.OnceValue(func() *http.Client { return NewDriverHTTPClient(true) })

// GetSSRFHTTPClient returns the shared public-only client. Do not mutate it.
func GetSSRFHTTPClient() *http.Client { return publicModelClient() }

// GetSchemeSafeHTTPClient is reserved for explicitly self-hosted deployments.
func GetSchemeSafeHTTPClient() *http.Client { return localModelClient() }
