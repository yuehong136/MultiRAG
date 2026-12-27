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

package component

import (
	"context"
	"errors"
	"io"
	"net/http"
	"strings"
	"testing"
)

func response(status int, body string) *http.Response {
	return &http.Response{StatusCode: status, Header: http.Header{"X-Test": []string{"ok"}}, Body: io.NopCloser(strings.NewReader(body))}
}
func TestInvoke_RequestAndResponse(t *testing.T) {
	for _, method := range []string{"GET", "POST", "PUT", "DELETE"} {
		t.Run(method, func(t *testing.T) {
			called := false
			execute := httpExecutor(func(ctx context.Context, verb, target, body, contentType string, headers map[string]string) (*http.Response, error) {
				called = true
				if verb != method || target != "https://public.example/path" || body != "payload" || headers["Authorization"] != "token" {
					t.Fatalf("request mismatch %s %s %s %v", verb, target, body, headers)
				}
				if _, ok := ctx.Deadline(); !ok {
					t.Fatal("request lacks timeout")
				}
				if (method == "POST" || method == "PUT") && contentType != "application/json" {
					t.Fatalf("content type %q", contentType)
				}
				return response(201, "body"), nil
			})
			ctx := context.WithValue(context.Background(), httpExecutorKey{}, execute)
			c, _ := NewInvokeComponent(nil)
			out, err := c.Invoke(ctx, nil, map[string]any{"method": method, "url": "https://public.example/path", "body": "payload", "headers": map[string]any{"Authorization": "token"}})
			if err != nil || !called || out["result"] != "body" || len(out) != 3 {
				t.Fatalf("result %v,%v", out, err)
			}
			if out["_created_time"].(float64) < 0 || out["_elapsed_time"].(float64) < 0 {
				t.Fatal(out)
			}
		})
	}
}
func TestInvoke_RejectsUnsafeInputs(t *testing.T) {
	c, _ := NewInvokeComponent(nil)
	for _, input := range []map[string]any{
		{"method": "PATCH", "url": "http://127.0.0.1"},
		{"method": "GET"},
		{"method": "GET", "url": "http://127.0.0.1"},
		{"method": "GET", "url": "http://169.254.169.254/latest/meta-data"},
		{"method": "GET", "url": "file:///etc/passwd"},
		{"method": "GET", "url": "https://example.com", "proxy": "http://localhost:8080"},
	} {
		if out, err := c.Invoke(context.Background(), nil, input); err == nil || out != nil {
			t.Fatalf("unsafe input succeeded %v -> %v,%v", input, out, err)
		}
	}
}
func TestInvoke_PropagatesHTTPFailure(t *testing.T) {
	c, _ := NewInvokeComponent(nil)
	expected := errors.New("transport failed")
	ctx := context.WithValue(context.Background(), httpExecutorKey{}, httpExecutor(func(context.Context, string, string, string, string, map[string]string) (*http.Response, error) {
		return nil, expected
	}))
	if _, err := c.Invoke(ctx, nil, map[string]any{"method": "GET", "url": "https://example.com"}); !errors.Is(err, expected) {
		t.Fatal(err)
	}
}

func TestInvoke_ExplicitProxyBoundaries(t *testing.T) {
	for _, proxy := range []string{"http://127.0.0.1", "https://169.254.169.254", "http://[::1]", "socks5://proxy.invalid", "https://proxy.invalid?token=abc", "https://u:p@proxy.invalid"} {
		if _, err := NewInvokeComponent(map[string]any{"proxy": proxy}); err == nil {
			t.Errorf("invalid proxy accepted: %q", proxy)
		}
	}
	node, err := NewInvokeComponent(nil)
	if err != nil {
		t.Fatal(err)
	}
	for _, input := range []map[string]any{
		{"url": "https://example.invalid"},
		{"url": "http://127.0.0.1"},
		{"proxy": "http://127.0.0.1:8080"},
		{"proxy": "https://metadata.google.internal"},
	} {
		if input["proxy"] == nil {
			input["proxy"] = "https://8.8.8.8"
		}
		if input["url"] == nil {
			input["url"] = "https://93.184.216.34"
		}
		if out, err := node.Invoke(context.Background(), nil, input); err == nil || out != nil {
			t.Fatalf("accepted unsafe proxy configuration: %v", input)
		}
	}
}

func TestInvoke_GetInputForm(t *testing.T) {
	c, err := NewInvokeComponent(map[string]any{
		"variables": []any{
			map[string]any{"key": "Search query", "ref": "sys.query"},
		},
	})
	if err != nil {
		t.Fatalf("NewInvokeComponent: %v", err)
	}
	getter, ok := c.(interface{ GetInputForm() map[string]any })
	if !ok {
		t.Fatal("Invoke does not expose GetInputForm")
	}
	field, ok := getter.GetInputForm()["sys.query"].(map[string]any)
	if !ok {
		t.Fatalf("GetInputForm()[sys.query] = %#v, want field", getter.GetInputForm()["sys.query"])
	}
	if field["type"] != "line" || field["name"] != "Search query" {
		t.Errorf("field = %#v, want line Search query", field)
	}
}

func TestInvoke_JSONHeadersAndResponse(t *testing.T) {
	c, err := NewInvokeComponent(map[string]any{"url": "https://example.test", "headers": `{"X-Test":"saved"}`})
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.WithValue(t.Context(), httpExecutorKey{}, httpExecutor(func(_ context.Context, _, target, _, _ string, headers map[string]string) (*http.Response, error) {
		if target != "https://example.test" || headers["X-Test"] != "saved" {
			t.Fatalf("configured request changed: %s %v", target, headers)
		}
		return response(200, "hello"), nil
	}))
	out, err := c.Invoke(ctx, nil, map[string]any{"headers": `{"X-Test":"ignored"}`, "url": "https://override.test"})
	if err != nil || out["result"] != "hello" || len(out) != 3 {
		t.Fatalf("result %v %v", out, err)
	}
	for _, bad := range []string{"[1]", "null", `{"X-Test":123}`} {
		if _, err := NewInvokeComponent(map[string]any{"headers": bad}); err == nil {
			t.Fatalf("accepted %q", bad)
		}
	}
}
