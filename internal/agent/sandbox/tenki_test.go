package sandbox

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	sdk "github.com/LuxorLabs/tenki-sdk-go/sandbox"

	"multirag/internal/agent/tool"
)

func TestTenkiRejectsInvalidSettingsAndNeverFallsBack(t *testing.T) {
	for _, input := range []map[string]any{
		{}, {"api_key": " "}, {"api_key": false}, {"api_key": "invalid"}, {"api_key": "tk_test", "API_KEY": "tk_duplicate"},
		{"api_key": "tk_test", "allow_outbound": "nope"}, {"API_KEY": "tk_test", "TIMEOUT": "6000"}, {"API_KEY": "tk_test", "PROJECT_ID": "legacy"},
		{"API_KEY": "tk_test", "API_URL": "https://a:b@host"}, {"api_key": "tk_test", "base_url": "http://host"},
		{"api_key": "tk_test", "base_url": "https://host?token=test"}, {"api_key": "tk_test", "memory_mb": 100}, {"api_key": "tk_test", "disk_size_gb": 4},
	} {
		provider := newTenkiProvider(input)
		if err := provider.Initialize(t.Context()); err == nil || strings.Contains(err.Error(), "tk_") {
			t.Fatal("invalid config was accepted or echoed")
		}
	}
	for _, value := range []string{"{", "{}", `{"api_key":"tk_secret","timeout":0}`} {
		reader := &fakeSettingsReader{rows: map[string][]SystemSetting{
			"sandbox.provider_type": {{Value: "tenki"}},
			"sandbox.tenki":         {{Value: value}},
		}}
		manager := new(ProviderManager)
		if err := manager.LoadFromSettingsWithReader(t.Context(), nil, reader); err == nil || manager.IsConfigured() {
			t.Fatal("unexpected fallback", err)
		}
	}
}

func TestTenkiControlledSDK(t *testing.T) {
	var calls int
	remote := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		if r.Method != "POST" || !strings.HasSuffix(r.URL.Path, "/WhoAmI") || r.Header.Get("Authorization") != "Bearer tk_isolated" {
			t.Error("wrong request", r.Method, r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/grpc")
		w.Header().Set("Trailer", "Grpc-Status")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte{0, 0, 0, 0, 0})
		w.Header().Set("Grpc-Status", "0")
	}))
	remote.EnableHTTP2 = true
	remote.StartTLS()
	defer remote.Close()
	sdkClient, err := sdk.New(sdk.WithAuthToken("tk_isolated"), sdk.WithBaseURL(remote.URL), sdk.WithHTTPClient(remote.Client()))
	if err != nil {
		t.Fatal(err)
	}
	defer sdkClient.Close()
	provider := newTenkiProvider(map[string]any{"API_KEY": "tk_isolated", "ALLOW_OUTBOUND": false})
	if err := provider.HealthCheck(t.Context()); err == nil {
		t.Fatal("uninitialized client allowed")
	}
	if err := provider.Initialize(t.Context()); err != nil {
		t.Fatal(err)
	}
	provider.probe = sdkClient.WhoAmI
	if err := provider.HealthCheck(t.Context()); err != nil || calls != 1 {
		t.Fatal(err, calls)
	}
}

type tenkiFake struct {
	t                           *testing.T
	created, closed, ready, ran int
	phase                       string
	command, script             string
	rows                        []sdk.FileInfo
	result                      *sdk.Result
	cancel                      func()
}

func (f *tenkiFake) fault(phase string) error {
	if f.phase == phase {
		return errors.New("private vendor request")
	}
	return nil
}
func (f *tenkiFake) WaitReady(ctx context.Context, timeout time.Duration) error {
	f.ready++
	if timeout != 4*time.Second {
		f.t.Fatal(timeout)
	}
	if f.phase == "cancel" {
		f.cancel()
		return ctx.Err()
	}
	return f.fault("ready")
}
func (f *tenkiFake) Mkdir(_ context.Context, name string) error {
	if !strings.HasSuffix(name, "/artifacts") {
		f.t.Fatal(name)
	}
	return f.fault("mkdir")
}
func (f *tenkiFake) WriteFile(_ context.Context, name string, body []byte) error {
	if !strings.Contains(name, "/main.") {
		f.t.Fatal(name)
	}
	f.script = string(body)
	return f.fault("write")
}
func (f *tenkiFake) Exec(_ context.Context, cmd string, opts ...sdk.ExecOption) (*sdk.Result, error) {
	f.ran++
	f.command = cmd
	if len(opts) != 4 {
		f.t.Error("missing bounded execution options")
	}
	return f.result, f.fault("exec")
}
func (f *tenkiFake) List(_ context.Context, dir string, opts ...sdk.ListOptions) ([]sdk.FileInfo, error) {
	if len(opts) != 1 || !opts[0].IncludeHidden {
		f.t.Fatal("hidden files omitted")
	}
	if strings.HasSuffix(dir, "nested") {
		return []sdk.FileInfo{{Path: "report.csv", Size: 2}}, nil
	}
	return f.rows, f.fault("list")
}
func (f *tenkiFake) ReadStream(_ context.Context, _ string, offset, count int64) (io.ReadCloser, error) {
	if f.phase == "read" {
		return nil, f.fault("read")
	}
	if offset != 0 || count > 10485761 {
		f.t.Fatal(offset, count)
	}
	return io.NopCloser(strings.NewReader("ok")), nil
}
func (f *tenkiFake) Close(ctx context.Context) error {
	f.closed++
	if _, ok := ctx.Deadline(); !ok || ctx.Err() != nil {
		f.t.Error("cleanup must have an independent deadline")
	}
	return f.fault("close")
}

