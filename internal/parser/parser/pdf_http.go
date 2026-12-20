package parser

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"time"
)

const (
	pdfHTTPTimeout      = 10 * time.Minute
	maxPDFResponseBytes = 64 << 20
)

// Keep credentials and document contents on the configured endpoint.
var pdfHTTPClient = &http.Client{
	Timeout:       pdfHTTPTimeout,
	CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
}

func postPDFJSON(ctx context.Context, endpoint, auth string, payload any) (*http.Response, error) {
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
	return doPDFRequest(pdfHTTPClient, req)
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
