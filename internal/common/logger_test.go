package common

import (
	"bytes"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"strings"
	"sync"
	"testing"
	"time"

	"go.uber.org/zap"
	"go.uber.org/zap/zapcore"
	"go.uber.org/zap/zaptest/observer"
)

func TestLoggerBeforeInit(t *testing.T) {
	if os.Getenv("MULTIRAG_LOGGER_CHILD") == "startup" {
		if GetLogLevel() != "info" || IsDebugEnabled() {
			t.Fatal("unexpected startup level")
		}
		Info("startup-info")
		Warn("startup-warn")
		Error("startup-error", errors.New("expected"))
		Sugar.Infow("startup-sugar", "key", "value")
		SyncLog()
		return
	}
	command := exec.Command(os.Args[0], "-test.run=^TestLoggerBeforeInit$")
	command.Env = append(os.Environ(), "MULTIRAG_LOGGER_CHILD=startup")
	output, err := command.CombinedOutput()
	if err != nil {
		t.Fatalf("child failed: %v\n%s", err, output)
	}
	for _, message := range []string{"startup-info", "startup-warn", "startup-error", "startup-sugar"} {
		if !bytes.Contains(output, []byte(message)) {
			t.Errorf("startup log lost: %s\n%s", message, output)
		}
	}
}

