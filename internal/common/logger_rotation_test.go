package common

import (
	"bytes"
	"compress/gzip"
	"encoding/json"
	"errors"
	"io"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

func isolateLog(t *testing.T) {
	t.Helper()
	t.Chdir(t.TempDir())
	orig := GetLogLevel()
	t.Cleanup(func() {
		if err := InitLogger(orig, FileOutput{}, ""); err != nil {
			t.Fatal(err)
		}
	})
}

func TestLoggerFileAndFailedReconfiguration(t *testing.T) {
	isolateLog(t)
	captured := Logger.With(zap.String("scope", "captured"))
	if err := InitLogger("info", FileOutput{Path: "service/main.log", Compress: ResolveCompress(nil)}, ""); err != nil {
		t.Fatal(err)
	}
	f := output.file
	if f.MaxSize != 100 || f.MaxBackups != 10 || f.MaxAge != 30 || !f.Compress || !f.LocalTime {
		t.Fatalf("unexpected file defaults: %+v", f)
	}
	captured.Info("start")
	for _, path := range []string{"../outside", "service", "service/main.log/blocked"} {
		if InitLogger("error", FileOutput{Path: path}, "") == nil || GetLogLevel() != "info" || f != output.file {
			t.Fatal("failed to reject invalid path or retain previous sink", path)
		}
	}
	if err := SetLogLevel(" DEBUG "); err != nil {
		t.Fatal(err)
	}
	captured.Debug("after-failure")
	Sugar.Info("sugar-visible")
	SyncLog()
	raw, err := os.ReadFile("logs/service/main.log")
	if err != nil {
		t.Fatal(err)
	}
	for _, msg := range []string{"start", "after-failure", "sugar-visible", "captured"} {
		if !bytes.Contains(raw, []byte(msg)) {
			t.Fatal(msg, " missing")
		}
	}
	if err := InitLogger("info", FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	Info("stdout-only")
	after, err := os.ReadFile("logs/service/main.log")
	if err != nil || !bytes.Equal(after, raw) {
		t.Fatal("stale sink after detaching file")
	}
}

func TestLoggerRotation(t *testing.T) {
	for _, compress := range []bool{false, true} {
		t.Run(strconv.FormatBool(compress), func(t *testing.T) {
			isolateLog(t)
			if err := os.Mkdir("logs", 0700); err != nil {
				t.Fatal(err)
			}
			old := "logs/service-2000-01-01T00-00-00.000.log"
			if err := os.WriteFile(old, []byte("expired"), 0600); err != nil {
				t.Fatal(err)
			}
			if err := InitLogger("info", FileOutput{Path: "service.log", Compress: ResolveCompress(&compress), MaxSize: 1, MaxBackups: 1, MaxAge: 1}, ""); err != nil {
				t.Fatal(err)
			}
			// Fill only the file sink; the next real zap record must rotate it.
			if _, err := output.file.Write(bytes.Repeat([]byte("a"), 1<<20)); err != nil {
				t.Fatal(err)
			}
			Info("after-rotation")
			suffix := ".log"
			if compress {
				suffix += ".gz"
			}
			limit := time.Now().Add(5 * time.Second)
			for {
				paths, err := filepath.Glob("logs/service-*")
				if err != nil {
					t.Fatal(err)
				}
				if len(paths) == 1 && strings.HasSuffix(paths[0], suffix) && paths[0] != old {
					got, err := os.ReadFile(paths[0])
					if compress && err == nil {
						z, openErr := gzip.NewReader(bytes.NewReader(got))
						err = openErr
						if err == nil {
							got, err = io.ReadAll(z)
							z.Close()
						}
					}
					if err == nil && bytes.Equal(got, bytes.Repeat([]byte("a"), 1<<20)) {
						break
					}
				}
				if time.Now().After(limit) {
					t.Fatal("rotation/retention", paths)
				}
				time.Sleep(20 * time.Millisecond)
			}
			raw, err := os.ReadFile("logs/service.log")
			if err != nil || !bytes.Contains(raw, []byte("after-rotation")) {
				t.Fatal("missing new record", err)
			}
		})
	}
}

func TestGinLoggerOutput(t *testing.T) {
	if os.Getenv("MULTIRAG_LOGGER_CHILD") == "http" {
		gin.SetMode(gin.ReleaseMode)
		if err := InitLogger("info", FileOutput{Path: "http.log"}, ""); err != nil {
			t.Fatal(err)
		}
		engine := gin.New()
		engine.Use(GinLogger(), gin.RecoveryWithWriter(nil))
		engine.GET("/tokens/:token/:response", func(c *gin.Context) {
			code, _ := strconv.Atoi(c.Param("response"))
			if code == 500 {
				panic("private-panic")
			}
			if code != 200 {
				_ = c.Error(errors.New("private-handler"))
			}
			c.String(code, "ok")
		})
		for _, code := range []int{200, 302, 403, 503, 500, 404} {
			target := "/tokens/private-path/" + strconv.Itoa(code) + "?state=private-query"
			if code == 404 {
				target = "/private-unmatched"
			}
			req := httptest.NewRequest("GET", target, nil)
			req.Header.Set("Authorization", "Bearer private-auth")
			rec := httptest.NewRecorder()
			engine.ServeHTTP(rec, req)
			if rec.Code != code {
				t.Fatalf("status: %d expected: %d", rec.Code, code)
			}
		}
		return
	}
	dir := t.TempDir()
	command := exec.Command(os.Args[0], "-test.run=^TestGinLoggerOutput$")
	command.Dir = dir
	command.Env = append(os.Environ(), "MULTIRAG_LOGGER_CHILD=http")
	var stdout, stderr bytes.Buffer
	command.Stdout, command.Stderr = &stdout, &stderr
	if err := command.Run(); err != nil || stderr.Len() != 0 {
		t.Fatalf("HTTP child failed %v stderr bytes=%d", err, stderr.Len())
	}
	raw, err := os.ReadFile(filepath.Join(dir, "logs", "http.log"))
	if err != nil || !bytes.Contains(stdout.Bytes(), raw) || bytes.Contains(stdout.Bytes(), []byte("private-")) {
		t.Fatal("stdout/file mismatch or exposed data", err)
	}
	lines := strings.Split(strings.TrimSpace(string(raw)), "\n")
	if len(lines) != 6 || strings.Count(stdout.String(), "HTTP request") != 6 {
		t.Fatal("expected one access line per request")
	}
	for i, level := range []string{"info", "info", "warn", "error", "error", "warn"} {
		parts := strings.Split(lines[i], "\t")
		if len(parts) != 5 || parts[1] != level || !strings.Contains(parts[2], "common/logger.go:") || parts[3] != "HTTP request" {
			t.Fatal("log shape", lines[i])
		}
		if _, err := time.Parse("2006-01-02 15:04:05.000-07:00", parts[0]); err != nil {
			t.Fatal(err)
		}
		var fields map[string]any
		if err := json.Unmarshal([]byte(parts[4]), &fields); err != nil {
			t.Fatal(err)
		}
		status := []float64{200, 302, 403, 503, 500, 404}[i]
		expectedPath := "/tokens/:token/:response"
		queryLen := len("state=private-query")
		if i == 5 {
			expectedPath = "<unmatched>"
			queryLen = 0
		}
		if fields["status"] != status || fields["has_query"] != (i != 5) || fields["query_len"] != float64(queryLen) || fields["path"] != expectedPath || fields["method"] != "GET" || fields["client_ip"] != "192.0.2.1" || fields["size"] == nil || fields["latency"] == nil {
			t.Fatal(fields)
		}
		wantErrors := 1
		if i == 0 || i == 5 {
			wantErrors = 0
		}
		if strings.Count(parts[4], `"error":`) != wantErrors {
			t.Fatal("error count", fields)
		}
		t.Log(lines[i])
	}
}

func TestLoggerConcurrentOutput(t *testing.T) {
	isolateLog(t)
	var wg sync.WaitGroup
	for i := 0; i < 4; i++ {
		wg.Go(func() {
			for j := 0; j < 12; j++ {
				if j == 0 {
					if err := InitLogger("info", FileOutput{Path: "parallel.log"}, ""); err != nil {
						t.Error(err)
					}
				}
				if err := SetLogLevel("debug"); err != nil {
					t.Error(err)
				}
				Logger.With(zap.Int("n", j)).Info("concurrent")
				SyncLog()
			}
		})
	}
	wg.Wait()
	raw, err := os.ReadFile("logs/parallel.log")
	if err != nil || bytes.Count(raw, []byte("concurrent")) != 48 {
		t.Fatal("lost concurrent records", err)
	}
}
