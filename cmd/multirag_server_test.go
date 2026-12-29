package main

import (
	"path/filepath"

	"context"
	"errors"
	"flag"

	serverconfig "multirag/internal/server/config"
	"multirag/internal/server/local"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"strconv"
	"sync/atomic"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	"io"
	"strings"
	"testing"
)

func TestParseServiceModes(t *testing.T) {
	for _, mode := range []string{"api", "admin", "syncer", "ingestor"} {
		a, err := parseArgs([]string{"--" + mode, "-f", "test.yaml", "--name", "local", "--debug"}, io.Discard)
		if err != nil || a.mode != mode || !a.debug || a.name != "local" || a.configPath != "test.yaml" {
			t.Fatal(a, err)
		}
	}
	for _, argv := range [][]string{{"--api", "--admin"}, {"--api", "-p", "0"}, {"--ingestor", "--init-superuser"}, {"--api", "--admin-host", "localhost:70000"}, {"--syncer", "--port", "4"}, {"--config"}, {"--api", "unknown"}} {
		if _, err := parseArgs(argv, io.Discard); err == nil {
			t.Fatal(argv)
		}
	}
	if _, err := parseArgs(nil, io.Discard); !errors.Is(err, flag.ErrHelp) {
		t.Fatal(err)
	}
	a, err := parseArgs([]string{"--api", "--admin-host", "[::1]:9001", "--port", "8123"}, io.Discard)
	if err != nil || a.adminHost != "::1" || a.adminPort != 9001 || a.port != 8123 {
		t.Fatal(a, err)
	}
}

func TestWorkerNameDefaults(t *testing.T) {
	for _, mode := range []string{"ingestor", "syncer"} {
		a, err := parseArgs([]string{"--" + mode}, io.Discard)
		b, secondErr := parseArgs([]string{"--" + mode}, io.Discard)
		prefix := mode + "_server_"
		if err != nil || secondErr != nil || a.name == b.name || !strings.HasPrefix(a.name, prefix) || uuid.Validate(strings.TrimPrefix(a.name, prefix)) != nil {
			t.Fatalf("bad worker identity %s %s", a.name, b.name)
		}
	}
}

func TestMigrationFlag(t *testing.T) {
	for _, mode := range []string{"--api", "--admin", "--ingestor"} {
		args, err := parseArgs([]string{mode}, io.Discard)
		if err != nil || args.migrateDB {
			t.Fatalf("%s unexpectedly migrates by default: %+v %v", mode, args, err)
		}
		args, err = parseArgs([]string{"--migrate", mode}, io.Discard)
		if err != nil || !args.migrateDB {
			t.Fatalf("%s rejected explicit migration: %+v %v", mode, args, err)
		}
	}
	for _, argv := range [][]string{{"--syncer", "--migrate"}, {"--migrate"}} {
		if _, err := parseArgs(argv, io.Discard); err == nil {
			t.Fatalf("invalid migration request accepted: %q", argv)
		}
	}
}

func TestAdminModeAndRedirectDiagnostics(t *testing.T) {
	mode, printFunc, writer := gin.Mode(), gin.DebugPrintFunc, gin.DefaultWriter
	t.Cleanup(func() {
		gin.SetMode(mode)
		gin.DebugPrintFunc, gin.DefaultWriter = printFunc, writer
	})
	for _, configured := range []string{"", "release", "unknown", "debug"} {
		var log strings.Builder
		gin.DefaultWriter = &log
		setAdminGinMode(configured)
		debug := configured == gin.DebugMode
		if gin.IsDebugging() != debug {
			t.Fatalf("admin mode %q became %q", configured, gin.Mode())
		}
		r := gin.New()
		r.GET("/admin/status/", func(*gin.Context) {})
		rec := httptest.NewRecorder()
		r.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/admin/status?token=sensitive-test-value", nil))
		if rec.Code != http.StatusMovedPermanently || strings.Contains(log.String(), "sensitive-test-value") || strings.Contains(log.String(), "/admin/status/") != debug {
			t.Fatalf("unexpected redirect or diagnostic for mode %q", configured)
		}
	}
}

func TestHeartbeatShutdownJoinsInflightReport(t *testing.T) {
	for _, exit := range []string{"signal", "server error"} {
		t.Run(exit, func(t *testing.T) {
			parent, cancel := context.WithCancel(context.Background())
			defer cancel()
			local.SetAdminStatus(1, "pending")
			var calls atomic.Int32
			entered, exited := make(chan struct{}), make(chan struct{})
			stop := scheduleHeartbeat(parent, time.Millisecond, func(ctx context.Context) error {
				if calls.Add(1) == 1 {
					return nil
				}
				close(entered)
				<-ctx.Done()
				close(exited)
				return ctx.Err()
			})
			defer stop()
			select {
			case <-entered:
			case <-time.After(3 * time.Second):
				t.Fatal("expected two heartbeats")
			}
			if local.GetAdminStatus().Status != 0 {
				t.Fatal("successful heartbeat did not reach the service")
			}
			if exit == "signal" {
				cancel()
				select {
				case <-exited:
				case <-time.After(2 * time.Second):
					t.Fatal("signal left heartbeat active")
				}
			}
			stop()
			select {
			case <-exited:
			default:
				t.Fatal("stop returned before heartbeat completed")
			}
			if calls.Load() != 2 || local.GetAdminStatus().Status != 0 {
				t.Fatal("shutdown changed the last valid status")
			}
		})
	}
}

func TestAPIReportsBindFailure(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	_, port, err := net.SplitHostPort(listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	boundPort, err := strconv.Atoi(port)
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "config.yaml")
	if err = os.WriteFile(path, []byte("{}"), 0600); err != nil {
		t.Fatal(err)
	}
	cfg, err := serverconfig.Load(path)
	if err != nil {
		t.Fatal(err)
	}
	cfg, err = cfg.With(func(options *serverconfig.Settings) {
		options.General.HeartbeatInterval = time.Second
		options.Server.Host = "127.0.0.1"
		options.Server.Port = boundPort
	})
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	err = serveAPI(ctx, cfg, "reserved-port", gin.New())
	var op *net.OpError
	if !errors.As(err, &op) || op.Op != "listen" {
		t.Fatalf("listener collision did not reach caller: %v", err)
	}
}

func TestServerStartupExitCodes(t *testing.T) {
	if os.Getenv("MULTIRAG_STARTUP_CHILD") == "1" {
		os.Args = append(os.Args[:1], os.Args[3:]...)
		main()
		return
	}
	dir := t.TempDir()
	for _, tc := range []struct {
		args []string
		code int
	}{
		{[]string{"--help"}, 0}, {[]string{"--version"}, 0}, {[]string{"--unknown"}, 2}, {[]string{"--api", "-f", "missing.yaml"}, 1},
	} {
		cmd := exec.Command(os.Args[0], append([]string{"-test.run=^TestServerStartupExitCodes$", "--"}, tc.args...)...)
		cmd.Dir = dir
		cmd.Env = append(os.Environ(), "MULTIRAG_STARTUP_CHILD=1", "GORACE=atexit_sleep_ms=0")
		out, err := cmd.CombinedOutput()
		if cmd.ProcessState == nil || cmd.ProcessState.ExitCode() != tc.code {
			t.Fatalf("%v: %v, %s", tc.args, err, out)
		}
	}
}
