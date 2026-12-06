package sandbox

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"golang.org/x/crypto/ssh"
	"golang.org/x/crypto/ssh/knownhosts"
	"google.golang.org/protobuf/encoding/protojson"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/reflect/protoreflect"
	"google.golang.org/protobuf/reflect/protoregistry"
	"google.golang.org/protobuf/types/dynamicpb"
)

func startE2BProtocolFixture(t *testing.T) func() []string {
	t.Helper()
	const sandboxJSON = `{"sandboxID":"fixture-id","templateID":"fixture-template","envdVersion":"0.5.0","envdAccessToken":"fixture-envd"}`
	const resultJSON = `{"present":true,"value":42,"type":"json"}`
	var mu sync.Mutex
	var calls []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		key := r.Method + " " + r.URL.Path
		mu.Lock()
		calls = append(calls, key)
		mu.Unlock()
		if r.URL.Path == "/process.Process/Start" {
			if r.Header.Get("X-Access-Token") != "fixture-envd" {
				t.Errorf("envd credential header missing: %v", r.Header.Get("X-Access-Token"))
			}
			serveE2BProcessFixture(t, w, r, resultJSON)
			return
		}
		if r.Header.Get("X-API-Key") != "fixture-api" {
			t.Error("control plane credential header missing")
		}
		w.Header().Set("Content-Type", "application/json")
		switch key {
		case "GET /v2/sandboxes":
			_, _ = io.WriteString(w, "[]")
		case "POST /sandboxes", "POST /sandboxes/fixture-id/connect":
			var request struct {
				TemplateID string `json:"templateID"`
				Timeout    int
			}
			if err := json.NewDecoder(r.Body).Decode(&request); err != nil {
				t.Error(err)
			}
			if request.Timeout != 120 || key == "POST /sandboxes" && request.TemplateID != "fixture-template" {
				t.Errorf("control plane options: %+v", request)
			}
			w.WriteHeader(http.StatusCreated)
			_, _ = io.WriteString(w, sandboxJSON)
		case "GET /sandboxes/fixture-id":
			_, _ = io.WriteString(w, `{"sandboxID":"fixture-id","alias":"fixture-alias","envdVersion":"0.5.0"}`)
		case "DELETE /sandboxes/fixture-id":
			w.WriteHeader(http.StatusNoContent)
		default:
			t.Errorf("unexpected E2B request: %s", key)
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	t.Cleanup(srv.Close)
	t.Setenv("E2B_API_KEY", "fixture-api")
	t.Setenv("E2B_ACCESS_TOKEN", "")
	t.Setenv("E2B_API_URL", srv.URL)
	t.Setenv("E2B_SANDBOX_URL", srv.URL)
	t.Setenv("E2B_DEBUG", "")
	t.Setenv("E2B_TEMPLATE", "fixture-template")
	t.Setenv("E2B_TIMEOUT", "120")
	return func() []string {
		mu.Lock()
		defer mu.Unlock()
		return slices.Clone(calls)
	}
}

func TestE2BProviderLoopbackProtocol(t *testing.T) {
	recordedCalls := startE2BProtocolFixture(t)
	p := newE2BProviderFromEnv()
	ctx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
	defer cancel()
	if err := p.Initialize(ctx); err != nil {
		t.Fatal(err)
	}
	if err := p.HealthCheck(ctx); err != nil {
		t.Fatal(err)
	}
	inst, err := p.CreateInstance(ctx, "python")
	if err != nil || inst.InstanceID != "fixture-id" || inst.Metadata["e2b_alias"] != "fixture-alias" {
		t.Fatalf("create: %#v, %v", inst, err)
	}
	result, err := p.ExecuteCode(ctx, inst, "def main(value): return value + 1", "python", 3, map[string]any{"value": 41})
	if err != nil || result.ExitCode != 0 || result.Stdout != "hello\n" || result.Metadata["structured_result"].(map[string]any)["value"] != float64(42) {
		t.Fatalf("python: %#v, %v", result, err)
	}
	result, err = p.ExecuteCode(ctx, inst, "function main() { throw Error('fixture'); }", "javascript", 3, nil)
	if err != nil || result.ExitCode != 7 || result.Stderr != "fixture failure" {
		t.Fatalf("javascript exit result: %#v, %v", result, err)
	}
	runCtx, stopRun := context.WithTimeout(ctx, 300*time.Millisecond)
	defer stopRun()
	result, err = p.ExecuteCode(runCtx, inst, "def fixture_wait(): return None", "python", 3, nil)
	if result != nil || !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("canceled SDK command: %#v, %v", result, err)
	}
	if err := p.DestroyInstance(ctx, inst); err != nil {
		t.Fatal(err)
	}
	want := []string{"GET /v2/sandboxes", "POST /sandboxes", "GET /sandboxes/fixture-id", "POST /sandboxes/fixture-id/connect", "POST /process.Process/Start",
		"POST /sandboxes/fixture-id/connect", "POST /process.Process/Start",
		"POST /sandboxes/fixture-id/connect", "POST /process.Process/Start", "DELETE /sandboxes/fixture-id"}
	if calls := recordedCalls(); !slices.Equal(calls, want) {
		t.Fatalf("wire calls = %v, want %v", calls, want)
	}
}

