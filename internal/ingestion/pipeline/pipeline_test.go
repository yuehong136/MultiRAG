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

package pipeline

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"

	"gorm.io/gorm"

	"multirag/internal/agent/canvas"
	"multirag/internal/agent/runtime"
	"multirag/internal/common"

	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
)

type mockCanvasStage struct {
	output map[string]any
	called bool
	calls  int
}

func (m *mockCanvasStage) Invoke(_ context.Context, _ *gorm.DB, inputs map[string]any) (map[string]any, error) {
	m.called = true
	m.calls++
	out := cloneMapOrEmpty(inputs)
	for k, v := range m.output {
		out[k] = v
	}
	return out, nil
}

func (m *mockCanvasStage) Parallelism() int           { return 1 }
func (m *mockCanvasStage) Inputs() map[string]string  { return map[string]string{"name": "string"} }
func (m *mockCanvasStage) Outputs() map[string]string { return map[string]string{"output": "any"} }

func TestPipelineRunHappyPath(t *testing.T) {
	stageA := &mockCanvasStage{output: map[string]any{"a": 1}}
	stageB := &mockCanvasStage{output: map[string]any{"b": 2}}

	const (
		nameA = "p.RunStageA"
		nameB = "p.RunStageB"
	)
	runtime.MustRegister(nameA, runtime.CategoryIngestion,
		func(_ string, _ map[string]any) (runtime.Component, error) { return stageA, nil },
		runtime.Metadata{Version: "1.0.0"})
	runtime.MustRegister(nameB, runtime.CategoryIngestion,
		func(_ string, _ map[string]any) (runtime.Component, error) { return stageB, nil },
		runtime.Metadata{Version: "1.0.0"})

	pipe, err := NewPipelineFromDSL([]byte(`{
		"dsl": {
			"components": {
				"begin": {"obj": {"component_name": "Begin", "params": {}}, "downstream": ["a"]},
				"a": {"obj": {"component_name": "`+nameA+`", "params": {}}, "upstream": ["begin"], "downstream": ["b"]},
				"b": {"obj": {"component_name": "`+nameB+`", "params": {}}, "upstream": ["a"]}
			},
			"path": ["begin", "a", "b"],
			"graph": {"nodes": []}
		}
	}`), "task-canvas-happy")
	if err != nil {
		t.Fatalf("NewPipelineFromDSL: %v", err)
	}

	out, err := pipe.Run(context.Background(), map[string]any{"name": "doc-canvas"}, nil)
	if err != nil {
		t.Fatalf("Run: %v", err)
	}
	if !stageA.called || !stageB.called {
		t.Fatalf("expected both stages to run, got A=%v B=%v", stageA.called, stageB.called)
	}
	if got := out["name"]; got != "doc-canvas" {
		t.Fatalf("name = %v, want doc-canvas", got)
	}
	gotB, ok := out["b"].(map[string]any)
	if !ok {
		t.Fatalf("b = %T, want map[string]any", out["b"])
	}
	if got := gotB["b"]; got != 2 {
		t.Fatalf("b.b = %v, want 2", got)
	}
}

func TestPipelineRunNilPipeline(t *testing.T) {
	var p *Pipeline
	if _, err := p.Run(context.Background(), nil, nil); err == nil {
		t.Fatal("expected error for nil pipeline")
	}
}

func TestPipelineRunStageErrorBubbles(t *testing.T) {
	const name = "p.RunErrStage"
	runtime.MustRegister(name, runtime.CategoryIngestion,
		func(_ string, _ map[string]any) (runtime.Component, error) { return &errCanvasStage{}, nil },
		runtime.Metadata{Version: "1.0.0"})

	pipe, err := NewPipelineFromDSL([]byte(`{
		"dsl": {
			"components": {
				"begin": {"obj": {"component_name": "Begin", "params": {}}, "downstream": ["err"]},
				"err": {"obj": {"component_name": "`+name+`", "params": {}}, "upstream": ["begin"]}
			},
			"path": ["begin", "err"],
			"graph": {"nodes": []}
		}
	}`), "task-canvas-err")
	if err != nil {
		t.Fatalf("NewPipelineFromDSL: %v", err)
	}

	if _, err := pipe.Run(context.Background(), map[string]any{"name": "x"}, nil); err == nil {
		t.Fatal("expected stage error")
	}
}

func TestNewPipelineFromDSLUnwrapsTemplateDSL(t *testing.T) {
	pipe, err := NewPipelineFromDSL([]byte(`{
		"id": "template-1",
		"title": "template",
		"dsl": {
			"components": {
				"begin": {"obj": {"component_name": "Begin", "params": {}}}
			},
			"path": ["begin"],
			"graph": {"nodes": []}
		}
	}`), "task-template")
	if err != nil {
		t.Fatalf("NewPipelineFromDSL: %v", err)
	}
	if pipe.canvas == nil {
		t.Fatal("expected decoded canvas")
	}
}

type errCanvasStage struct{}

func (e *errCanvasStage) Invoke(_ context.Context, _ *gorm.DB, _ map[string]any) (map[string]any, error) {
	return nil, &stageError{Stage: "p.RunErrStage", Reason: "intentional"}
}
func (e *errCanvasStage) Parallelism() int           { return 1 }
func (e *errCanvasStage) Inputs() map[string]string  { return nil }
func (e *errCanvasStage) Outputs() map[string]string { return nil }

func TestIngestionCannotRunAgentTools(t *testing.T) {
	pipe, err := NewPipelineFromDSL([]byte(`{"components":{"b":{"name":"Browser","params":{}}}}`), "blocked")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := pipe.Run(t.Context(), nil, nil); err == nil {
		t.Fatal("agent tool accepted in ingestion DSL")
	}
}

