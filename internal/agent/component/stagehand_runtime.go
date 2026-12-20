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
	"multirag/internal/common"

	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"

	stagehand "github.com/browserbase/stagehand-go/v3"
	"github.com/browserbase/stagehand-go/v3/option"
)

type RunExtractRequest struct {
	BrowserModel
	Instruction, PageText string
	Headless              *bool
	Schema                map[string]any
}

// RunTaskRequest is used by trusted Go callers for a multi-step session.
// ModelName is provider-qualified. Optional paths belong to the caller's
// isolated browser workspace and are never read from Canvas Browser inputs.
type RunTaskRequest struct {
	TenantID, LLMID, ModelName, BaseURL, APIKey string
	Instruction                                 string
	MaxSteps                                    int
	Headless                                    *bool
	DownloadsPath, UserDataDir                  string
	PreserveUserDataDir                         bool
}

type StagehandInvoker interface {
	RunTask(context.Context, RunTaskRequest) (string, error)
	RunExtract(context.Context, RunExtractRequest) (string, error)
}

var (
	defaultRuntimeMu           sync.RWMutex
	productionStagehandRuntime                  = newStagehandRuntimeFromEnv()
	DefaultRuntime             StagehandInvoker = productionStagehandRuntime
)

func SetDefaultStagehandInvoker(inv StagehandInvoker) {
	defaultRuntimeMu.Lock()
	defer defaultRuntimeMu.Unlock()
	if inv == nil {
		inv = productionStagehandRuntime
	}
	DefaultRuntime = inv
}

func getDefaultStagehandInvoker() StagehandInvoker {
	defaultRuntimeMu.RLock()
	defer defaultRuntimeMu.RUnlock()
	return DefaultRuntime
}

type stagehandCacheKey struct {
	tenant, model, baseURL string
	credential             [32]byte
}
type stagehandClientEntry struct {
	sessions stagehand.SessionService
	close    func()
	lastUsed time.Time
	active   int
}
type stagehandRuntime struct {
	mu         sync.Mutex
	cache      map[stagehandCacheKey]*stagehandClientEntry
	ttl        time.Duration
	cap        int
	stop, done chan struct{}
	pending    map[stagehandCacheKey]chan struct{}
	lifetime   context.Context
	stopRuns   context.CancelFunc
	runs       sync.WaitGroup
	shutdown   sync.Once
	closed     bool
	start      func(context.Context, BrowserModel) (*stagehandClientEntry, error)
}

func envDuration(key string, fallback time.Duration) time.Duration {
	if v, err := time.ParseDuration(common.GetEnv(key)); err == nil && v > 0 {
		return v
	}
	return fallback
}
func newStagehandRuntimeFromEnv() *stagehandRuntime {
	capacity, err := strconv.Atoi(common.GetEnv(common.EnvStageHandCacheCap))
	if err != nil || capacity < 0 {
		capacity = 64
	}
	return newStagehandRuntime(envDuration(common.EnvStagehandCacheTTL, 30*time.Minute), capacity, envDuration("STAGEHAND_CACHE_SWEEP", 5*time.Minute))
}
func newStagehandRuntime(ttl time.Duration, capacity int, sweep time.Duration) *stagehandRuntime {
	r := &stagehandRuntime{cache: make(map[stagehandCacheKey]*stagehandClientEntry), ttl: ttl, cap: capacity, stop: make(chan struct{}), done: make(chan struct{}), start: startStagehandClient}
	r.pending = make(map[stagehandCacheKey]chan struct{})
	r.lifetime, r.stopRuns = context.WithCancel(context.Background())
	go func() {
		defer close(r.done)
		ticker := time.NewTicker(sweep)
		defer ticker.Stop()
		for {
			select {
			case <-r.stop:
				return
			case <-ticker.C:
				r.evictExpired()
			}
		}
	}()
	return r
}
func (r *stagehandRuntime) evictExpired() {
	var expired []*stagehandClientEntry
	r.mu.Lock()
	for k, e := range r.cache {
		if e.active == 0 && time.Since(e.lastUsed) >= r.ttl {
			delete(r.cache, k)
			expired = append(expired, e)
		}
	}
	r.mu.Unlock()
	for _, e := range expired {
		e.close()
	}
}

