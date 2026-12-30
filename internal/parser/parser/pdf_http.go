package parser

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"
	"time"

	"multirag/internal/utility"
)

const (
	pdfHTTPTimeout      = 10 * time.Minute
	maxPDFResponseBytes = 64 << 20
)

// An operator-configured deployment may be local. A different tenant
// endpoint must still use the public-only pool, including polling calls.
func pdfHTTPClient(baseURL, deploymentURL string) *http.Client {
	transport := utility.GetSSRFHTTPClient().Transport
	if deployed := strings.TrimRight(strings.TrimSpace(deploymentURL), "/"); deployed != "" && deployed == strings.TrimRight(strings.TrimSpace(baseURL), "/") {
		transport = utility.GetSchemeSafeHTTPClient().Transport
	}
	return &http.Client{
		Transport:     transport,
		Timeout:       pdfHTTPTimeout,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
}

func postPDFJSON(ctx context.Context, client *http.Client, endpoint, auth string, payload any) (*http.Response, error) {
	raw, err := json.Marshal(payload)
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(raw))
	if err != nil {
		return nil, errors.New("invalid PDF endpoint")
	}
	req.Header.Set("Content-Type", "application/json")
	if auth != "" {
		req.Header.Set("Authorization", auth)
	}
	return doPDFRequest(client, req)
}

func doPDFRequest(client *http.Client, req *http.Request) (*http.Response, error) {
	if req.URL.User != nil {
		return nil, errors.New("invalid PDF endpoint")
	}
	resp, err := client.Do(req)
	if err != nil {
		if req.Context().Err() != nil {
			return nil, req.Context().Err()
		}
		// Provider URLs can contain signed query strings.
		return nil, errors.New("PDF endpoint request failed")
	}
	return resp, nil
}

func readPDFBody(r io.Reader) ([]byte, error) {
	b, err := io.ReadAll(io.LimitReader(r, maxPDFResponseBytes+1))
	if len(b) > maxPDFResponseBytes {
		return nil, errors.New("PDF response too large")
	}
	return b, err
}
