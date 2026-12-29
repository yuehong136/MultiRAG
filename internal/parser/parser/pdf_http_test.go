package parser

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"multirag/internal/utility"
)

type pdfTransport func(*http.Request) (*http.Response, error)

func (f pdfTransport) RoundTrip(req *http.Request) (*http.Response, error) { return f(req) }

func TestPDFSoMarkUnconfiguredNeverSends(t *testing.T) {
	t.Setenv("SOMARK_BASE_URL", "")
	t.Setenv("SOMARK_API_KEY", "test-secret")
	var calls atomic.Int32
	for _, client := range []*http.Client{utility.GetSSRFHTTPClient(), utility.GetSchemeSafeHTTPClient()} {
		original := client.Transport
		t.Cleanup(func() { client.Transport = original })
		client.Transport = pdfTransport(func(*http.Request) (*http.Response, error) {
			calls.Add(1)
			return nil, errors.New("network must not be used")
		})
	}
	p := NewPDFParser()
	p.ParseMethod = "SoMark"
	if res := p.ParseWithResult(t.Context(), "sample.pdf", []byte("%PDF-1.4\nmock")); res.Err == nil || !strings.Contains(res.Err.Error(), "somark_base_url") || calls.Load() != 0 {
		t.Fatalf("missing SoMark endpoint: %v, calls=%d", res.Err, calls.Load())
	}
}

func TestPDFProviderIsolationAndCancellation(t *testing.T) {
	var calls atomic.Int32
	target := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { calls.Add(1) }))
	defer target.Close()
	source := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "" {
			t.Error("forwarded deployment secret")
		}
		if r.URL.Path == "/reconstruct_document" {
			fmt.Fprintf(w, `{"DocumentRecognizeResultUrl":"%s/result.zip"}`, target.URL)
			return
		}
		http.Redirect(w, r, target.URL, http.StatusTemporaryRedirect)
	}))
	defer source.Close()
	t.Setenv("DOCLING_API_KEY", "test-secret")
	t.Setenv("TCADP_API_KEY", "test-secret")
	p := NewPDFParser()
	p.DoclingServerURL = source.URL
	p.TCADPAPIServer = source.URL
	for _, method := range []string{"Docling", "tcadp"} {
		p.ParseMethod = method
		if res := p.ParseWithResult(t.Context(), "sample.pdf", []byte("%PDF")); res.Err == nil || calls.Load() != 0 {
			t.Fatalf("%s followed provider response: %v", method, res.Err)
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	for method := range supportedPDFParseMethods {
		p.ParseMethod = method
		if res := p.ParseWithResult(ctx, "sample.pdf", []byte("%PDF")); !errors.Is(res.Err, context.Canceled) {
			t.Fatalf("%s ignored cancellation: %v", method, res.Err)
		}
	}
}

func TestPDFMinerUWaitsForCompletedTask(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch calls.Add(1) {
		case 1:
			fmt.Fprint(w, `{"data":{"task_id":"a"}}`)
		case 2:
			w.WriteHeader(http.StatusAccepted)
			fmt.Fprint(w, `{"status":"pending"}`)
		default:
			fmt.Fprint(w, `{"results":{"second":{"md_content":"B"},"first":{"md_content":"A"}}}`)
		}
	}))
	defer server.Close()
	p := NewPDFParser()
	p.ParseMethod = "MinerU"
	p.MinerUAPIServer = server.URL
	p.OutputFormat = "markdown"
	if res := p.ParseWithResult(t.Context(), "sample.pdf", []byte("%PDF")); res.Err != nil || res.Markdown != "A\n\nB" || calls.Load() != 3 {
		t.Fatalf("pending result handling: %q %v, calls=%d", res.Markdown, res.Err, calls.Load())
	}
}

func TestPDFHTTPClientDeploymentSelection(t *testing.T) {
	for _, tc := range []struct {
		base, configured string
		local            bool
	}{
		{"http://service/parse", "", false},
		{"http://service/parse", "http://service/", false},
		{"http://service/parse", " http://service/parse/ ", true},
	} {
		client := pdfHTTPClient(tc.base, tc.configured)
		want := utility.GetSSRFHTTPClient().Transport
		if tc.local {
			want = utility.GetSchemeSafeHTTPClient().Transport
		}
		if client.Transport != want || client.Timeout != pdfHTTPTimeout || client.CheckRedirect(nil, nil) != http.ErrUseLastResponse {
			t.Fatal("document provider policy lost")
		}
	}
}