type factorySentinelStage struct {
	marker string
}

func (s *factorySentinelStage) Invoke(_ context.Context, _ *gorm.DB, inputs map[string]any) (map[string]any, error) {
	out := cloneMapOrEmpty(inputs)
	out["marker"] = s.marker
	return out, nil
}

// memCheckpointStore is a thread-safe in-memory canvas.CheckPointStore used
// to exercise the resumable run path without Redis.
type memCheckpointStore struct {
	mu      sync.Mutex
	data    map[string][]byte
	deleted int // number of times Delete was called
}

func newMemCheckpointStore() *memCheckpointStore {
	return &memCheckpointStore{data: map[string][]byte{}}
}

func (s *memCheckpointStore) Get(_ context.Context, id string) ([]byte, bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	v, ok := s.data[id]
	return v, ok, nil
}

func (s *memCheckpointStore) Set(_ context.Context, id string, payload []byte) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	cp := make([]byte, len(payload))
	copy(cp, payload)
	s.data[id] = cp
	return nil
}

func (s *memCheckpointStore) Delete(_ context.Context, id string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	delete(s.data, id)
	s.deleted++
	return nil
}

func (s *memCheckpointStore) deleteCount() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.deleted
}

// TestPipelineRun_InstanceFactoryOverridesDefaultFactory verifies that a
// pipeline-scoped component factory can provide task-specific components.
func TestPipelineRun_InstanceFactoryOverridesDefaultFactory(t *testing.T) {
	pipe, err := NewPipelineFromDSL([]byte(`{
		"dsl": {
			"components": {
				"begin": {"obj": {"component_name": "Begin", "params": {}}, "downstream": ["stage"]},
				"stage": {"obj": {"component_name": "Tokenizer", "params": {}}, "upstream": ["begin"]}
			},
			"path": ["begin", "stage"],
			"graph": {"nodes": []}
		}
	}`), "task-instance-factory")
	if err != nil {
		t.Fatalf("NewPipelineFromDSL: %v", err)
	}

	pipe.WithComponentFactory(func(_ string, _ map[string]any) (runtime.Component, error) {
		return &factorySentinelStage{marker: "instance"}, nil
	})

	out, err := pipe.Run(context.Background(), map[string]any{"name": "doc"}, nil)
	if err != nil {
		t.Fatalf("Run: %v", err)
	}
	stage, ok := out["stage"].(map[string]any)
	if !ok {
		t.Fatalf("stage = %T, want map[string]any", out["stage"])
	}
	if got := stage["marker"]; got != "instance" {
		t.Fatalf("stage.marker = %v, want instance", got)
	}
}

func TestPipelineRun_TaskScopedFactoriesDoNotLeakAcrossConcurrentPipelines(t *testing.T) {
	origFactory := runtime.DefaultFactory()
	runtime.SetDefaultFactory(func(_ string, _ map[string]any) (runtime.Component, error) {
		return &factorySentinelStage{marker: "default"}, nil
	})
	defer runtime.SetDefaultFactory(origFactory)

	newPipe := func(taskID string) *Pipeline {
		pipe, err := NewPipelineFromDSL([]byte(`{
			"dsl": {
				"components": {
					"begin": {"obj": {"component_name": "Begin", "params": {}}, "downstream": ["stage"]},
					"stage": {"obj": {"component_name": "Tokenizer", "params": {}}, "upstream": ["begin"]}
				},
				"path": ["begin", "stage"],
				"graph": {"nodes": []}
			}
		}`), taskID)
		if err != nil {
			t.Fatalf("NewPipelineFromDSL(%s): %v", taskID, err)
		}
		return pipe
	}

	pipeA := newPipe("task-A")
	pipeB := newPipe("task-B")
	pipeA.WithComponentFactory(func(_ string, _ map[string]any) (runtime.Component, error) {
		return &factorySentinelStage{marker: "A"}, nil
	})
	pipeB.WithComponentFactory(func(_ string, _ map[string]any) (runtime.Component, error) {
		return &factorySentinelStage{marker: "B"}, nil
	})

	var wg sync.WaitGroup
	type result struct {
		marker string
		err    error
	}
	results := make(chan result, 2)
	run := func(pipe *Pipeline) {
		defer wg.Done()
		out, err := pipe.Run(context.Background(), map[string]any{"name": "doc"}, nil)
		if err != nil {
			results <- result{err: err}
			return
		}
		stage, ok := out["stage"].(map[string]any)
		if !ok {
			results <- result{err: fmt.Errorf("stage = %T", out["stage"])}
			return
		}
		results <- result{marker: stage["marker"].(string)}
	}
	wg.Add(2)
	go run(pipeA)
	go run(pipeB)
	wg.Wait()
	close(results)

	got := map[string]int{}
	for res := range results {
		if res.err != nil {
			t.Fatalf("Run: %v", res.err)
		}
		got[res.marker]++
	}
	if got["A"] != 1 || got["B"] != 1 {
		t.Fatalf("markers = %#v, want one A and one B", got)
	}
}

