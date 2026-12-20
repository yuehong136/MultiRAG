package component

import (
	"context"
	"encoding/json"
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
		wg.Go(func() {
			_, release, err := rt.clientFor(t.Context(), m)
			if err != nil {
				t.Error(err)
				return
			}
			release(false)
		})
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
		wg.Go(func() {
			if err := rt.Close(); err != nil {
				t.Error(err)
			}
		})
	}
	wg.Wait()
	if err := <-out; !errors.Is(err, context.Canceled) || closed.Load() != 1 || ended.Load() != 1 {
		t.Fatal(err, closed.Load(), ended.Load())
	}
}

func TestStagehandRuntimeTaskProtocol(t *testing.T) {
	for _, tc := range []struct {
		name        string
		steps       int
		wantSteps   int
		baseURL     string
		customPaths bool
		response    string
		wantErr     bool
	}{
		{"default", 0, 30, "", false, `{"success":true,"data":{"result":{"success":true,"completed":true,"message":"fixture result"}}}`, false},
		{"custom", 2, 2, " http://model.invalid/v1 ", true, `{"success":true,"data":{"result":{"success":true,"completed":true,"message":"fixture result"}}}`, false},
		{"unsuccessful", -1, 30, "   ", false, `{"success":true,"data":{"result":{"success":false,"completed":false,"message":"test-synthetic-key"}}}`, true},
		{"transport envelope", 1, 1, "", false, `{"success":false}`, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := RunTaskRequest{TenantID: "test-tenant", LLMID: "fixture binding", ModelName: "openai/fixture", BaseURL: tc.baseURL, APIKey: "test-synthetic-key", Instruction: "Read the local receipt.", MaxSteps: tc.steps}
			if tc.customPaths {
				req.DownloadsPath = t.TempDir()
				req.UserDataDir = t.TempDir()
				req.PreserveUserDataDir = true
				headless := false
				req.Headless = &headless
			}
			var sequence []string
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body map[string]any
				if r.URL.Path != "/v1/sessions/fixed/end" {
					if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
						t.Error(err)
						http.Error(w, "bad request", 400)
						return
					}
				}
				w.Header().Set("Content-Type", "application/json")
				sequence = append(sequence, r.URL.Path)
				switch r.URL.Path {
				case "/v1/sessions/start":
					browser, _ := body["browser"].(map[string]any)
					launch, _ := browser["launchOptions"].(map[string]any)
					if body["modelName"] != req.ModelName || browser["type"] != "local" || launch["headless"] != !tc.customPaths || launch["chromiumSandbox"] != true || launch["acceptDownloads"] != tc.customPaths {
						t.Error("incorrect local session options", launch)
					}
					if tc.customPaths {
						if launch["downloadsPath"] != req.DownloadsPath || launch["userDataDir"] != req.UserDataDir || launch["preserveUserDataDir"] != true {
							t.Error("missing explicit isolated directories")
						}
					} else if launch["downloadsPath"] != nil || launch["userDataDir"] != nil || launch["preserveUserDataDir"] != nil {
						t.Error("unexpected directory override")
					}
					fmt.Fprint(w, `{"success":true,"data":{"sessionId":"fixed"}}`)
				case "/v1/sessions/fixed/agentExecute":
					agent, _ := body["agentConfig"].(map[string]any)
					model, _ := agent["model"].(map[string]any)
					opts, _ := body["executeOptions"].(map[string]any)
					baseURL, present := model["baseURL"]
					wantBase := strings.TrimSpace(tc.baseURL)
					if model["modelName"] != req.ModelName || model["provider"] != "openai" || model["apiKey"] != req.APIKey || present != (wantBase != "") || present && baseURL != wantBase || opts["maxSteps"] != float64(tc.wantSteps) || opts["instruction"] != req.Instruction {
						t.Error("incorrect agent model binding, instruction or step limit")
					}
					fmt.Fprint(w, tc.response)
				case "/v1/sessions/fixed/end":
					fmt.Fprint(w, `{"success":true}`)
				default:
					t.Error("unexpected endpoint", r.URL.Path)
					http.NotFound(w, r)
				}
			}))
			defer srv.Close()
			rt := newStagehandRuntime(time.Hour, 1, time.Hour)
			defer rt.Close()
			rt.start = func(context.Context, BrowserModel) (*stagehandClientEntry, error) {
				return &stagehandClientEntry{sessions: stagehand.NewSessionService(option.WithBaseURL(srv.URL), option.WithMaxRetries(0)), close: func() {}}, nil
			}
			out, err := rt.RunTask(t.Context(), req)
			if tc.wantErr {
				if err == nil || strings.Contains(err.Error(), req.APIKey) || out != "" {
					t.Error("missing or unredacted task failure")
				}
			} else if err != nil || out != "fixture result" {
				t.Fatalf("unexpected result %q, err=%v", out, err)
			}
			if strings.Join(sequence, ",") != "/v1/sessions/start,/v1/sessions/fixed/agentExecute,/v1/sessions/fixed/end" {
				t.Fatalf("session sequence %v", sequence)
			}
		})
	}
}