func serveE2BProcessFixture(t *testing.T, w http.ResponseWriter, r *http.Request, resultJSON string) {
	t.Helper()
	input, err := io.ReadAll(r.Body)
	if err != nil || len(input) < 5 || input[0] != 0 || int(binary.BigEndian.Uint32(input[1:5])) != len(input)-5 {
		t.Errorf("invalid Connect request frame")
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	if bytes.Contains(input, []byte("fixture_wait")) {
		<-r.Context().Done()
		return
	}
	if !bytes.Contains(input, []byte("python3")) && !bytes.Contains(input, []byte("node")) {
		t.Error("unexpected interpreter")
	}
	events := []string{`{"event":{"start":{"pid":41}}}`}
	if bytes.Contains(input, []byte("python3")) {
		if !bytes.Contains(input, []byte("def main(value)")) || !bytes.Contains(input, []byte("eyJ2YWx1ZSI6NDF9")) {
			t.Error("script or structured arguments missing")
		}
		stdout := "hello\n" + resultMarkerPrefix + base64.StdEncoding.EncodeToString([]byte(resultJSON)) + "\n"
		events = append(events, fmt.Sprintf(`{"event":{"data":{"stdout":%q}}}`, base64.StdEncoding.EncodeToString([]byte(stdout))), `{"event":{"end":{"exitCode":0,"exited":true}}}`)
	} else {
		events = append(events, `{"event":{"data":{"stderr":"Zml4dHVyZSBmYWlsdXJl"}}}`, `{"event":{"end":{"exitCode":7,"exited":true}}}`)
	}
	descriptor, err := protoregistry.GlobalFiles.FindDescriptorByName("process.StartResponse")
	if err != nil {
		t.Error(err)
		w.WriteHeader(http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "application/connect+proto")
	for _, event := range events {
		message := dynamicpb.NewMessage(descriptor.(protoreflect.MessageDescriptor))
		if err := protojson.Unmarshal([]byte(event), message); err != nil {
			t.Error(err)
			return
		}
		data, err := proto.Marshal(message)
		if err != nil {
			t.Error(err)
			return
		}
		_, _ = w.Write(append(binary.BigEndian.AppendUint32([]byte{0}, uint32(len(data))), data...))
	}
	metadata := []byte("{}")
	_, _ = w.Write(append(binary.BigEndian.AppendUint32([]byte{2}, uint32(len(metadata))), metadata...))
}

func TestAliyunProviderSignedControlPlaneLoopback(t *testing.T) {
	var mu sync.Mutex
	var calls []string
	const collection = "/2025-09-10/agents/code-interpreters"
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if auth := r.Header.Get("Authorization"); !strings.Contains(auth, "Credential=fixture-access") || !strings.Contains(auth, "Signature=") {
			t.Error("SDK did not sign control-plane request")
		}
		action := r.Header.Get("X-Acs-Action")
		mu.Lock()
		calls = append(calls, r.Method+" "+action)
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		switch r.Method + " " + r.URL.Path {
		case "GET " + collection:
			_, _ = io.WriteString(w, `{"data":{"items":[]}}`)
		case "POST " + collection:
			var body map[string]any
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body["sessionIdleTimeoutSeconds"] != float64(3) {
				t.Errorf("wrong create body %v (%v)", body, err)
			}
			_, _ = io.WriteString(w, `{"data":{"codeInterpreterId":"fixture-interpreter","status":"READY"}}`)
		case "DELETE " + collection + "/fixture-interpreter":
			_, _ = io.WriteString(w, `{}`)
		default:
			t.Errorf("unexpected control-plane request %s %s", r.Method, r.URL.Path)
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	t.Cleanup(srv.Close)
	p := newAliyunProviderFromConfig(map[string]any{"ACCESS_KEY_ID": "fixture-access", "ACCESS_KEY_SECRET": "fixture-secret", "ACCOUNT_ID": "fixture-account", "EXECUTE_HOST": srv.URL, "TIMEOUT": 3})
	ctx := context.Background()
	if err := p.Initialize(ctx); err != nil {
		t.Fatal(err)
	}
	if err := p.HealthCheck(ctx); err != nil {
		t.Fatal(err)
	}
	inst, err := p.CreateInstance(ctx, "python")
	if err != nil || inst.InstanceID != "fixture-interpreter" || inst.Status != "READY" {
		t.Fatalf("create: %#v, %v", inst, err)
	}
	if result, err := p.ExecuteCode(ctx, inst, "def main(): return 42", "python", 3, nil); result != nil || !errors.Is(err, ErrAliyunExecuteUnavailable) {
		t.Fatalf("data plane: %#v, %v", result, err)
	}
	if err := p.DestroyInstance(ctx, inst); err != nil {
		t.Fatal(err)
	}
	mu.Lock()
	defer mu.Unlock()
	if want := []string{"GET ListCodeInterpreters", "GET ListCodeInterpreters", "POST CreateCodeInterpreter", "DELETE DeleteCodeInterpreter"}; !slices.Equal(calls, want) {
		t.Fatalf("control-plane requests = %v, want %v", calls, want)
	}
}

func TestSSHProviderLoopbackProtocol(t *testing.T) {
	addr, pinnedHost := newSSHProtocolFixture(t)
	work := filepath.Join(t.TempDir(), "operator's work")
	if err := os.Mkdir(work, 0o700); err != nil {
		t.Fatal(err)
	}
	hostFile := filepath.Join(t.TempDir(), "known_hosts")
	entry := knownhosts.Line([]string{knownhosts.Normalize(addr)}, pinnedHost)
	if err := os.WriteFile(hostFile, []byte(entry+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	host, portText, err := net.SplitHostPort(addr)
	if err != nil {
		t.Fatal(err)
	}
	port, err := strconv.Atoi(portText)
	if err != nil {
		t.Fatal(err)
	}
	cfg := map[string]any{"HOST": host, "PORT": port, "USERNAME": "fixture", "PASSWORD": "fixture-local-password", "known_hosts": hostFile, "WORK_DIR": work, "TIMEOUT": 3}
	p := newSSHProviderFromConfig(cfg)
	ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
	defer cancel()
	if err := p.Initialize(ctx); err != nil {
		t.Fatal(err)
	}
	if err := p.HealthCheck(ctx); err != nil {
		t.Fatal(err)
	}
	inst, err := p.CreateInstance(ctx, "python")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := p.DestroyInstance(context.Background(), inst); err != nil {
			t.Error(err)
		}
	})
	const script = `def main(value):
    from pathlib import Path
    nested = Path("artifacts") / "reports"
    nested.mkdir()
    (nested / "output.csv").write_text("value\n42\n")
    print("hello")
    return {"value": value + 1}`
	result, err := p.ExecuteCode(ctx, inst, script, "python", 3, map[string]any{"value": 41})
	if err != nil || result.ExitCode != 0 || result.Stdout != "hello\n" {
		t.Fatalf("python: %#v, %v", result, err)
	}
	payload := result.Metadata["structured_result"].(map[string]any)["value"].(map[string]any)
	artifacts := result.Metadata["artifacts"].([]map[string]any)
	if payload["value"] != float64(42) || len(artifacts) != 1 || artifacts[0]["name"] != "reports/output.csv" ||
		artifacts[0]["content_b64"] != base64.StdEncoding.EncodeToString([]byte("value\n42\n")) {
		t.Fatalf("result payload %v, artifacts %v", payload, artifacts)
	}
	result, err = p.ExecuteCode(ctx, inst, "import sys\ndef main():\n print('fixture failure', file=sys.stderr)\n sys.exit(7)", "python", 3, nil)
	if err != nil || result.ExitCode != 7 || result.Stderr != "fixture failure\n" {
		t.Fatalf("nonzero exit: %#v, %v", result, err)
	}
	runCtx, stop := context.WithCancel(ctx)
	stop()
	if got, err := p.ExecuteCode(runCtx, inst, "def main(): return 1", "python", 3, nil); got != nil || !errors.Is(err, context.Canceled) {
		t.Fatalf("canceled execution: %#v, %v", got, err)
	}
	if err := p.DestroyInstance(runCtx, inst); !errors.Is(err, context.Canceled) {
		t.Fatalf("canceled cleanup: %v", err)
	}
	if err := p.DestroyInstance(ctx, inst); err != nil {
		t.Fatal(err)
	}
	if files, err := os.ReadDir(work); err != nil || len(files) != 0 {
		t.Fatalf("work tree after teardown: %v / %v", files, err)
	}
	if _, err := p.ExecuteCode(ctx, inst, "def main(): return 1", "python", 3, nil); err == nil {
		t.Fatal("removed instance is still usable")
	}
	if err := os.WriteFile(hostFile, []byte(knownhosts.Line([]string{knownhosts.Normalize(addr)}, newSSHFixtureSigner(t).PublicKey())+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	var keyErr *knownhosts.KeyError
	if err := p.HealthCheck(ctx); !errors.As(err, &keyErr) {
		t.Fatalf("mismatched host key: %v", err)
	}
}

func newSSHFixtureSigner(t *testing.T) ssh.Signer {
	t.Helper()
	_, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	signer, err := ssh.NewSignerFromKey(private)
	if err != nil {
		t.Fatal(err)
	}
	return signer
}

// The authenticated loopback peer executes the provider's commands in the
// test process environment. Only a test-created temporary directory is used.
func newSSHProtocolFixture(t *testing.T) (string, ssh.PublicKey) {
	t.Helper()
	signer := newSSHFixtureSigner(t)
	cfg := &ssh.ServerConfig{PasswordCallback: func(conn ssh.ConnMetadata, password []byte) (*ssh.Permissions, error) {
		if conn.User() != "fixture" || string(password) != "fixture-local-password" {
			return nil, errors.New("invalid fixture account")
		}
		return nil, nil
	}}
	cfg.AddHostKey(signer)
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	done := make(chan struct{})
	go func() {
		defer close(done)
		var clients sync.WaitGroup
		defer clients.Wait()
		for {
			raw, err := listener.Accept()
			if err != nil {
				return
			}
			clients.Go(func() {
				defer raw.Close()
				conn, channels, requests, err := ssh.NewServerConn(raw, cfg)
				if err != nil {
					return
				}
				defer conn.Close()
				go ssh.DiscardRequests(requests)
				for channel := range channels {
					if channel.ChannelType() != "session" {
						_ = channel.Reject(ssh.UnknownChannelType, "expected fixture session")
						continue
					}
					ch, requests, err := channel.Accept()
					if err == nil {
						serveSSHFixtureChannel(ch, requests)
					}
				}
			})
		}
	}()
	t.Cleanup(func() {
		_ = listener.Close()
		select {
		case <-done:
		case <-time.After(5 * time.Second):
			t.Error("SSH fixture did not close")
		}
	})
	return listener.Addr().String(), signer.PublicKey()
}

func serveSSHFixtureChannel(channel ssh.Channel, requests <-chan *ssh.Request) {
	defer channel.Close()
	for req := range requests {
		var command struct{ Command string }
		if req.Type != "exec" || ssh.Unmarshal(req.Payload, &command) != nil {
			_ = req.Reply(false, nil)
			continue
		}
		_ = req.Reply(true, nil)
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		cmd := exec.CommandContext(ctx, "/bin/sh", "-c", command.Command)
		// Only the script upload consumes stdin. Attaching it to every
		// command would make os/exec wait for an unclosed SSH stream.
		if strings.HasPrefix(command.Command, "umask 077; cat > ") {
			cmd.Stdin = channel
		}
		cmd.Stdout, cmd.Stderr = channel, channel.Stderr()
		err := cmd.Run()
		cancel()
		status := 0
		if err != nil {
			status = 127
			var exit *exec.ExitError
			if errors.As(err, &exit) && exit.ExitCode() >= 0 {
				status = exit.ExitCode()
			}
		}
		_, _ = channel.SendRequest("exit-status", false, ssh.Marshal(struct{ Status uint32 }{uint32(status)}))
		return
	}
}
