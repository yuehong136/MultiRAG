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

package utility

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"sync"
	"testing"
	"time"
)

func TestParseCallResult(t *testing.T) {
	got, err := parseCallResult(json.RawMessage(`{"content":[{"type":"text","text":"hello"},{"type":"audio","data":"aGVsbG8="},{"type":"text","text":"world"}],"isError":true}`))
	if err != nil || got == nil || got.Text != "hello\nworld" || len(got.Content) != 3 || !got.IsError {
		t.Fatalf("parse = %#v, %v", got, err)
	}
	for _, raw := range []string{"", "{}", `{"content":[{"type":"text","text":1}]}`} {
		if got, err := parseCallResult(json.RawMessage(raw)); got != nil || !errors.Is(err, ErrMCPProtocol) {
			t.Errorf("parse(%s) = %#v, %v", raw, got, err)
		}
	}
}

func TestCallToolStreamableHTTP(t *testing.T) {
	tests := []struct {
		name         string
		initialize   string
		result       string
		cancelAtCall bool
		wantErr      error
		wantMethods  []string
	}{
		{"result", testMCPInitialize, `{"content":[{"type":"text","text":"hello"}]}`, false, nil, []string{"initialize", "notifications/initialized", "tools/call", "DELETE"}},
		{"tool error", testMCPInitialize, `{"content":[{"type":"text","text":"tool failed"}],"isError":true}`, false, nil, []string{"initialize", "notifications/initialized", "tools/call", "DELETE"}},
		{"bad initialize", `{}`, "", false, ErrMCPProtocol, []string{"initialize", "DELETE"}},
		{"bad result", testMCPInitialize, `{}`, false, ErrMCPProtocol, []string{"initialize", "notifications/initialized", "tools/call", "DELETE"}},
		{"cancel", testMCPInitialize, "", true, context.Canceled, []string{"initialize", "notifications/initialized", "tools/call", "DELETE"}},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			var mu sync.Mutex
			var events []string
			record := func(event string) {
				mu.Lock()
				defer mu.Unlock()
				events = append(events, event)
			}
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Header.Get("Authorization") != "Bearer test-token" {
					t.Error("missing authorization header")
				}
				if r.Method == http.MethodDelete {
					record("DELETE")
					if r.Header.Get("Mcp-Session-Id") != "session-1" {
						t.Error("missing cleanup session id")
					}
					w.WriteHeader(http.StatusNoContent)
					return
				}
				var req struct {
					ID     json.RawMessage
					Method string
					Params struct {
						Name      string
						Arguments json.RawMessage
					}
				}
				if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
					t.Error(err)
					w.WriteHeader(http.StatusBadRequest)
					return
				}
				record(req.Method)
				if req.Method != "initialize" && (r.Header.Get("Mcp-Session-Id") != "session-1" || r.Header.Get("Mcp-Protocol-Version") != mcpProtocolVersion) {
					t.Error("missing negotiated session or protocol")
				}
				w.Header().Set("Content-Type", "application/json")
				switch req.Method {
				case "initialize":
					w.Header().Set("Mcp-Session-Id", "session-1")
					_, _ = io.WriteString(w, `{"jsonrpc":"2.0","id":0,"result":`+tc.initialize+`}`)
				case "notifications/initialized":
					w.WriteHeader(http.StatusAccepted)
				case "tools/call":
					if req.Params.Name != "echo" || string(req.Params.Arguments) != `{"n":9007199254740993}` {
						t.Errorf("wrong wire args: %+v", req.Params)
					}
					if tc.cancelAtCall {
						// Leave the call unanswered until the client hangs up. Any reply
						// written here, even an empty 200, is a complete response that
						// can reach the client before it observes the cancellation and
						// is then reported as a protocol error instead.
						_, _ = io.Copy(io.Discard, r.Body)
						cancel()
						<-r.Context().Done()
						return
					}
					_, _ = io.WriteString(w, `{"jsonrpc":"2.0","id":2,"result":`+tc.result+`}`)
				default:
					w.WriteHeader(http.StatusBadRequest)
				}
			}))
			defer srv.Close()
			headers := http.Header{"Authorization": []string{"Bearer test-token"}}
			got, err := callToolStreamableHTTP(ctx, srv.URL, headers, srv.Client(), "echo", json.RawMessage(`{"n":9007199254740993}`))
			if !errors.Is(err, tc.wantErr) {
				t.Errorf("call = %#v, %v, want %v", got, err, tc.wantErr)
			}
			if tc.wantErr == nil && (got == nil || got.IsError != (tc.name == "tool error") || got.Text == "") {
				t.Errorf("call = %#v, %v", got, err)
			}
			mu.Lock()
			defer mu.Unlock()
			if !reflect.DeepEqual(events, tc.wantMethods) {
				t.Errorf("requests = %v, want %v", events, tc.wantMethods)
			}
		})
	}
}

const testMCPInitialize = `{"protocolVersion":"2025-03-26","capabilities":{"tools":{}},"serverInfo":{"name":"test","version":"1"}}`

func TestCallTool_PublicBoundary(t *testing.T) {
	for _, opts := range []CallOptions{
		{URL: "http://127.0.0.1:1", ToolName: "echo"},
		{URL: "http://127.0.0.1:1", ToolName: "echo", ServerType: TransportSSE},
		{ToolName: "echo"},
		{URL: "http://127.0.0.1:1"},
	} {
		if got, err := CallTool(context.Background(), opts); got != nil || err == nil {
			t.Errorf("CallTool(%#v) = %#v, %v", opts, got, err)
		}
	}
	if got, err := callToolStreamableHTTP(context.Background(), "http://unused.invalid", nil, nil, "echo", json.RawMessage("[]")); got != nil || err == nil {
		t.Fatalf("non-object arguments = %#v, %v", got, err)
	}
}
