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

package sandbox

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"multirag/internal/agent/tool"
	"net/http"
	"net/http/httptest"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"
)

func TestManagerClient_CodeExecSelfManaged(t *testing.T) {
	const script = "def main(value): return value + 1"
	var posts int
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.Method + " " + r.URL.Path {
		case "GET /healthz":
			_, _ = io.WriteString(w, `{"status":"ok"}`)
		case "POST /run":
			posts++
			if r.Header.Get("Authorization") != "Bearer controlled-token" {
				t.Error("missing executor authentication")
			}
			var req struct {
				Code      string `json:"code_b64"`
				Language  string
				Arguments map[string]int
			}
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				t.Error(err)
			}
			data, err := base64.StdEncoding.DecodeString(req.Code)
			if err != nil || string(data) != script || req.Language != "python" || req.Arguments["value"] != 41 {
				t.Errorf("wrong executor request %+v", req)
			}
			_, _ = io.WriteString(w, `{"status":"success","stdout":"done","exit_code":0,"result":{"present":true,"value":42,"type":"json"},"artifacts":[{"name":"answer.csv","content_b64":"cHJpdmF0ZQ=="}]}`)
		default:
			t.Errorf("unexpected %s %s", r.Method, r.URL.Path)
			w.WriteHeader(http.StatusBadRequest)
		}
	}))
	defer srv.Close()
	p := newSelfManagedProviderFromConfig(map[string]any{"EXECUTOR_MANAGER_URL": srv.URL, "EXECUTOR_MANAGER_API_TOKEN": "controlled-token"})
	if err := p.Initialize(context.Background()); err != nil {
		t.Fatal(err)
	}
	m := &ProviderManager{}
	m.SetProvider(p)
	tool.SetSandboxClient(&ManagerClient{manager: m})
	t.Cleanup(func() { tool.SetSandboxClient(nil) })
	response, err := tool.NewCodeExecTool().InvokableRun(context.Background(), `{"lang":"python","script":"def main(value): return value + 1","arguments":{"value":41},"timeout":3}`)
	if err != nil || posts != 1 || !strings.Contains(response, `"content":"42"`) ||
		!strings.Contains(response, `"name":"answer.csv"`) || strings.Contains(response, "cHJpdmF0ZQ==") {
		t.Fatalf("CodeExec response %q (%v), posts %d", response, err, posts)
	}
}

type testManagedProvider struct {
	SandboxProvider
	createCount int
	execute     func(context.Context) (*ExecutionResult, error)
	created     []string
	destroyed   []string
	destroyErr  error
}

func (*testManagedProvider) ProviderType() ProviderType { return ProviderSelfManaged }

func (p *testManagedProvider) CreateInstance(_ context.Context, language string) (*SandboxInstance, error) {
	p.createCount++
	id := language + ":" + strconv.Itoa(p.createCount)
	p.created = append(p.created, id)
	return &SandboxInstance{InstanceID: id}, nil
}
func (p *testManagedProvider) ExecuteCode(ctx context.Context, _ *SandboxInstance, _, _ string, _ int, _ map[string]any) (*ExecutionResult, error) {
	return p.execute(ctx)
}
func (p *testManagedProvider) DestroyInstance(ctx context.Context, inst *SandboxInstance) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	p.destroyed = append(p.destroyed, inst.InstanceID)
	return p.destroyErr
}