func (r *stagehandRuntime) clientFor(ctx context.Context, m BrowserModel) (*stagehandClientEntry, func(bool), error) {
	k := stagehandCacheKey{tenant: m.TenantID, model: m.ModelName, baseURL: m.BaseURL, credential: sha256.Sum256([]byte(m.APIKey))}
	for {
		r.mu.Lock()
		if r.closed || ctx.Err() != nil {
			r.mu.Unlock()
			if err := ctx.Err(); err != nil {
				return nil, nil, err
			}
			return nil, nil, errors.New("stagehand runtime closed")
		}
		if e := r.cache[k]; e != nil {
			e.active++
			r.mu.Unlock()
			return e, r.release(k, e), nil
		}
		if started := r.pending[k]; started != nil {
			r.mu.Unlock()
			select {
			case <-ctx.Done():
				return nil, nil, ctx.Err()
			case <-started:
				continue
			}
		}
		var evicted *stagehandClientEntry
		if r.cap > 0 && len(r.cache)+len(r.pending) >= r.cap {
			var key stagehandCacheKey
			for id, e := range r.cache {
				if e.active == 0 && (evicted == nil || e.lastUsed.Before(evicted.lastUsed)) {
					key, evicted = id, e
				}
			}
			if evicted == nil {
				r.mu.Unlock()
				return nil, nil, errors.New("stagehand browser capacity reached")
			}
			delete(r.cache, key)
		}
		started := make(chan struct{})
		r.pending[k] = started
		r.mu.Unlock()
		if evicted != nil {
			evicted.close()
		}
		e, err := r.start(ctx, m)
		r.mu.Lock()
		delete(r.pending, k)
		close(started)
		if err != nil {
			r.mu.Unlock()
			return nil, nil, err
		}
		if r.closed || ctx.Err() != nil {
			r.mu.Unlock()
			e.close()
			return nil, nil, stagehandError(ctx, "startup cancelled", nil)
		}
		e.active = 1
		r.cache[k] = e
		r.mu.Unlock()
		return e, r.release(k, e), nil
	}
}

func (r *stagehandRuntime) release(k stagehandCacheKey, e *stagehandClientEntry) func(bool) {
	return func(discard bool) {
		r.mu.Lock()
		e.active--
		e.lastUsed = time.Now()
		if discard && r.cache[k] == e {
			delete(r.cache, k)
		}
		unused := e.active == 0 && r.cache[k] != e
		r.mu.Unlock()
		if unused {
			e.close()
		}
	}
}

func (r *stagehandRuntime) Close() error {
	r.shutdown.Do(func() {
		r.mu.Lock()
		r.closed = true
		r.stopRuns()
		close(r.stop)
		r.mu.Unlock()
		<-r.done
		r.runs.Wait()
		r.mu.Lock()
		entries := r.cache
		r.cache = nil
		r.mu.Unlock()
		for _, e := range entries {
			e.close()
		}
	})
	return nil
}

// startStagehandClient supervises the installed local server. The SDK's local
// manager can block its own mutex when readiness fails; the owner must be able
// to reap the child even when the caller's deadline expires during startup.
func startStagehandClient(ctx context.Context, m BrowserModel) (*stagehandClientEntry, error) {
	binary := common.GetEnv(common.EnvStagehandServerBinary)
	if binary == "" {
		dir, err := os.UserCacheDir()
		if err != nil {
			return nil, err
		}
		arch := runtime.GOARCH
		if arch == "amd64" {
			arch = "x64"
		}
		platform := runtime.GOOS
		suffix := ""
		if platform == "windows" {
			platform = "win32"
			suffix = ".exe"
		}
		binary = filepath.Join(dir, "stagehand", "lib", "go_3.21.0", "stagehand-server-v3-"+platform+"-"+arch+suffix)
	}
	addr, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		return nil, err
	}
	port := addr.Addr().(*net.TCPAddr).Port
	if err := addr.Close(); err != nil {
		return nil, err
	}
	cmd := exec.Command(binary)
	// A provider key is scoped to this server. Keep unrelated service secrets
	// and globally configured SDK credentials out of the child environment.
	for _, name := range []string{"PATH", "HOME", "TMPDIR", "TEMP", "TMP", "SystemRoot", "LOCALAPPDATA", "USERPROFILE", "DISPLAY", "XDG_RUNTIME_DIR", "LANG"} {
		if v, ok := os.LookupEnv(name); ok {
			cmd.Env = append(cmd.Env, name+"="+v)
		}
	}
	cmd.Env = append(cmd.Env, "NODE_ENV=production", "BB_ENV=local", "HOST=127.0.0.1", "PORT="+strconv.Itoa(port), "MODEL_API_KEY="+m.APIKey)
	if err := cmd.Start(); err != nil {
		return nil, fmt.Errorf("start local Stagehand: %w", err)
	}
	done := make(chan struct{})
	go func() { _ = cmd.Wait(); close(done) }()
	stop := sync.OnceFunc(func() {
		_ = cmd.Process.Signal(os.Interrupt)
		select {
		case <-done:
		case <-time.After(2 * time.Second):
			_ = cmd.Process.Kill()
			<-done
		}
	})
	base := "http://127.0.0.1:" + strconv.Itoa(port)
	transport := &http.Transport{}
	client := &http.Client{Transport: transport, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	ready, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	ticker := time.NewTicker(80 * time.Millisecond)
	defer ticker.Stop()
	for {
		select {
		case <-ready.Done():
			stop()
			transport.CloseIdleConnections()
			return nil, ready.Err()
		case <-done:
			transport.CloseIdleConnections()
			return nil, errors.New("local Stagehand exited before ready")
		case <-ticker.C:
			req, err := http.NewRequestWithContext(ready, http.MethodGet, base+"/healthz", nil)
			if err != nil {
				stop()
				return nil, err
			}
			resp, err := client.Do(req)
			if err != nil {
				continue
			}
			resp.Body.Close()
			if resp.StatusCode == http.StatusOK {
				sessions := stagehand.NewSessionService(option.WithBaseURL(base), option.WithHTTPClient(client), option.WithModelAPIKey(m.APIKey), option.WithMaxRetries(0))
				return &stagehandClientEntry{sessions: sessions, close: func() { stop(); transport.CloseIdleConnections() }}, nil
			}
		}
	}
}