func TestPipelineRunResumableAutoResumes(t *testing.T) {
	store := newMemCheckpointStore()
	stageA := &mockCanvasStage{output: map[string]any{"a": 1}}
	stageB := &mockCanvasStage{output: map[string]any{"b": 2}}

	const (
		nameA = "p.ResumeStageA"
		nameB = "p.ResumeStageB"
	)
	runtime.MustRegister(nameA, runtime.CategoryIngestion,
		func(_ string, _ map[string]any) (runtime.Component, error) { return stageA, nil },
		runtime.Metadata{Version: "1.0.0"})
	runtime.MustRegister(nameB, runtime.CategoryIngestion,
		func(_ string, _ map[string]any) (runtime.Component, error) { return stageB, nil },
		runtime.Metadata{Version: "1.0.0"})

	pipe, err := NewPipelineFromDSL([]byte(`{
		"dsl": {
			"components": {
				"begin": {"obj": {"component_name": "Begin", "params": {}}, "downstream": ["a"]},
				"a": {"obj": {"component_name": "`+nameA+`", "params": {}}, "upstream": ["begin"], "downstream": ["b"]},
				"b": {"obj": {"component_name": "`+nameB+`", "params": {}}, "upstream": ["a"]}
			},
			"path": ["begin", "a", "b"],
			"graph": {"nodes": []}
		}
	}`), "task-resume", WithCheckPointStore(store))
	if err != nil {
		t.Fatalf("NewPipelineFromDSL: %v", err)
	}

	out, err := pipe.Run(context.Background(), map[string]any{"name": "doc-resume"}, nil)
	if err != nil {
		t.Fatalf("Run: %v", err)
	}
	if !stageA.called || !stageB.called {
		t.Fatalf("expected both stages to run, got A=%v B=%v", stageA.called, stageB.called)
	}
	if _, found, err := store.Get(t.Context(), "task-resume"); err != nil || found {
		t.Fatalf("checkpoint retained after completion: found=%t err=%v", found, err)
	}
	// No re-run on resume: each node must execute exactly once.
	if stageA.calls != 1 || stageB.calls != 1 {
		t.Fatalf("expected each stage to run exactly once, got A.calls=%d B.calls=%d", stageA.calls, stageB.calls)
	}
	if out == nil {
		t.Fatal("expected non-nil output")
	}
}

type oneShotErrStage struct {
	mockCanvasStage
	attempts int
}

func (s *oneShotErrStage) Invoke(ctx context.Context, db *gorm.DB, inputs map[string]any) (map[string]any, error) {
	s.attempts++
	if s.attempts == 1 {
		return nil, errors.New("simulated terminal failure")
	}
	return s.mockCanvasStage.Invoke(ctx, db, inputs)
}

// A redelivery of the same attempt can recover a persisted checkpoint.
// The terminal stage failed after the last non-terminal stage completed.
func TestPipelineRunResumableCrossRunResume(t *testing.T) {
	ctx := t.Context()
	store := newMemCheckpointStore()
	server := miniredis.RunT(t)
	client := redis.NewClient(&redis.Options{Addr: server.Addr()})
	t.Cleanup(func() { _ = client.Close() })
	tracker := canvas.NewRunTrackerWithClient(client, time.Hour)
	first := &mockCanvasStage{output: map[string]any{"parsed": true}}
	last := &oneShotErrStage{mockCanvasStage: mockCanvasStage{output: map[string]any{"finished": true}}}
	const taskID = "cross-run"
	pipe, err := NewPipelineFromDSL([]byte(`{"components":{
		"begin":{"obj":{"component_name":"Begin","params":{}},"downstream":["input"]},
		"input":{"obj":{"component_name":"Parser","params":{}},"upstream":["begin"],"downstream":["output"]},
		"output":{"obj":{"component_name":"Tokenizer","params":{}},"upstream":["input"]}
	},"path":["begin","input","output"],"graph":{"nodes":[]}}`), taskID, WithCheckPointStore(store), WithRunTracker(tracker))
	if err != nil {
		t.Fatal(err)
	}
	pipe.WithComponentFactory(func(name string, _ map[string]any) (runtime.Component, error) {
		switch name {
		case "Begin":
			return &mockCanvasStage{}, nil
		case "Parser":
			return first, nil
		case "Tokenizer":
			return last, nil
		}
		return nil, fmt.Errorf("unexpected component %s", name)
	})
	inputs := map[string]any{"name": "redelivery"}
	if _, err := pipe.Run(ctx, inputs, nil); err == nil || first.calls != 1 || last.attempts != 1 || last.calls != 0 {
		t.Fatalf("first delivery err=%v first=%d terminal=%d/%d", err, first.calls, last.calls, last.attempts)
	}
	if raw, ok, err := store.Get(ctx, taskID); err != nil || !ok || len(raw) == 0 {
		t.Fatalf("missing checkpoint after failed delivery: ok=%v err=%v", ok, err)
	}
	if id, ok, err := tracker.GetInterruptID(ctx, taskID); err != nil || !ok || id == "" {
		t.Fatalf("missing interrupt after failed delivery: ok=%v err=%v", ok, err)
	}
	result, err := pipe.Run(ctx, inputs, nil)
	output, _ := result["output"].(map[string]any)
	if err != nil || first.calls != 1 || last.attempts != 2 || last.calls != 1 || output["finished"] != true {
		t.Fatalf("redelivery err=%v first=%d terminal=%d/%d output=%v", err, first.calls, last.calls, last.attempts, output)
	}
	if _, ok, err := store.Get(ctx, taskID); err != nil || ok {
		t.Fatalf("checkpoint retained after success: ok=%v err=%v", ok, err)
	}
	if _, ok, err := tracker.GetInterruptID(ctx, taskID); err != nil || ok {
		t.Fatalf("interrupt retained after success: ok=%v err=%v", ok, err)
	}
}