func TestManagerClientStructuredOutputPriority(t *testing.T) {
	manager := &ProviderManager{}
	client := &ManagerClient{manager: manager}
	req := tool.SandboxRequest{Lang: "python", Script: "def main(): return 0"}
	for _, tc := range []struct {
		name               string
		primary, alternate any
		returned           string
	}{
		{"preferred empty string", map[string]any{"present": true, "value": ""}, map[string]any{"present": true, "value": "wrong"}, ""},
		{"fallback zero", nil, map[string]any{"present": true, "value": 0}, "0"},
		{"fallback false", "invalid", map[string]any{"present": true, "value": false}, "false"},
		{"absent result", map[string]any{"present": false}, map[string]any{"present": true, "value": "wrong"}, "stdout"},
		{"missing fields", nil, nil, "stdout"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			provider := &testManagedProvider{execute: func(context.Context) (*ExecutionResult, error) {
				return &ExecutionResult{Stdout: "stdout", Stderr: "stderr", ExitCode: 3, Metadata: map[string]any{"structured_result": tc.primary, "result": tc.alternate}}, nil
			}}
			manager.SetProvider(provider)
			result, err := client.ExecuteCode(t.Context(), req)
			if err != nil || result == nil || result.Returned != tc.returned || result.Stdout != "stdout" || result.Stderr != "stderr" || result.ExitCode != 3 {
				t.Fatalf("unexpected return %+v %v", result, err)
			}
			if len(provider.created) != 1 || len(provider.destroyed) != 1 || provider.created[0] != provider.destroyed[0] {
				t.Fatal("instance cleanup mismatch")
			}
		})
	}
}

func TestManagerClient_AlwaysDestroysItsOwnInstance(t *testing.T) {
	m := &ProviderManager{}
	client := &ManagerClient{manager: m}
	req := tool.SandboxRequest{Lang: "python", Script: "def main(): return 1"}
	if _, err := (*ManagerClient)(nil).ExecuteCode(context.Background(), req); !errors.Is(err, tool.ErrSandboxNotWired) {
		t.Fatalf("unconfigured client: %v", err)
	}
	m.SetProvider(newLocalProviderFromConfig(nil))
	if _, err := client.ExecuteCode(context.Background(), req); err == nil {
		t.Fatal("Canvas activated direct host execution")
	}
	m.SetProvider(newAliyunProviderFromConfig(nil))
	if _, err := client.ExecuteCode(context.Background(), req); !errors.Is(err, ErrAliyunExecuteUnavailable) {
		t.Fatalf("Aliyun returned %v", err)
	}
	testProvider := &testManagedProvider{}
	m.SetProvider(testProvider)

	testProvider.execute = func(context.Context) (*ExecutionResult, error) { return &ExecutionResult{Stdout: "ok"}, nil }
	if got, err := client.ExecuteCode(context.Background(), req); got == nil || got.Stdout != "ok" || err != nil {
		t.Fatalf("success execution = %#v, %v", got, err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	testProvider.execute = func(run context.Context) (*ExecutionResult, error) {
		cancel()
		return nil, run.Err()
	}
	if got, err := client.ExecuteCode(ctx, req); got != nil || !errors.Is(err, context.Canceled) {
		t.Fatalf("cancelled execution = %#v, %v", got, err)
	}
	failed := errors.New("cleanup failed")
	testProvider.destroyErr = failed
	testProvider.execute = func(context.Context) (*ExecutionResult, error) { return &ExecutionResult{Stdout: "done"}, nil }
	if got, err := client.ExecuteCode(context.Background(), req); got != nil || !errors.Is(err, failed) {
		t.Fatalf("cleanup failure = %#v, %v", got, err)
	}
	if !slices.Equal(testProvider.created, testProvider.destroyed) || len(testProvider.created) != 3 || testProvider.created[0] == testProvider.created[1] {
		t.Fatalf("created %v, destroyed %v", testProvider.created, testProvider.destroyed)
	}
}

func TestManagerClientDeadlineReapsInstance(t *testing.T) {
	provider := &testManagedProvider{execute: func(ctx context.Context) (*ExecutionResult, error) { <-ctx.Done(); return nil, ctx.Err() }}
	m := &ProviderManager{}
	m.SetProvider(provider)
	ctx, cancel := context.WithTimeout(t.Context(), 40*time.Millisecond)
	defer cancel()
	out, err := (&ManagerClient{manager: m}).ExecuteCode(ctx, tool.SandboxRequest{Lang: "python", Script: "def main(): return 1"})
	if !errors.Is(err, context.DeadlineExceeded) || out != nil || len(provider.created) != 1 || !slices.Equal(provider.created, provider.destroyed) {
		t.Fatal(out, err, provider.created, provider.destroyed)
	}
}
