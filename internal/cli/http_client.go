//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in compliance with the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.
//

package cli

import (
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"net"
	"net/http"
	"strconv"
	"strings"
	"time"
)

// HTTPClient handles HTTP requests to the MultiRAG server
type HTTPClient struct {
	Host           string
	Port           int
	APIVersion     string
	APIKey         string
	LoginToken     string
	ConnectTimeout time.Duration
	ReadTimeout    time.Duration
	VerifySSL      bool
	client         *http.Client
}

// NewHTTPClient creates a new HTTP client
func NewHTTPClient() *HTTPClient {
	transport := &http.Transport{
		TLSClientConfig: &tls.Config{MinVersion: tls.VersionTLS12},
	}
	return &HTTPClient{
		Host:           "127.0.0.1",
		Port:           9382,
		APIVersion:     "v1",
		ConnectTimeout: 5 * time.Second,
		ReadTimeout:    300 * time.Second,
		VerifySSL:      false,
		client: &http.Client{
			Transport: transport,
			Timeout:   300 * time.Second,
		},
	}
}

// APIBase returns the API base URL
func (c *HTTPClient) APIBase() string {
	return fmt.Sprintf("%s/api/%s", net.JoinHostPort(c.Host, strconv.Itoa(c.Port)), c.APIVersion)
}

func (c *HTTPClient) NonAPIBase() string {
	return net.JoinHostPort(c.Host, strconv.Itoa(c.Port))
}

// BuildURL builds the full URL for a given path
func (c *HTTPClient) BuildURL(path, authKind string) string {
	base := c.APIBase()
	if authKind == "none" {
		base = c.NonAPIBase()
	}
	if c.VerifySSL {
		return fmt.Sprintf("https://%s%s", base, path)
	}
	return fmt.Sprintf("http://%s%s", base, path)
}

// Headers builds the request headers
func (c *HTTPClient) Headers(authKind string, extra map[string]string) map[string]string {
	headers := make(map[string]string)
	switch authKind {
	case "api":
		if c.APIKey != "" {
			headers["Authorization"] = fmt.Sprintf("Bearer %s", c.APIKey)
		} else if c.LoginToken != "" {
			// Fallback to login token for API requests (user mode).
			// The Go server's ExtractAccessToken strips the "Bearer " prefix.
			headers["Authorization"] = "Bearer " + strings.TrimPrefix(c.LoginToken, "Bearer ")
		}
	case "web":
		if c.LoginToken != "" {
			headers["Authorization"] = c.LoginToken
		} else if c.APIKey != "" {
			headers["Authorization"] = fmt.Sprintf("Bearer %s", c.APIKey)
		}
	case "admin":
		if c.LoginToken != "" {
			headers["Authorization"] = c.LoginToken
		}
	}
	for k, v := range extra {
		headers[k] = v
	}
	return headers
}

// Response represents an HTTP response
type Response struct {
	Duration   float64
	StatusCode int
	Body       []byte
	Headers    http.Header
}

// JSON parses the response body as JSON
func (r *Response) JSON() (map[string]interface{}, error) {
	var result map[string]interface{}
	if err := json.Unmarshal(r.Body, &result); err != nil {
		return nil, err
	}
	return result, nil
}

// Request makes an HTTP request
func (c *HTTPClient) Request(method, path string, authKind string, headers map[string]string, jsonBody map[string]interface{}) (*Response, error) {
	return c.request(method, path, authKind, headers, jsonBody, 0)
}

// RequestBounded rejects oversized responses before buffering their complete body.
func (c *HTTPClient) RequestBounded(method, path, authKind string, headers map[string]string, jsonBody map[string]interface{}, maxBytes int64) (*Response, error) {
	if maxBytes <= 0 || maxBytes == math.MaxInt64 {
		return nil, fmt.Errorf("positive response limit required")
	}
	return c.request(method, path, authKind, headers, jsonBody, maxBytes)
}

func (c *HTTPClient) request(method, path, authKind string, headers map[string]string, jsonBody map[string]interface{}, maxBytes int64) (*Response, error) {
	if c == nil || c.client == nil || c.Host == "" || c.Port < 1 || c.Port > 65535 {
		return nil, fmt.Errorf("server client is not configured")
	}
	url := c.BuildURL(path, authKind)
	mergedHeaders := c.Headers(authKind, headers)

	var body io.Reader
	if jsonBody != nil {
		jsonData, err := json.Marshal(jsonBody)
		if err != nil {
			return nil, err
		}
		body = bytes.NewReader(jsonData)
		if mergedHeaders == nil {
			mergedHeaders = make(map[string]string)
		}
		mergedHeaders["Content-Type"] = "application/json"
	}

	req, err := http.NewRequest(method, url, body)
	if err != nil {
		return nil, err
	}

	for k, v := range mergedHeaders {
		req.Header.Set(k, v)
	}

	start := time.Now()
	resp, err := c.client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()

	var responseReader io.Reader = resp.Body
	if maxBytes > 0 {
		responseReader = io.LimitReader(resp.Body, maxBytes+1)
	}
	respBody, err := io.ReadAll(responseReader)
	if err != nil {
		return nil, err
	}

	if maxBytes > 0 && int64(len(respBody)) > maxBytes {
		return nil, fmt.Errorf("HTTP response exceeds %d bytes", maxBytes)
	}
	return &Response{
		Duration:   time.Since(start).Seconds(),
		StatusCode: resp.StatusCode,
		Body:       respBody,
		Headers:    resp.Header.Clone(),
	}, nil
}