func TestStagehandRuntimeExtractModelBinding(t *testing.T) {
	for _, tc := range []struct{ model, want, base string }{
		{"openai/gpt-4o", "openai/gpt-4o", " https://fixture.invalid/v1 "},
		{"vendor/model", "openai/vendor/model", " "},
		{"google/gemini", "google/gemini", "https://fixture.invalid/google"},
		{"anthropic/claude", "anthropic/claude", "https://fixture.invalid/anthropic"},
		{"raw", "openai/raw", ""},
	} {
		t.Run(tc.model, func(t *testing.T) {
			req := extractRequest()
			req.ModelName, req.BaseURL = tc.model, tc.base
			var extracts atomic.Int32
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				if strings.HasSuffix(r.URL.Path, "/end") {
					fmt.Fprint(w, `{"success":true,"data":{}}`)
					return
				}
				var body map[string]any
				if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
					t.Error(err)
					w.WriteHeader(400)
					return
				}
				switch r.URL.Path {
				case "/v1/sessions/start":
					if body["modelName"] != tc.want {
						t.Error("unexpected model name on session start")
					}
					fmt.Fprint(w, `{"success":true,"data":{"sessionId":"fixture"}}`)
				case "/v1/sessions/fixture/extract":
					extracts.Add(1)
					opts, _ := body["options"].(map[string]any)
					model, _ := opts["model"].(map[string]any)
					base, set := model["baseURL"]
					expect := strings.TrimSpace(tc.base)
					if model["modelName"] != tc.want || model["apiKey"] != req.APIKey || model["provider"] != "openai" || set != (expect != "") || set && base != expect {
						t.Error("unexpected authorized model configuration")
					}
					fmt.Fprint(w, `{"success":true,"data":{"result":"extracted"}}`)
				default:
					t.Error("unexpected operation", r.URL.Path)
					http.NotFound(w, r)
				}
			}))
			defer srv.Close()
			rt := newStagehandRuntime(time.Minute, 1, time.Minute)
			defer rt.Close()
			rt.start = func(_ context.Context, m BrowserModel) (*stagehandClientEntry, error) {
				if m.ModelName != tc.want || m.BaseURL != strings.TrimSpace(tc.base) {
					t.Error("wrong session model")
				}
				return &stagehandClientEntry{sessions: stagehand.NewSessionService(option.WithBaseURL(srv.URL), option.WithMaxRetries(0)), close: func() {}}, nil
			}
			if out, err := rt.RunExtract(t.Context(), req); err != nil || out != `"extracted"` || extracts.Load() != 1 {
				t.Fatalf("extract did not complete: %v", err)
			}
		})
	}
}