// TestPipelineRun_RequireResumeRejectsWithoutStore verifies M4 (plan §6.a
// 方案 A): with WithRequireResume set and no checkpoint store resolvable (no
// injected store, no global Redis in unit scope), Run must refuse to start
// and return ErrResumeUnavailable — a clear, distinguishable signal — rather
// than silently degrading to a non-resumable runPlain. The reject fires
// before compile, so the DSL does not need a runnable graph.
func TestPipelineRun_RequireResumeRejectsWithoutStore(t *testing.T) {
	pipe, err := NewPipelineFromDSL([]byte(`{
		"dsl": {
			"components": {
				"begin": {"obj": {"component_name": "Begin", "params": {}}, "downstream": ["a"]},
				"a": {"obj": {"component_name": "Tokenizer", "params": {}}, "upstream": ["begin"]}
			},
			"path": ["begin", "a"],
			"graph": {"nodes": []}
		}
	}`), "task-req-resume", WithRequireResume())
	if err != nil {
		t.Fatalf("NewPipelineFromDSL: %v", err)
	}
	_, err = pipe.Run(context.Background(), map[string]any{"name": "doc"}, nil)
	if !errors.Is(err, ErrResumeUnavailable) {
		t.Fatalf("expected ErrResumeUnavailable, got %v", err)
	}
}

// recordingSink captures OnComponentTotal / OnComponentProgress calls so tests
// can assert the pipeline forwards progress to the sink instead of writing
// the DAO layer directly.
type recordingSink struct {
	contexts []context.Context
	mu       sync.Mutex
	total    int
	totalSet bool
	events   []ProgressEvent
}

func (r *recordingSink) OnComponentTotal(ctx context.Context, taskID string, total int) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.contexts = append(r.contexts, ctx)
	r.total = total
	r.totalSet = true
}

func (r *recordingSink) OnComponentProgress(ctx context.Context, ev ProgressEvent) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.contexts = append(r.contexts, ctx)
	r.events = append(r.events, ev)
}

// TestPipelineRunForwardsProgressToSink verifies the pipeline reports the
// component-total denominator and each component lifecycle event to the
// injected ProgressSink, and carries task/document/total context on every
// event so the sink needs no canvas knowledge.
func TestPipelineRunForwardsProgressToSink(t *testing.T) {
	stageA := &mockCanvasStage{output: map[string]any{"a": 1}}
	stageB := &mockCanvasStage{output: map[string]any{"b": 2}}
	const (
		nameA = "p.SinkStageA"
		nameB = "p.SinkStageB"
	)
	runtime.MustRegister(nameA, runtime.CategoryIngestion,
		func(_ string, _ map[string]any) (runtime.Component, error) { return stageA, nil },
		runtime.Metadata{Version: "1.0.0"})
	runtime.MustRegister(nameB, runtime.CategoryIngestion,
		func(_ string, _ map[string]any) (runtime.Component, error) { return stageB, nil },
		runtime.Metadata{Version: "1.0.0"})

	sink := &recordingSink{}
	pipe, err := NewPipelineFromDSL([]byte(`{
		"dsl": {
			"components": {
				"begin": {"obj": {"component_name": "Begin", "params": {}}, "downstream": ["a"]},
				"a": {"obj": {"component_name": "`+nameA+`", "params": {}}, "upstream": ["begin"], "downstream": ["b"]},
				"b": {"obj": {"component_name": "`+nameB+`", "params": {}}, "upstream": ["a"]}
			},
			"path": ["begin", "a", "b"],
			"graph": {"nodes": []}
		}
	}`), "task-sink", WithProgressSink(sink), WithDocumentAttempt("doc-sink", "attempt"))
	if err != nil {
		t.Fatalf("NewPipelineFromDSL: %v", err)
	}
	type runKey struct{}
	ctx, cancel := context.WithCancel(context.WithValue(t.Context(), runKey{}, "run-id"))
	defer cancel()
	if _, err := pipe.Run(ctx, map[string]any{"name": "doc-sink"}, nil); err != nil {
		t.Fatalf("Run: %v", err)
	}

	sink.mu.Lock()
	defer sink.mu.Unlock()
	if len(sink.contexts) != 1+len(sink.events) {
		t.Fatal("missing run context on progress events")
	}
	cancel()
	for _, observed := range sink.contexts {
		if observed.Value(runKey{}) != "run-id" || observed.Err() != context.Canceled {
			t.Fatal("progress sink lost request scope or cancellation")
		}
	}
	if !sink.totalSet || sink.total != 3 {
		t.Fatalf("OnComponentTotal = (%d, set=%v), want 3", sink.total, sink.totalSet)
	}
	if len(sink.events) == 0 {
		t.Fatal("expected progress events, got none")
	}
	seen := map[string]bool{}
	for _, ev := range sink.events {
		if ev.TaskID != "task-sink" {
			t.Fatalf("event TaskID = %q, want task-sink", ev.TaskID)
		}
		if ev.DocumentID != "doc-sink" {
			t.Fatalf("event DocumentID = %q, want doc-sink", ev.DocumentID)
		}

		seen[ev.Component] = true
	}
	for _, want := range []string{"a", "b"} {
		if !seen[want] {
			t.Fatalf("expected progress event for component %q, seen=%v", want, seen)
		}
	}
}

// =============================================================================
// cleanupCheckpoint — direct unit test
// =============================================================================