// RequestWithIterations makes multiple HTTP requests for benchmarking
// Returns a map with "duration" (total time in seconds) and "response_list"
func (c *HTTPClient) RequestWithIterations(method, path string, authKind string, headers map[string]string, jsonBody map[string]interface{}, iterations int) (*BenchmarkRawResponse, error) {
	if iterations <= 1 {
		resp, err := c.Request(method, path, authKind, headers, jsonBody)
		if err != nil {
			return nil, err
		}
		return &BenchmarkRawResponse{
			Duration:     0.0,
			ResponseList: []*Response{resp},
		}, nil
	}

	url := c.BuildURL(path, authKind)
	mergedHeaders := c.Headers(authKind, headers)

	var body io.Reader
	if jsonBody != nil {
		jsonData, err := json.Marshal(jsonBody)
		if err != nil {
			return nil, err
		}
		body = bytes.NewReader(jsonData)
		if mergedHeaders == nil {
			mergedHeaders = make(map[string]string)
		}
		mergedHeaders["Content-Type"] = "application/json"
	}

	responseList := make([]*Response, 0, iterations)
	var totalDuration float64

	for i := 0; i < iterations; i++ {
		start := time.Now()

		var reqBody io.Reader
		if body != nil {
			// Need to create a new reader for each request
			jsonData, _ := json.Marshal(jsonBody)
			reqBody = bytes.NewReader(jsonData)
		}

		req, err := http.NewRequest(method, url, reqBody)
		if err != nil {
			return nil, err
		}

		for k, v := range mergedHeaders {
			req.Header.Set(k, v)
		}

		resp, err := c.client.Do(req)
		if err != nil {
			return nil, err
		}

		duration := time.Since(start).Seconds()
		respBody, err := io.ReadAll(resp.Body)
		resp.Body.Close()
		if err != nil {
			return nil, err
		}

		responseList = append(responseList, &Response{
			Duration:   duration,
			StatusCode: resp.StatusCode,
			Body:       respBody,
			Headers:    resp.Header.Clone(),
		})

		totalDuration += time.Since(start).Seconds()
	}

	return &BenchmarkRawResponse{
		Duration:     totalDuration,
		ResponseList: responseList,
	}, nil
}

// RequestJSON makes an HTTP request and returns JSON response
func (c *HTTPClient) RequestJSON(method, path string, authKind string, headers map[string]string, jsonBody map[string]interface{}) (map[string]interface{}, error) {
	resp, err := c.Request(method, path, authKind, headers, jsonBody)
	if err != nil {
		return nil, err
	}
	return resp.JSON()
}

// RequestStream makes an HTTP request for SSE streaming and returns the response body reader
func (c *HTTPClient) RequestStream(method, path string, authKind string, headers map[string]string, jsonBody map[string]interface{}) (io.ReadCloser, error) {
	return c.requestStreamContext(context.Background(), method, path, authKind, headers, jsonBody)
}

func (c *HTTPClient) requestStreamContext(ctx context.Context, method, path string, authKind string, headers map[string]string, jsonBody map[string]interface{}) (io.ReadCloser, error) {
	url := c.BuildURL(path, authKind)
	mergedHeaders := c.Headers(authKind, headers)

	var body io.Reader
	if jsonBody != nil {
		jsonData, err := json.Marshal(jsonBody)
		if err != nil {
			return nil, err
		}
		body = bytes.NewReader(jsonData)
		if mergedHeaders == nil {
			mergedHeaders = make(map[string]string)
		}
		mergedHeaders["Content-Type"] = "application/json"
	}
	// Add Accept header for SSE
	if mergedHeaders == nil {
		mergedHeaders = make(map[string]string)
	}
	mergedHeaders["Accept"] = "text/event-stream"

	req, err := http.NewRequestWithContext(ctx, method, url, body)
	if err != nil {
		return nil, err
	}

	for k, v := range mergedHeaders {
		req.Header.Set(k, v)
	}

	resp, err := c.client.Do(req)
	if err != nil {
		return nil, err
	}

	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 8192))
		resp.Body.Close()
		return nil, fmt.Errorf("HTTP %d: %s", resp.StatusCode, string(body))
	}

	return resp.Body, nil
}
