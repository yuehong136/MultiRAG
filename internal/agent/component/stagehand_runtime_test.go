package component

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	stagehand "github.com/browserbase/stagehand-go/v3"
	"github.com/browserbase/stagehand-go/v3/option"
)

func extractRequest() RunExtractRequest {
	return RunExtractRequest{BrowserModel: BrowserModel{TenantID: "tenant", ModelName: "fixture", APIKey: "test-synthetic-key"}, Instruction: "read", Schema: map[string]any{"type": "string"}}
}

func TestStagehandRuntimeSessionFailures(t *testing.T) {
	for _, failure := range []string{"start", "navigate", "extract", "end", "deadline"} {
		t.Run(failure, func(t *testing.T) {
			var ends, closed atomic.Int32
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
				op := req.URL.Path[strings.LastIndex(req.URL.Path, "/")+1:]
				if op == "end" {
					ends.Add(1)
				}
				w.Header().Set("Content-Type", "application/json")
				if failure == op {
					http.Error(w, "test-synthetic-key", 400)
					return
				}
				var resp string
				switch op {
				case "start":
					resp = `{"success":true,"data":{"sessionId":"fixture"}}`
				case "extract":
					if failure == "deadline" {
						select {
						case <-req.Context().Done():
						case <-time.After(time.Second):
						}
						return
					}
					resp = `{"success":true,"data":{"result":"extracted"}}`
				case "end", "navigate":
					resp = `{"success":true,"data":{}}`
				default:
					t.Error("unexpected operation", op)
					http.NotFound(w, req)
					return
				}
				fmt.Fprint(w, resp)
			}))
			defer srv.Close()
			rt := newStagehandRuntime(time.Minute, 1, time.Minute)
			rt.start = func(context.Context, BrowserModel) (*stagehandClientEntry, error) {
				return &stagehandClientEntry{sessions: stagehand.NewSessionService(option.WithBaseURL(srv.URL), option.WithMaxRetries(0)), close: func() { closed.Add(1) }}, nil
			}
			req := extractRequest()
			req.PageText = "fixed"
			ctx, cancel := context.WithTimeout(t.Context(), 300*time.Millisecond)
			defer cancel()
			out, err := rt.RunExtract(ctx, req)
			if err == nil || out != "" || strings.Contains(err.Error(), "test-synthetic-key") {
				t.Fatal(out, err)
			}
			if failure == "deadline" && !errors.Is(err, context.DeadlineExceeded) {
				t.Fatal(err)
			}
			want := int32(1)
			if failure == "start" {
				want = 0
			}
			if ends.Load() != want {
				t.Fatalf("end calls %d, want %d", ends.Load(), want)
			}
			rt.Close()
			rt.Close()
			if closed.Load() != 1 {
				t.Fatalf("child closed %d times", closed.Load())
			}
		})
	}
}

func TestStagehandRuntimeCacheIsolationAndEviction(t *testing.T) {
	var created, closed atomic.Int32
	rt := newStagehandRuntime(time.Hour, 2, time.Hour)
	rt.start = func(context.Context, BrowserModel) (*stagehandClientEntry, error) {
		created.Add(1)
		return &stagehandClientEntry{close: func() { closed.Add(1) }}, nil
	}
	defer rt.Close()
	m := extractRequest().BrowserModel
	var wg sync.WaitGroup
	for i := 0; i < 12; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			_, release, err := rt.clientFor(t.Context(), m)
			if err != nil {
				t.Error(err)
				return
			}
			release(false)
		}()
	}
	wg.Wait()
	if created.Load() != 1 {
		t.Fatalf("same tenant spawned %d children", created.Load())
	}
	e, release, err := rt.clientFor(t.Context(), m)
	if err != nil {
		t.Fatal(err)
	}
	other := m
	other.TenantID = "other"
	e2, release2, err := rt.clientFor(t.Context(), other)
	if err != nil || e2 == e {
		t.Fatal("shared tenant runtime", err)
	}
	third := m
	third.APIKey = "rotated"
	if _, _, err := rt.clientFor(t.Context(), third); err == nil {
		t.Fatal("evicted busy entry")
	}
	release2(false)
	_, release3, err := rt.clientFor(t.Context(), third)
	if err != nil {
		t.Fatal(err)
	}
	release3(false)
	if closed.Load() != 1 {
		t.Fatal("idle LRU not evicted")
	}
	rt.mu.Lock()
	for _, entry := range rt.cache {
		entry.lastUsed = time.Now().Add(-2 * time.Hour)
	}
	rt.mu.Unlock()
	rt.evictExpired()
	if closed.Load() != 2 {
		t.Fatal("TTL closed an active entry or retained an expired one")
	}
	release(false)
	rt.Close()
	if closed.Load() != created.Load() {
		t.Fatal(created.Load(), closed.Load())
	}
	if _, _, err := rt.clientFor(t.Context(), m); err == nil {
		t.Fatal("acquired closed runtime")
	}
}

func TestStagehandRuntimeCloseCancelsActiveSession(t *testing.T) {
	entered := make(chan struct{})
	releaseHandler := make(chan struct{})
	var ended, closed atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch {
		case strings.HasSuffix(req.URL.Path, "/start"):
			fmt.Fprint(w, `{"success":true,"data":{"sessionId":"active"}}`)
		case strings.HasSuffix(req.URL.Path, "/extract"):
			close(entered)
			select {
			case <-req.Context().Done():
			case <-releaseHandler:
			}
		case strings.HasSuffix(req.URL.Path, "/end"):
			ended.Add(1)
			fmt.Fprint(w, `{"success":true}`)
		}
	}))
	defer srv.Close()
	defer close(releaseHandler)
	rt := newStagehandRuntime(time.Minute, 1, time.Minute)
	rt.start = func(context.Context, BrowserModel) (*stagehandClientEntry, error) {
		return &stagehandClientEntry{sessions: stagehand.NewSessionService(option.WithBaseURL(srv.URL), option.WithMaxRetries(0)), close: func() { closed.Add(1) }}, nil
	}
	defer rt.Close()
	out := make(chan error, 1)
	go func() { _, err := rt.RunExtract(t.Context(), extractRequest()); out <- err }()
	select {
	case <-entered:
	case <-time.After(2 * time.Second):
		t.Fatal("no extraction started")
	}
	var wg sync.WaitGroup
	for i := 0; i < 3; i++ {
		wg.Add(1)
		go func() { defer wg.Done(); rt.Close() }()
	}
	wg.Wait()
	if err := <-out; !errors.Is(err, context.Canceled) || closed.Load() != 1 || ended.Load() != 1 {
		t.Fatal(err, closed.Load(), ended.Load())
	}
}