func TestCleanupCheckpoint_DeletesStoreAndClearsTracker(t *testing.T) {
	mr := miniredis.RunT(t)
	client := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { client.Close() })

	store := newMemCheckpointStore()
	if err := store.Set(context.Background(), "cp-1", []byte("data")); err != nil {
		t.Fatalf("store.Set: %v", err)
	}
	tracker := canvas.NewRunTrackerWithClient(client, time.Hour)
	if err := tracker.AttachInterrupt(context.Background(), "cp-1", "interrupt-1"); err != nil {
		t.Fatalf("AttachInterrupt: %v", err)
	}

	p := &Pipeline{}
	p.cleanupCheckpoint(context.Background(), store, tracker, "cp-1")

	if store.deleteCount() != 1 {
		t.Fatalf("store.Delete was not called")
	}
	id, ok, err := tracker.GetInterruptID(context.Background(), "cp-1")
	if err != nil {
		t.Fatalf("GetInterruptID: %v", err)
	}
	if ok && id != "" {
		t.Fatalf("interrupt id should be cleared, got %q", id)
	}
}

// =============================================================================
// runPlain — tracker integration with miniredis
// =============================================================================

func TestRunPlain_WithTracker_Success(t *testing.T) {
	stage := &mockCanvasStage{output: map[string]any{"result": "ok"}}
	const name = "p.RunPlainSuccess"
	runtime.MustRegister(name, runtime.CategoryIngestion,
		func(_ string, _ map[string]any) (runtime.Component, error) { return stage, nil },
		runtime.Metadata{Version: "1.0.0"})

	mr := miniredis.RunT(t)
	client := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { client.Close() })
	tracker := canvas.NewRunTrackerWithClient(client, time.Hour)

	pipe, err := NewPipelineFromDSL([]byte(`{
		"dsl": {
			"components": {
				"begin": {"obj": {"component_name": "Begin", "params": {}}, "downstream": ["a"]},
				"a": {"obj": {"component_name": "`+name+`", "params": {}}, "upstream": ["begin"]}
			},
			"path": ["begin", "a"],
			"graph": {"nodes": []}
		}
	}`), "task-tracker-ok", WithRunTracker(tracker))
	if err != nil {
		t.Fatalf("NewPipelineFromDSL: %v", err)
	}

	_, err = pipe.Run(context.Background(), map[string]any{"name": "doc"}, nil)
	if err != nil {
		t.Fatalf("Run: %v", err)
	}
}

func TestRunPlain_WithTracker_Error(t *testing.T) {
	const name = "p.RunPlainErr"
	runtime.MustRegister(name, runtime.CategoryIngestion,
		func(_ string, _ map[string]any) (runtime.Component, error) { return &errCanvasStage{}, nil },
		runtime.Metadata{Version: "1.0.0"})

	mr := miniredis.RunT(t)
	client := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { client.Close() })
	tracker := canvas.NewRunTrackerWithClient(client, time.Hour)

	pipe, err := NewPipelineFromDSL([]byte(`{
		"dsl": {
			"components": {
				"begin": {"obj": {"component_name": "Begin", "params": {}}, "downstream": ["err"]},
				"err": {"obj": {"component_name": "`+name+`", "params": {}}, "upstream": ["begin"]}
			},
			"path": ["begin", "err"],
			"graph": {"nodes": []}
		}
	}`), "task-tracker-err", WithRunTracker(tracker))
	if err != nil {
		t.Fatalf("NewPipelineFromDSL: %v", err)
	}

	_, err = pipe.Run(context.Background(), map[string]any{"name": "doc"}, nil)
	if err == nil {
		t.Fatal("expected stage error, got nil")
	}
}

func TestPipelineRunOverrideParamsIsolation(t *testing.T) {
	pipe, err := NewPipelineFromDSL([]byte(`{
        "components":{
            "begin":{"obj":{"component_name":"Begin","params":{}},"downstream":["stage"]},
            "stage":{"obj":{"component_name":"Tokenizer","params":{"embedding_model":"saved","nested":[{"value":"saved"}]}},"upstream":["begin"]}
        },
        "path":["begin","stage"],"graph":{"nodes":[]}
    }`), "task-override")
	if err != nil {
		t.Fatal(err)
	}
	pipe.WithComponentFactory(func(name string, params map[string]any) (runtime.Component, error) {
		if name == "Begin" {
			return &mockCanvasStage{}, nil
		}
		choice := params["embedding_model"].(string)
		nested := params["nested"].([]any)[0].(map[string]any)
		marker := choice + ":" + nested["value"].(string)
		nested["value"] = "changed"
		if choice == "fail" {
			return nil, errors.New("factory failed")
		}
		return &factorySentinelStage{marker: marker}, nil
	})
	inputs := map[string]any{"name": "doc"}
	nested := map[string]any{"value": "request"}
	override := map[string]any{"stage": map[string]any{"embedding_model": "fail", "nested": []any{nested}}}
	if _, err := pipe.Run(t.Context(), inputs, override); err == nil || !strings.Contains(err.Error(), "factory failed") {
		t.Fatalf("factory error = %v", err)
	}
	if nested["value"] != "request" {
		t.Fatal("failed compile mutated overrides")
	}
	override["stage"].(map[string]any)["embedding_model"] = "temporary"
	for _, tt := range []struct {
		override map[string]any
		want     string
	}{{override, "temporary:request"}, {nil, "saved:saved"}, {nil, "saved:saved"}, {override, "temporary:request"}} {
		out, err := pipe.Run(t.Context(), inputs, tt.override)
		if err != nil {
			t.Fatal(err)
		}
		if got := out["stage"].(map[string]any)["marker"]; got != tt.want {
			t.Fatalf("marker = %v, want %v", got, tt.want)
		}
	}
	// An imported canvas can be reused concurrently with independent datasets.
	// Share the override map too: only the compiled stage may mutate its copy.
	t.Run("concurrent", func(t *testing.T) {
		for i := range 8 {
			t.Run(fmt.Sprint(i), func(t *testing.T) {
				t.Parallel()
				params, want := override, "temporary:request"
				if i%2 == 0 {
					params, want = nil, "saved:saved"
				}
				out, err := pipe.Run(t.Context(), inputs, params)
				if err != nil {
					t.Fatal(err)
				}
				if got := out["stage"].(map[string]any)["marker"]; got != want {
					t.Fatalf("marker = %v, want %v", got, want)
				}
			})
		}
	})
	if nested["value"] != "request" {
		t.Fatal("concurrent runs mutated overrides")
	}
}