func TestLogLevelKeepsCapturedLoggers(t *testing.T) {
	defer SetLogLevel(GetLogLevel())
	original, sugar := Logger, Sugar
	core, observed := observer.New(atomicLevel)
	captured := Logger.WithOptions(zap.WrapCore(func(zapcore.Core) zapcore.Core { return core })).With(zap.String("component", "captured"))
	if err := InitLogger("error", FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	captured.Info("hidden")
	if err := InitLogger("debug", FileOutput{}, ""); err != nil {
		t.Fatal(err)
	}
	captured.Debug("visible")
	if Logger != original || Sugar != sugar || !IsDebugEnabled() {
		t.Fatal("logger identity or level changed incorrectly")
	}
	if observed.Len() != 1 || observed.All()[0].Message != "visible" {
		t.Fatal(observed.All())
	}
	for _, level := range []string{"info", "warn", "warning", "error", "panic", "fatal", "debug"} {
		if err := SetLogLevel(level); err != nil {
			t.Fatal(err)
		}
		want := level
		if want == "warning" {
			want = "warn"
		}
		if GetLogLevel() != want {
			t.Fatalf("%s: %s", level, GetLogLevel())
		}
	}
	before := GetLogLevel()
	if InitLogger("invalid", FileOutput{}, "") == nil || GetLogLevel() != before {
		t.Fatal("invalid Init modified level")
	}
	if SetLogLevel("") == nil || GetLogLevel() != before {
		t.Fatal("invalid SetLevel modified level")
	}
}

func TestLogLevelConcurrent(t *testing.T) {
	defer SetLogLevel(GetLogLevel())
	var group sync.WaitGroup
	for i := 0; i < 8; i++ {
		group.Add(1)
		go func() {
			defer group.Done()
			for n := 0; n < 100; n++ {
				if err := InitLogger("error", FileOutput{}, ""); err != nil {
					t.Error(err)
				}
				_ = SetLogLevel("info")
				_ = GetLogLevel()
				_ = IsDebugEnabled()
				Debug("suppressed concurrent message")
			}
		}()
	}
	group.Wait()
}

type syncRecorder struct {
	bytes.Buffer
	syncs int
}

func (s *syncRecorder) Sync() error { s.syncs++; return nil }

func TestLogSync(t *testing.T) {
	previous := Logger
	defer func() { Logger = previous }()
	sink := &syncRecorder{}
	Logger = newLogger(sink, zap.NewAtomicLevelAt(zapcore.InfoLevel))
	Info("before-sync")
	SyncLog()
	if sink.syncs != 1 || !strings.Contains(sink.String(), "before-sync") {
		t.Fatal("output was not flushed")
	}
}

type fatalSink struct{}

func (fatalSink) Write(data []byte) (int, error) { return os.Stdout.Write(data) }
func (fatalSink) Sync() error                    { _, err := os.Stderr.WriteString("fatal-sync-confirmed\n"); return err }

func TestLogFatalFlushAndCaller(t *testing.T) {
	if os.Getenv("MULTIRAG_LOGGER_CHILD") == "fatal" {
		Logger = newLogger(fatalSink{}, zap.NewAtomicLevelAt(zapcore.InfoLevel))
		Fatal("fatal-visible")
		return
	}
	command := exec.Command(os.Args[0], "-test.run=^TestLogFatalFlushAndCaller$")
	command.Env = append(os.Environ(), "MULTIRAG_LOGGER_CHILD=fatal")
	output, err := command.CombinedOutput()
	var exit *exec.ExitError
	if !errors.As(err, &exit) || exit.ExitCode() != 1 {
		t.Fatalf("expected exit 1, got %v\n%s", err, output)
	}
	for _, value := range []string{"fatal-visible", "logger_test.go:", "fatal-sync-confirmed"} {
		if !bytes.Contains(output, []byte(value)) {
			t.Fatalf("missing %s: %s", value, output)
		}
	}
}

func TestLoggerServiceAndZoneSurviveReload(t *testing.T) {
	isolateLog(t)
	captured := Logger.Named("worker").With(zap.Int("attempt", 1))
	initial := Logger
	file := FileOutput{Path: "service.log"}
	if err := InitLogger("info", file, "ingestor-2"); err != nil {
		t.Fatal(err)
	}
	captured.Info("begin")
	if err := InitLogger("bad", file, "discard"); err == nil {
		t.Fatal("invalid config accepted")
	}
	if err := InitLogger("info", file, "bad\nname"); err == nil {
		t.Fatal("unsafe name accepted")
	}
	Sugar.Infow("progress", "batch", 1)
	if err := InitLogger("info", file, "multirag-cli"); err != nil {
		t.Fatal(err)
	}
	captured.Info("end")
	SyncLog()
	data, err := os.ReadFile("logs/service.log")
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(string(data)), "\n")
	if len(lines) != 3 || initial != Logger {
		t.Fatal(string(data))
	}
	for i, name := range []string{"ingestor-2.worker", "ingestor-2", "multirag-cli.worker"} {
		fields := strings.Split(lines[i], "\t")
		if len(fields) < 4 || fields[2] != name {
			t.Fatal(lines[i])
		}
		if _, err := time.Parse("2006-01-02 15:04:05.000-07:00", fields[0]); err != nil {
			t.Fatal(err)
		}
	}
}

type verboseLogError struct{}

func (verboseLogError) Error() string { return "plain" }
func (verboseLogError) Format(f fmt.State, verb rune) {
	if f.Flag('+') {
		_, _ = f.Write([]byte("debug-trace"))
		return
	}
	_, _ = f.Write([]byte("plain"))
}
func TestLogErrorDetailsAndCaller(t *testing.T) {
	isolateLog(t)
	if err := InitLogger("info", FileOutput{Path: "safe.log"}, "test"); err != nil {
		t.Fatal(err)
	}
	Error("ordinary", verboseLogError{})
	if err := SetLogLevel("debug"); err != nil {
		t.Fatal(err)
	}
	Error("detail", verboseLogError{})
	Error("without cause", nil)
	SyncLog()
	data, err := os.ReadFile("logs/safe.log")
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(string(data)), "\n")
	if len(lines) != 3 || !strings.Contains(lines[0], "plain") || strings.Contains(lines[0], "debug-trace") || !strings.Contains(lines[1], "debug-trace") || strings.Contains(lines[2], "<nil>") {
		t.Fatal(string(data))
	}
	for _, line := range lines {
		if strings.Count(line, "logger_test.go:") != 1 {
			t.Fatal(line)
		}
	}
}