func browserLaunchOptions(headless *bool) stagehand.SessionStartParamsBrowserLaunchOptions {
	launch := stagehand.SessionStartParamsBrowserLaunchOptions{
		Headless:        stagehand.Bool(headless == nil || *headless),
		AcceptDownloads: stagehand.Bool(false),
		ChromiumSandbox: stagehand.Bool(true),
	}
	if path := common.GetEnv(common.EnvStagehandChromePath); path != "" {
		launch.ExecutablePath = stagehand.String(path)
	}
	return launch
}

func (r *stagehandRuntime) withSession(ctx context.Context, model BrowserModel, launch stagehand.SessionStartParamsBrowserLaunchOptions, timeout time.Duration, run func(context.Context, *stagehand.SessionService, string) (string, error)) (out string, err error) {
	r.mu.Lock()
	if r.closed {
		r.mu.Unlock()
		return "", errors.New("stagehand runtime closed")
	}
	r.runs.Add(1)
	r.mu.Unlock()
	defer r.runs.Done()
	ctx, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	stop := context.AfterFunc(r.lifetime, cancel)
	defer stop()
	entry, release, err := r.clientFor(ctx, model)
	if err != nil {
		return "", err
	}
	discard := false
	defer func() { release(discard) }()
	start, err := entry.sessions.Start(ctx, stagehand.SessionStartParams{ModelName: model.ModelName, Browser: stagehand.SessionStartParamsBrowser{Type: "local", LaunchOptions: launch}})
	if err != nil || start == nil || !start.Success || start.Data.SessionID == "" {
		discard = true
		return "", stagehandError(ctx, "start", err)
	}
	id := start.Data.SessionID
	defer func() {
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 4*time.Second)
		defer cancel()
		closed, e := entry.sessions.End(cleanup, id, stagehand.SessionEndParams{})
		if e != nil || closed == nil || !closed.Success {
			discard = true
			out = ""
			err = errors.Join(err, stagehandError(cleanup, "end", e))
		}
	}()
	return run(ctx, &entry.sessions, id)
}

// Keep known Stagehand provider prefixes once. Namespaced model IDs from
// compatible gateways remain intact after the transport prefix.
func stagehandModelName(model string) string {
	model = strings.TrimSpace(model)
	if model == "" {
		return ""
	}
	if prefix, _, ok := strings.Cut(model, "/"); ok {
		switch strings.ToLower(prefix) {
		case "anthropic", "google", "openai":
			return model
		}
	}
	return "openai/" + model
}