func TestDocumentParametersWarnOnStaleNodes(t *testing.T) {
	core, entries := observer.New(zap.WarnLevel)
	original := common.Logger
	common.Logger = zap.New(core)
	t.Cleanup(func() { common.Logger = original })

	const dsl = `{"components":{"parse":{"obj":{"component_name":"Parser","params":{}}}}}`
	settings := map[string]any{"llm_id": "secret", "table_column_mode": "auto", "parse": map[string]any{}}
	if _, err := ResolveDocumentParameters(dsl, settings, ""); err != nil || entries.Len() != 0 {
		t.Fatal("valid configuration warned", err, entries.Len())
	}
	settings["private-title"] = map[string]any{"body": "secret"}
	settings["Parser:removed"] = map[string]any{}
	params, err := ResolveDocumentParameters(dsl, settings, "")
	if err != nil || len(params.Overrides) != 0 || entries.Len() != 1 {
		t.Fatal(err, params.Overrides, entries.Len())
	}
	entry := entries.All()[0]
	if !reflect.DeepEqual(entry.ContextMap(), map[string]any{"count": int64(2)}) || strings.Contains(entry.Message, "secret") || strings.Contains(entry.Message, "private-title") {
		t.Fatal("unexpected fields in pipeline diagnostic", entry)
	}
}

func TestDocumentParametersReplaceTopLevelOnly(t *testing.T) {
	const original = `{"dsl":{"components":{
 "begin":{"obj":{"component_name":"Begin","params":{}},"downstream":["parser_0"]},
 "parser_0":{"obj":{"component_name":"Parser","params":{"pdf":{"parse_method":"naive","output_format":"one"},"doc":{"output_format":"one"}}},"upstream":["begin"],"downstream":["sink"]},
 "sink":{"obj":{"component_name":"Tokenizer","params":{"other":[2,3]}},"upstream":["parser_0"]}
 },"path":[],"graph":{"nodes":[]}}}`
	pdf := map[string]any{"output_format": "two"}
	patch := map[string]any{"parser_0": map[string]any{"pdf": pdf, "docx": map[string]any{"output_format": "one"}}, "metadata": false, "llm_id": "unused", "other-node": 123}
	resolved, err := ResolveDocumentParameters(original, patch, "")
	if err != nil || len(resolved.Overrides) != 1 {
		t.Fatal(resolved, err)
	}
	var stored map[string]any
	if err = json.Unmarshal([]byte(resolved.Snapshot), &stored); err != nil {
		t.Fatal(err)
	}
	components := stored["dsl"].(map[string]any)["components"].(map[string]any)
	want := map[string]any{"pdf": pdf, "doc": map[string]any{"output_format": "one"}, "docx": map[string]any{"output_format": "one"}}
	if got := components["parser_0"].(map[string]any)["obj"].(map[string]any)["params"]; !reflect.DeepEqual(got, want) {
		t.Fatal(got)
	}
	pipe, err := NewPipelineFromDSL([]byte(original), "doc-override")
	if err != nil {
		t.Fatal(err)
	}
	called := false
	pipe.WithComponentFactory(func(name string, params map[string]any) (runtime.Component, error) {
		if name == "Parser" {
			called = true
			if !reflect.DeepEqual(params, want) {
				t.Fatalf("factory parameters=%#v", params)
			}
			params["pdf"].(map[string]any)["output_format"] = "changed"
		}
		return &mockCanvasStage{output: map[string]any{"x": true}}, nil
	})
	if _, err = pipe.Run(t.Context(), map[string]any{"name": "example"}, resolved.Overrides); err != nil || !called {
		t.Fatal("component override", called, err)
	}
	if pdf["output_format"] != "two" || pipe.canvas.Components["parser_0"].Obj.Params["pdf"].(map[string]any)["output_format"] != "one" {
		t.Fatal("mutated source")
	}
	for _, invalid := range []map[string]any{{"begin": map[string]any{}}, {"sink": false}, {"parser_0": map[string]any{"outputs": map[string]any{}}}} {
		if _, err := ResolveDocumentParameters(original, invalid, ""); err == nil {
			t.Fatal("accepted", invalid)
		}
	}
}

func TestDocumentParametersBindChatAndReplaceColumnRoles(t *testing.T) {
	const source = `{"components":{
 "P":{"obj":{"component_name":"Parser","params":{"spreadsheet":{"output_format":"json","column_mode":"manual","column_names":["old"],"column_roles":{"old":"indexing"}}}}},
 "E":{"obj":{"component_name":"Extractor","params":{"auto_questions":2,"llm_id":""}}},
 "named":{"obj":{"component_name":"Extractor","params":{"llm_id":"selected"}}}
 }}`
	value, err := ResolveDocumentParameters(source, map[string]any{"table_column_mode": "auto", "table_column_roles": map[string]any{"city": "metadata"}}, "tenant")
	if err != nil {
		t.Fatal(err)
	}
	if value.Spreadsheet["column_mode"] != "auto" || value.Spreadsheet["column_names"] != nil || !reflect.DeepEqual(value.Spreadsheet["column_roles"], map[string]any{"city": "metadata"}) {
		t.Fatal(value.Spreadsheet)
	}
	if value.Overrides["E"].(map[string]any)["llm_id"] != "tenant" || value.Overrides["named"] != nil {
		t.Fatal(value.Overrides)
	}
	replay, err := ResolveDocumentParameters(value.Snapshot, nil, "")
	if err != nil || len(replay.Overrides) != 0 || replay.Snapshot != value.Snapshot || !reflect.DeepEqual(replay.Spreadsheet, value.Spreadsheet) {
		t.Fatal(replay, err)
	}
}