func testTenki(t *testing.T) (*ManagerClient, *tenkiFake) {
	t.Helper()
	provider := newTenkiProvider(map[string]any{"api_key": "tk_private", "timeout": 4, "image": "isolated", "cpu_cores": 1, "memory_mb": 512, "disk_size_gb": 8})
	if provider.configErr != nil {
		t.Fatal(provider.configErr)
	}
	encoded := base64.StdEncoding.EncodeToString([]byte(`{"present":true,"value":false,"type":"json"}`))
	fake := &tenkiFake{t: t, result: &sdk.Result{Stdout: []byte("ok\n" + resultMarkerPrefix + encoded + "\n"), Stderr: []byte("warning")}, rows: []sdk.FileInfo{{Path: "nested", IsDir: true}, {Path: "report.csv", Size: 2}}}
	provider.create = func(_ context.Context, opts ...sdk.CreateOption) (tenkiSession, error) {
		fake.created++
		if len(opts) != 8 {
			t.Fatal("missing image or resource options", len(opts))
		}
		return fake, fake.fault("create")
	}
	manager := new(ProviderManager)
	manager.SetProvider(provider)
	return &ManagerClient{manager: manager}, fake
}

func TestTenkiManagerExecution(t *testing.T) {
	for _, lang := range []string{"python", "javascript"} {
		client, f := testTenki(t)
		res, err := client.ExecuteCode(t.Context(), tool.SandboxRequest{Script: "controlled script", Lang: lang, Timeout: 11, Arguments: map[string]any{"arg": "中文"}})
		if err != nil || f.created != 1 || f.closed != 1 || f.ready != 1 || f.ran != 1 || !strings.Contains(f.script, resultMarkerPrefix) || !strings.Contains(f.script, "controlled script") {
			t.Fatal(err, f)
		}
		if lang == "python" && f.command != "python3" || lang == "javascript" && f.command != "node" {
			t.Fatal(f.command)
		}
		if res.ExitCode != 0 || strings.TrimSpace(res.Stdout) != "ok" || res.Stderr != "warning" || res.Returned != "false" {
			t.Fatal(res)
		}
		files := res.Metadata["artifacts"].([]map[string]any)
		if len(files) != 2 || files[0]["name"] != "nested/report.csv" || files[1]["name"] != "report.csv" || files[1]["content_b64"] != "b2s=" {
			t.Fatal(files)
		}
	}
}

func TestTenkiFailureCleanup(t *testing.T) {
	for _, step := range []string{"create", "ready", "cancel", "mkdir", "write", "exec", "list", "read", "close", "timeout", "overflow", "missing"} {
		t.Run(step, func(t *testing.T) {
			client, f := testTenki(t)
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			f.phase, f.cancel = step, cancel
			switch step {
			case "timeout":
				f.result.Status = sdk.CommandStatusTimedOut
			case "overflow":
				f.result.Stderr = make([]byte, 1<<20)
			case "missing":
				f.result.Stdout = nil
			}
			res, err := client.ExecuteCode(ctx, tool.SandboxRequest{Lang: "python", Script: "controlled script"})
			if err == nil || res != nil || strings.Contains(err.Error(), "private") || f.created != 1 || step != "create" && f.closed != 1 || step == "create" && f.closed != 0 {
				t.Fatal(err, f.created, f.closed)
			}
			if step == "cancel" && !errors.Is(err, context.Canceled) {
				t.Fatal(err)
			}
		})
	}
	for _, err := range []error{sdk.ErrQuotaExceeded, sdk.ErrPermissionDenied, sdk.ErrUnauthorized, sdk.ErrRateLimited} {
		mapped := tenkiFailure(t.Context(), fmt.Errorf("private key: %w", err))
		if !errors.Is(mapped, err) || strings.Contains(mapped.Error(), "private") {
			t.Fatal(mapped)
		}
	}
	client, f := testTenki(t)
	f.result = &sdk.Result{ExitCode: 9, Stderr: []byte("stderr")}
	res, err := client.ExecuteCode(t.Context(), tool.SandboxRequest{Lang: "nodejs"})
	if err != nil || res.ExitCode != 9 || res.Stderr != "stderr" || f.closed != 1 {
		t.Fatal(err, res)
	}
}

func TestTenkiArtifactBounds(t *testing.T) {
	for _, test := range [][]sdk.FileInfo{
		{{Path: "bad.py"}}, {{Path: "../a.csv"}}, {{Path: "a\\b.csv"}}, {{Path: "bad.csv", Mode: 0120000}}, {{Path: "bad.csv", IsSymlink: true}},
		{{Path: "a.csv", Size: 2}, {Path: "a.csv", Size: 2}}, {{Path: "too-big.csv", Size: 10485761}}, {{Path: "partial.csv", Size: 3}},
		{{Path: "grew.csv", Size: 1}}, {{Path: "recursive", IsDir: true}}, {{Path: "device.csv", Mode: 0010000}},
	} {
		client, f := testTenki(t)
		f.rows = test
		if result, err := client.ExecuteCode(t.Context(), tool.SandboxRequest{Lang: "python"}); err == nil || result != nil || f.closed != 1 {
			t.Fatal(test, err)
		}
	}
	c, f := testTenki(t)
	c.manager.Provider().(*TenkiProvider).cfg.maxArtifacts = 0
	if r, err := c.ExecuteCode(t.Context(), tool.SandboxRequest{Lang: "python"}); err == nil || r != nil || f.closed != 1 {
		t.Fatal(r, err)
	}
}