func (r *stagehandRuntime) RunExtract(ctx context.Context, req RunExtractRequest) (string, error) {
	if req.TenantID == "" || req.ModelName == "" || req.APIKey == "" || req.Instruction == "" || len(req.Schema) == 0 {
		return "", errors.New("stagehand: missing tenant, model, instruction or schema")
	}
	model := req.BrowserModel
	model.ModelName = stagehandModelName(model.ModelName)
	model.BaseURL = strings.TrimSpace(model.BaseURL)
	if model.ModelName == "" {
		return "", errors.New("stagehand: missing model")
	}
	return r.withSession(ctx, model, browserLaunchOptions(req.Headless), 30*time.Second, func(ctx context.Context, sessions *stagehand.SessionService, id string) (string, error) {
		if req.PageText != "" {
			page := "data:text/plain;charset=utf-8;base64," + base64.StdEncoding.EncodeToString([]byte(req.PageText))
			v, e := sessions.Navigate(ctx, id, stagehand.SessionNavigateParams{URL: page})
			if e != nil || v == nil || !v.Success {
				return "", stagehandError(ctx, "navigate", e)
			}
		}
		binding := &stagehand.SessionExtractParamsOptionsModelGenericModelConfigObject{ModelName: model.ModelName, APIKey: stagehand.String(req.APIKey), Provider: "openai"}
		if model.BaseURL != "" {
			binding.BaseURL = stagehand.String(model.BaseURL)
		}
		result, err := sessions.Extract(ctx, id, stagehand.SessionExtractParams{Instruction: stagehand.String(req.Instruction), Schema: req.Schema, Options: stagehand.SessionExtractParamsOptions{Model: stagehand.SessionExtractParamsOptionsModelUnion{OfSessionExtractsOptionsModelGenericModelConfigObject: binding}}})
		if err != nil || result == nil || !result.Success {
			return "", stagehandError(ctx, "extract", err)
		}
		data, err := json.Marshal(result.Data.Result)
		return string(data), err
	})
}

func (r *stagehandRuntime) RunTask(ctx context.Context, req RunTaskRequest) (string, error) {
	if req.TenantID == "" || req.ModelName == "" || req.APIKey == "" || req.Instruction == "" {
		return "", errors.New("stagehand: missing tenant, model, key or task instruction")
	}
	launch := browserLaunchOptions(req.Headless)
	if req.DownloadsPath != "" {
		launch.DownloadsPath = stagehand.String(req.DownloadsPath)
		launch.AcceptDownloads = stagehand.Bool(true)
	}
	if req.UserDataDir != "" {
		launch.UserDataDir = stagehand.String(req.UserDataDir)
		if req.PreserveUserDataDir {
			launch.PreserveUserDataDir = stagehand.Bool(true)
		}
	}
	model := BrowserModel{TenantID: req.TenantID, ModelName: req.ModelName, BaseURL: strings.TrimSpace(req.BaseURL), APIKey: req.APIKey}
	return r.withSession(ctx, model, launch, 5*time.Minute, func(ctx context.Context, sessions *stagehand.SessionService, id string) (string, error) {
		binding := &stagehand.SessionExecuteParamsAgentConfigModelGenericModelConfigObject{ModelName: model.ModelName, APIKey: stagehand.String(model.APIKey), Provider: "openai"}
		if model.BaseURL != "" {
			binding.BaseURL = stagehand.String(model.BaseURL)
		}
		steps := req.MaxSteps
		if steps <= 0 {
			steps = 30
		}
		result, err := sessions.Execute(ctx, id, stagehand.SessionExecuteParams{
			AgentConfig: stagehand.SessionExecuteParamsAgentConfig{Model: stagehand.SessionExecuteParamsAgentConfigModelUnion{
				OfSessionExecutesAgentConfigModelGenericModelConfigObject: binding,
			}},
			ExecuteOptions: stagehand.SessionExecuteParamsExecuteOptions{Instruction: req.Instruction, MaxSteps: stagehand.Float(float64(steps))},
		})
		if err != nil || result == nil || !result.Success || !result.Data.Result.Success {
			return "", stagehandError(ctx, "execute", err)
		}
		return result.Data.Result.Message, nil
	})
}

// SDK response bodies can echo the model configuration. Only report the
// failed operation and cancellation cause to workflow consumers.
func stagehandError(ctx context.Context, operation string, cause error) error {
	if err := ctx.Err(); err != nil {
		return fmt.Errorf("stagehand %s: %w", operation, err)
	}
	var apiErr *stagehand.Error
	if errors.As(cause, &apiErr) {
		return fmt.Errorf("stagehand %s failed (HTTP %d)", operation, apiErr.StatusCode)
	}
	return fmt.Errorf("stagehand %s failed", operation)
}