func TestDocumentParametersPromoteOnlyTableInputs(t *testing.T) {
	const source = `{"components":{
 "P":{"downstream":["sink"],"obj":{"component_name":"Parser","params":{"pdf":{"parse_method":"deepdoc","output_format":"json"},"spreadsheet":{"output_format":"html"}}}},
 "sink":{"obj":{"component_name":"TableChunker","params":{}}}
 }}`
	config := map[string]any{"P": map[string]any{"setups": map[string]any{"pdf": map[string]any{"output_format": "markdown"}}}, "table_column_mode": "manual", "table_column_roles": map[string]any{"id": "metadata"}}
	for _, kind := range []string{"QAChunker", "TableChunker", "TokenChunker"} {
		dsl := strings.Replace(source, "TableChunker", kind, 1)
		baseline, err := ResolveDocumentParameters(dsl, nil, "")
		if err != nil || baseline.Spreadsheet != nil || baseline.Snapshot != dsl {
			t.Fatal("unconfigured HTML changed", kind, err)
		}
		actual, err := ResolveDocumentParameters(dsl, config, "")
		if err != nil {
			t.Fatal(err)
		}
		patch := actual.Overrides["P"].(map[string]any)
		if !reflect.DeepEqual(patch["pdf"], map[string]any{"output_format": "markdown"}) || patch["setups"] != nil {
			t.Fatal("legacy document settings lost", patch)
		}
		if kind != "TableChunker" {
			if actual.Spreadsheet != nil || patch["spreadsheet"] != nil {
				t.Fatal("changed non-table input", kind)
			}
			continue
		}
		if actual.Spreadsheet["output_format"] != "json" || !reflect.DeepEqual(actual.Spreadsheet["column_roles"], config["table_column_roles"]) {
			t.Fatal("missing column projection", actual)
		}
		replay, err := ResolveDocumentParameters(actual.Snapshot, nil, "")
		if err != nil || len(replay.Overrides) != 0 || !reflect.DeepEqual(replay.Spreadsheet, actual.Spreadsheet) {
			t.Fatal("cannot replay projected sheet", replay, err)
		}
	}
	for _, method := range []string{"TCADP", " tcadp parser ", "TCADP_PARSER"} {
		dsl := strings.Replace(source, `"html"`, `"html","parse_method":"`+method+`"`, 1)
		actual, err := ResolveDocumentParameters(dsl, config, "")
		if err != nil || actual.Spreadsheet != nil {
			t.Fatal("changed external reader", method, err)
		}
	}
	for _, bad := range []any{[]any{}, map[string]any{"outputs": map[string]any{}}} {
		if _, err := ResolveDocumentParameters(source, map[string]any{"P": map[string]any{"setups": bad}}, ""); err == nil {
			t.Fatal("accepted invalid parser setup")
		}
	}
}

type failingBoundaryStore struct {
	canvas.CheckPointStore
	operation string
}

func (s failingBoundaryStore) Get(ctx context.Context, id string) ([]byte, bool, error) {
	if s.operation == "read" {
		return nil, false, errors.New("injected checkpoint read failure")
	}
	return s.CheckPointStore.Get(ctx, id)
}
func (s failingBoundaryStore) Set(ctx context.Context, id string, b []byte) error {
	if s.operation == "write" {
		return errors.New("injected checkpoint write failure")
	}
	return s.CheckPointStore.Set(ctx, id, b)
}
func (s failingBoundaryStore) Delete(ctx context.Context, id string) error {
	if s.operation == "delete" {
		return errors.New("injected checkpoint delete failure")
	}
	return s.CheckPointStore.Delete(ctx, id)
}

func TestPipelineRunResumableDefinitionAndOverrides(t *testing.T) {
	const dsl = `{"components":{
 "begin":{"obj":{"component_name":"Begin","params":{}},"downstream":["input"]},
 "input":{"obj":{"component_name":"Parser","params":{"pdf":{"remove_toc":false}}},"upstream":["begin"],"downstream":["output"]},
 "output":{"obj":{"component_name":"Tokenizer","params":{}},"upstream":["input"]}
 },"path":["begin","input","output"],"graph":{"nodes":[]}}`
	for _, mode := range []string{"equivalent", "hidden-default", "override", "legacy", "expired", "read", "write", "delete", "canceled", "invalid-override"} {
		t.Run(mode, func(t *testing.T) {
			ctx := t.Context()
			server := miniredis.RunT(t)
			client := redis.NewClient(&redis.Options{Addr: server.Addr()})
			t.Cleanup(func() { _ = client.Close() })
			store := canvas.NewRedisCheckPointStoreWithClient(client, time.Minute)
			tracker := canvas.NewRunTrackerWithClient(client, time.Hour)
			first := &mockCanvasStage{output: map[string]any{"parsed": true}}
			last := &oneShotErrStage{mockCanvasStage: mockCanvasStage{output: map[string]any{"finished": true}}}
			const attempt = "one-attempt"
			run := func(ctx context.Context, src string, overrides map[string]any, cp canvas.CheckPointStore) error {
				pipe, err := NewPipelineFromDSL([]byte(src), "one-task", WithDocumentAttempt("doc", attempt), WithCheckPointStore(cp), WithRunTracker(tracker))
				if err != nil {
					t.Fatal(err)
				}
				pipe.WithComponentFactory(func(name string, _ map[string]any) (runtime.Component, error) {
					switch name {
					case "Begin":
						return &mockCanvasStage{}, nil
					case "Parser":
						return first, nil
					case "Tokenizer":
						return last, nil
					}
					return nil, fmt.Errorf("unexpected component %s", name)
				})
				_, err = pipe.Run(ctx, map[string]any{"name": "file"}, overrides)
				return err
			}
			overrides := map[string]any{"input": map[string]any{"pdf": map[string]any{"remove_toc": true}}}
			if err := run(ctx, dsl, overrides, store); err == nil || first.calls != 1 || last.attempts != 1 {
				t.Fatalf("first: %v, %d/%d", err, first.calls, last.attempts)
			}
			raw, ok, err := store.Get(ctx, attempt)
			if !ok || err != nil || len(raw) == 0 || server.TTL("agent:cp:"+attempt) != time.Minute {
				t.Fatalf("missing checkpoint: %v", err)
			}
			id, ok, err := tracker.GetInterruptID(ctx, attempt)
			if !ok || err != nil || id == "" {
				t.Fatalf("missing interrupt: %v", err)
			}
			src := dsl
			var next canvas.CheckPointStore = store
			replay := ctx
			want := 2
			switch mode {
			case "equivalent":
				var obj map[string]any
				if err := json.Unmarshal([]byte(dsl), &obj); err != nil {
					t.Fatal(err)
				}
				reordered, _ := json.Marshal(obj)
				src = string(reordered)
				want = 1
			case "hidden-default", "delete", "write":
				src = strings.Replace(dsl, "false", "true", 1)
				if mode != "hidden-default" {
					next = failingBoundaryStore{store, mode}
				}
			case "legacy":
				if err := store.Set(ctx, attempt, []byte("old unscoped payload")); err != nil {
					t.Fatal(err)
				}
			case "override":
				overrides = nil
			case "expired":
				server.FastForward(2 * time.Minute)
			case "read":
				next = failingBoundaryStore{store, "read"}
			case "invalid-override":
				overrides = map[string]any{"input": map[string]any{"bad": make(chan int)}}
			case "canceled":
				var cancel context.CancelFunc
				replay, cancel = context.WithCancel(ctx)
				cancel()
			}
			err = run(replay, src, overrides, next)
			after, exists, readErr := store.Get(ctx, attempt)
			restored, attached, idErr := tracker.GetInterruptID(ctx, attempt)
			if readErr != nil || idErr != nil {
				t.Fatalf("independent read: %v %v", readErr, idErr)
			}
			switch mode {
			case "read", "delete", "invalid-override":
				if err == nil || !exists || !reflect.DeepEqual(raw, after) || !attached || restored != id || first.calls != 1 {
					t.Errorf("lost previous boundary: %v %v %v %d", err, exists, attached, first.calls)
				}
				return
			case "write":
				if err == nil || exists || attached || last.attempts != 1 {
					t.Errorf("unexpected partial write: %v %v %v", err, exists, attached)
				}
				return
			case "canceled":
				if !errors.Is(err, context.Canceled) || exists || attached || first.calls != 1 {
					t.Errorf("cancellation: %v %v %v", err, exists, attached)
				}
				return
			}
			if err != nil || exists || attached || first.calls != want || last.attempts != 2 {
				t.Errorf("replay: %v, first=%d want=%d terminal=%d cp=%v interrupt=%v", err, first.calls, want, last.attempts, exists, attached)
			}
		})
	}
}

func TestResolveExtractorMetadata(t *testing.T) {
	dsl := `{"components":{"first":{"obj":{"component_name":"Extractor","params":{"enable_metadata":0}}},"Extractor:other":{"obj":{"component_name":"Parser","params":{}}},"second":{"obj":{"component_name":"Extractor","params":{"enable_metadata":1,"metadata":[{"key":"preserved"}]}}}}}`
	cfg := map[string]any{
		"enable_metadata":   true,
		"metadata":          []any{map[string]any{"key": "author", "type": "string"}},
		"built_in_metadata": []any{map[string]any{"key": "file_name"}, map[string]any{"key": "source"}},
	}
	selected, err := ResolveDocumentParameters(dsl, cfg, "registered")
	if err != nil {
		t.Fatal(err)
	}
	first := selected.Overrides["first"].(map[string]any)
	fields, ok := first["metadata"].([]any)
	if !ok || first["enable_metadata"] != 1 || first["llm_id"] != "registered" || len(fields) != 2 || fields[0].(map[string]any)["key"] != "author" || fields[1].(map[string]any)["key"] != "source" {
		t.Fatalf("effective config: %#v", first)
	}
	if selected.Overrides["Extractor:other"] != nil || selected.Overrides["second"].(map[string]any)["metadata"] != nil || !strings.Contains(selected.Snapshot, `"key":"author"`) || !strings.Contains(selected.Snapshot, `"key":"preserved"`) {
		t.Fatalf("snapshot: %s", selected.Snapshot)
	}
	fields[0].(map[string]any)["key"] = "edited"
	if cfg["metadata"].([]any)[0].(map[string]any)["key"] != "author" {
		t.Fatal("modified document snapshot")
	}
	cfg["enable_metadata"] = false
	off, err := ResolveDocumentParameters(dsl, cfg, "")
	if err != nil || len(off.Overrides) > 0 {
		t.Fatalf("disabled: %v %v", off, err)
	}
}
