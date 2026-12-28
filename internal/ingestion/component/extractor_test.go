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
	"context"
	"errors"
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	eschema "github.com/cloudwego/eino/schema"

	"multirag/internal/agent/runtime"
	"multirag/internal/ingestion/component/schema"
)

// stubExtractorChatInvoker is the test seam for the package-level
// extractorChatInvoker. It records every call (for assertions) and
// returns canned responses configured per-test. Concurrent-safe so
// it can backstop concurrent test cases without rewriting.
type stubExtractorChatInvoker struct {
	mu sync.Mutex

	// responses is consumed in order; remaining entries are returned
	// as the wrap-error. tests set entries == call count they expect.
	responses []stubResponse

	// lastReq records the most recent call's request for inspection
	// (e.g. driver / model name resolved from the llm_id).
	lastReq  extractorChatRequest
	deadline time.Time
	calls    atomic.Int32
}

// stubResponse couples a Content value and an Err. tests populate
// either field — Err takes precedence over Content when non-nil.
type stubResponse struct {
	Prompt  string
	Content string
	Err     error
}

func (s *stubExtractorChatInvoker) Chat(ctx context.Context, req extractorChatRequest) (*extractorChatResponse, error) {
	s.calls.Add(1)
	s.mu.Lock()
	s.lastReq = req
	s.deadline, _ = ctx.Deadline()
	var resp stubResponse
	for i, candidate := range s.responses {
		if candidate.Prompt == "" || strings.Contains(req.Messages[0].Content, candidate.Prompt) {
			resp = candidate
			s.responses = append(s.responses[:i], s.responses[i+1:]...)
			break
		}
	}
	s.mu.Unlock()
	if resp.Err != nil {
		return nil, resp.Err
	}
	return &extractorChatResponse{Content: resp.Content}, nil
}

func (s *stubExtractorChatInvoker) Calls() int32 { return s.calls.Load() }

// withStubChatInvoker installs a stub invoker for the duration of
// the test and restores the production invoker on cleanup.
func withStubChatInvoker(t *testing.T, responses ...stubResponse) *stubExtractorChatInvoker {
	t.Helper()
	prev := defaultExtractorChatInvoker
	stub := &stubExtractorChatInvoker{responses: responses}
	SetExtractorChatInvoker(stub)
	t.Cleanup(func() {
		SetExtractorChatInvoker(prev)
	})
	return stub
}

// TestExtractorComponent_Registered verifies the init() registration
// is visible to the runtime registry (Phase 4 / API layer
// depends on this).
func TestExtractorComponent_Registered(t *testing.T) {
	factory, cat, md, ok := runtime.DefaultRegistry.Lookup("Extractor")
	if !ok {
		t.Fatal("Extractor not registered in runtime.DefaultRegistry")
	}
	if cat != runtime.CategoryIngestion {
		t.Errorf("category = %q, want %q", cat, runtime.CategoryIngestion)
	}
	if factory == nil {
		t.Error("factory is nil")
	}
	if md.Inputs == nil || len(md.Inputs) == 0 {
		t.Errorf("metadata.Inputs empty: %v", md.Inputs)
	}
	if md.Outputs == nil || len(md.Outputs) == 0 {
		t.Errorf("metadata.Outputs empty: %v", md.Outputs)
	}
	if _, has := md.Outputs["chunks"]; !has {
		t.Errorf("metadata.Outputs missing %q", "chunks")
	}
	if _, has := md.Outputs["output_format"]; !has {
		t.Errorf("metadata.Outputs missing %q", "output_format")
	}
}

// TestExtractorComponent_Invoke_HappyPath covers the per-chunk
// fan-out: two chunks in → two LLM calls → each chunk enriched
// with the field_name key.
func TestExtractorComponent_Invoke_HappyPath(t *testing.T) {
	withStubChatInvoker(t,
		stubResponse{Content: "answer for chunk 1"},
		stubResponse{Content: "answer for chunk 2"},
	)

	c := &ExtractorComponent{Param: schema.ExtractorParam{
		FieldName: "summary",
		LLMID:     "gpt-4o-mini",
		Prompt:    "Summarize:",
	}}
	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"chunks": []map[string]any{
			{"text": "first text"},
			{"text": "second text"},
		},
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}

	chunks, ok := out["chunks"].([]map[string]any)
	if !ok {
		t.Fatalf("chunks key missing or wrong shape: %T", out["chunks"])
	}
	if len(chunks) != 2 {
		t.Fatalf("chunks len = %d, want 2", len(chunks))
	}
	if chunks[0]["summary"] != "answer for chunk 1" {
		t.Errorf("chunk[0].summary = %v, want %q", chunks[0]["summary"], "answer for chunk 1")
	}
	if chunks[1]["summary"] != "answer for chunk 2" {
		t.Errorf("chunk[1].summary = %v, want %q", chunks[1]["summary"], "answer for chunk 2")
	}
	if out["output_format"] != "chunks" {
		t.Errorf("output_format = %v, want chunks", out["output_format"])
	}
}

// TestExtractorComponent_Invoke_LLMError verifies a mock LLM
// error is surfaced through Invoke with the component-name prefix
// so the upstream pipeline can attribute failures.
func TestExtractorComponent_Invoke_LLMError(t *testing.T) {
	failure := errors.New("HTTP 401 upstream llm unavailable")
	withStubChatInvoker(t,
		stubResponse{Err: failure},
	)

	c := &ExtractorComponent{Param: schema.ExtractorParam{
		FieldName: "summary",
		LLMID:     "gpt-4o-mini",
	}}
	_, err := c.Invoke(context.Background(), nil, map[string]any{
		"chunks": []map[string]any{{"text": "x"}},
	})
	if err == nil {
		t.Fatal("Invoke returned nil error")
	}
	if !strings.HasPrefix(err.Error(), "extractor:") {
		t.Errorf("error should be wrapped with 'extractor:' prefix, got %v", err)
	}
	if !errors.Is(err, failure) || strings.Contains(err.Error(), "upstream llm unavailable") {
		t.Errorf("error should chain underlying error, got %v", err)
	}
}

func TestExtractorComponent_Invoke_UnknownProvider(t *testing.T) {
	inv := &einoExtractorChatInvoker{}
	for _, driver := range []string{"", "dummy", "definitely-not-a-real-provider-xyz"} {
		resp, err := inv.Chat(t.Context(), extractorChatRequest{Driver: driver, ModelName: "anything"})
		if resp != nil || err == nil || !strings.Contains(err.Error(), driver) {
			t.Fatalf("driver %q returned %v, %v", driver, resp, err)
		}
	}
}

// TestExtractorComponent_Invoke_ParsesJSON verifies a JSON object
// response from the LLM is parsed into the chunk's field_name
// value (matching the python set_output contract).
func TestExtractorComponent_Invoke_ParsesJSON(t *testing.T) {
	withStubChatInvoker(t,
		stubResponse{Content: `{"answer": 42, "tags": ["a", "b"]}`},
	)

	c := &ExtractorComponent{Param: schema.ExtractorParam{
		FieldName: "extraction",
		Prompt:    "extract:",
	}}
	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"chunks": []map[string]any{{"text": "doc"}}},
	)
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	chunks := out["chunks"].([]map[string]any)
	got, ok := chunks[0]["extraction"].(map[string]any)
	if !ok {
		t.Fatalf("extraction should be parsed JSON object, got %T", chunks[0]["extraction"])
	}
	if got["answer"].(float64) != 42 {
		t.Errorf("answer = %v, want 42", got["answer"])
	}
	tags, _ := got["tags"].([]any)
	if len(tags) != 2 {
		t.Errorf("tags len = %d, want 2", len(tags))
	}
}

// TestExtractorComponent_Invoke_ParsesJSONInFence verifies the
// common LLM response shape — JSON wrapped in a markdown code
// fence — parses cleanly. Mirrors the behaviour the agent
// canvas applies (e.g. llm_retry_test.go matchOutputStructure).
func TestExtractorComponent_Invoke_ParsesJSONInFence(t *testing.T) {
	withStubChatInvoker(t,
		stubResponse{Content: "```json\n{\"summary\": \"hello\"}\n```"},
	)

	c := &ExtractorComponent{Param: schema.ExtractorParam{
		FieldName: "out",
	}}
	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"chunks": []map[string]any{{"text": "x"}}},
	)
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	got, ok := out["chunks"].([]map[string]any)[0]["out"].(map[string]any)
	if !ok {
		t.Fatalf("out should be parsed JSON object, got %T", out["chunks"].([]map[string]any)[0]["out"])
	}
	if got["summary"] != "hello" {
		t.Errorf("summary = %v, want hello", got["summary"])
	}
}

// TestExtractorComponent_Invoke_HandlesMalformedJSON verifies a
// non-JSON response surfaces as the raw string under the
// destination field — not an error. The python Extractor
// accepts whatever the LLM emits; downstream callers decide
// what to do with it.
func TestExtractorComponent_Invoke_HandlesMalformedJSON(t *testing.T) {
	withStubChatInvoker(t,
		stubResponse{Content: "this is not JSON at all"},
	)

	c := &ExtractorComponent{Param: schema.ExtractorParam{
		FieldName: "raw",
	}}
	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"chunks": []map[string]any{{"text": "x"}}},
	)
	if err != nil {
		t.Fatalf("Invoke returned error on non-JSON: %v", err)
	}
	got := out["chunks"].([]map[string]any)[0]["raw"]
	if got != "this is not JSON at all" {
		t.Errorf("raw = %v, want %q", got, "this is not JSON at all")
	}
}

// TestExtractorComponent_Invoke_TOCNotPorted asserts the
// field_name=="toc" branch is gated by a clear error so a future
// migration to the Go TOC generator doesn't accidentally fall
// through to chunk iteration.
func TestExtractorComponent_Invoke_TOCNotPorted(t *testing.T) {
	c := &ExtractorComponent{Param: schema.ExtractorParam{
		FieldName: "toc",
	}}
	_, err := c.Invoke(context.Background(), nil, map[string]any{
		"chunks": []map[string]any{{"text": "x"}}},
	)
	if err == nil {
		t.Fatal("expected error for field_name=toc, got nil")
	}
	if !strings.Contains(err.Error(), "toc") {
		t.Errorf("error should mention toc: %v", err)
	}
	if !strings.Contains(err.Error(), "not yet ported") {
		t.Errorf("error should call out parity gap: %v", err)
	}
}

// TestExtractorComponent_Invoke_NoChunksFastPath verifies the
// no-chunks input still produces a one-element chunks slice
// (mirrors python _invoke line 110 fallback).
func TestExtractorComponent_Invoke_NoChunksFastPath(t *testing.T) {
	withStubChatInvoker(t,
		stubResponse{Content: "single-shot answer"},
	)

	c := &ExtractorComponent{Param: schema.ExtractorParam{
		FieldName: "answer",
	}}
	out, err := c.Invoke(context.Background(), nil, map[string]any{})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	chunks, ok := out["chunks"].([]map[string]any)
	if !ok {
		t.Fatalf("chunks missing or wrong shape")
	}
	if len(chunks) != 1 {
		t.Fatalf("chunks len = %d, want 1", len(chunks))
	}
	if chunks[0]["answer"] != "single-shot answer" {
		t.Errorf("answer = %v, want %q", chunks[0]["answer"], "single-shot answer")
	}
}

func TestExtractorComponent_Invoke_JSONListInput(t *testing.T) {
	withStubChatInvoker(t,
		stubResponse{Content: "json chunk answer"},
	)

	c := &ExtractorComponent{Param: schema.ExtractorParam{
		FieldName: "answer",
	}}
	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"json": []map[string]any{{"text": "json payload chunk"}},
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	chunks, ok := out["chunks"].([]map[string]any)
	if !ok || len(chunks) != 1 {
		t.Fatalf("chunks malformed: %v", out["chunks"])
	}
	if chunks[0]["answer"] != "json chunk answer" {
		t.Errorf("answer = %v, want %q", chunks[0]["answer"], "json chunk answer")
	}
}

// TestExtractorComponent_Invoke_PerCallLLMIDOverride verifies an
// inputs["llm_id"] override wins over Param.LLMID and reaches
// the chat invoker verbatim (the per-call override is the
// explicit test seam for runtime reconfiguration).
func TestExtractorComponent_Invoke_PerCallLLMIDOverride(t *testing.T) {
	stub := withStubChatInvoker(t,
		stubResponse{Content: "ok"},
	)

	c := &ExtractorComponent{Param: schema.ExtractorParam{
		FieldName: "out",
		LLMID:     "static-llm",
	}}
	_, err := c.Invoke(context.Background(), nil, map[string]any{
		"llm_id": "override-llm",
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	stub.mu.Lock()
	defer stub.mu.Unlock()
	if stub.lastReq.ModelName != "override-llm" {
		t.Errorf("ModelName = %q, want override-llm", stub.lastReq.ModelName)
	}
}

// TestExtractorComponent_Invoke_CompositeLLMID verifies the
// composite "gpt-4o-mini@openai" form is split into driver and
// model before reaching the chat invoker. Matches the canonical
// composite llm_id convention used throughout the codebase
// (see internal/agent/component/llm_credentials.go:parseLLMIDParts).
func TestExtractorComponent_Invoke_CompositeLLMID(t *testing.T) {
	stub := withStubChatInvoker(t,
		stubResponse{Content: "ok"},
	)
	c := &ExtractorComponent{Param: schema.ExtractorParam{
		FieldName: "out",
		LLMID:     "gpt-4o-mini@openai",
	}}
	if _, err := c.Invoke(context.Background(), nil, map[string]any{}); err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	stub.mu.Lock()
	defer stub.mu.Unlock()
	if stub.lastReq.Driver != "openai" {
		t.Errorf("Driver = %q, want openai", stub.lastReq.Driver)
	}
	if stub.lastReq.ModelName != "gpt-4o-mini" {
		t.Errorf("ModelName = %q, want gpt-4o-mini", stub.lastReq.ModelName)
	}
}

// TestExtractorComponent_Invoke_ChunkIndexInError verifies the
// error message includes the failing chunk index so a long
// pipeline run surfaces which input document triggered the LLM
// failure (mirrors python's per-chunk progress call at line 105).
func TestExtractorComponent_Invoke_ChunkIndexInError(t *testing.T) {
	failure := errors.New("HTTP 422 chunk-1-boom")
	withStubChatInvoker(t,
		stubResponse{Content: "ok for chunk 0"},
		stubResponse{Err: failure},
	)
	c := &ExtractorComponent{Param: schema.ExtractorParam{
		FieldName: "out",
	}}
	_, err := c.Invoke(context.Background(), nil, map[string]any{
		"chunks": []map[string]any{
			{"text": "first"},
			{"text": "second"},
		},
	})
	if err == nil {
		t.Fatal("Invoke returned nil error")
	}
	if !strings.Contains(err.Error(), "chunk 1") {
		t.Errorf("error should mention chunk 1 (zero-indexed): %v", err)
	}
	if !errors.Is(err, failure) || strings.Contains(err.Error(), "chunk-1-boom") {
		t.Errorf("error should chain underlying error: %v", err)
	}
}

func TestExtractorComponent_NewExtractorComponent_ParamCheck(t *testing.T) {
	for _, bad := range []any{-1, 1.5, "two", true, nil} {
		if _, err := NewExtractorComponent(map[string]any{"auto_keywords": bad}); err == nil {
			t.Fatalf("invalid count accepted: %v", bad)
		}
	}
}

// TestExtractorComponent_NewExtractorComponent_Happy covers the
// parse path of every supported key; the param block coming out
// should round-trip cleanly through Invoke.
func TestExtractorComponent_NewExtractorComponent_Happy(t *testing.T) {
	withStubChatInvoker(t, stubResponse{Content: "ok"})
	c, err := NewExtractorComponent(map[string]any{
		"field_name":    "summary",
		"llm_id":        "openai/gpt-4o-mini",
		"system_prompt": "You are a precise summarizer.",
		"prompt":        "Summarize:",
	})
	if err != nil {
		t.Fatalf("NewExtractorComponent: %v", err)
	}
	if _, err := c.Invoke(context.Background(), nil, map[string]any{
		"chunks": []map[string]any{{"text": "x"}}},
	); err != nil {
		t.Fatalf("Invoke: %v", err)
	}
}

// TestExtractorComponent_InputsOutputs_NonEmpty is the shape
// assertion Phase 4's API endpoint relies on.
func TestExtractorComponent_InputsOutputs_NonEmpty(t *testing.T) {
	c := &ExtractorComponent{}
	ins := c.Inputs()
	outs := c.Outputs()
	if len(ins) == 0 {
		t.Error("Inputs() returned empty map")
	}
	if len(outs) == 0 {
		t.Error("Outputs() returned empty map")
	}
	if _, ok := outs["chunks"]; !ok {
		t.Errorf("Outputs() missing %q", "chunks")
	}
	if _, ok := outs["output_format"]; !ok {
		t.Errorf("Outputs() missing %q", "output_format")
	}
}

// TestSplitExtractorLLID covers the composite-id parser in
// isolation — keeps the matrix of edge cases at one call site
// so a regression is easy to attribute. The "@" separator is
// the canonical composite llm_id form used throughout the
// codebase (see internal/agent/component/llm_credentials.go).
func TestSplitExtractorLLID(t *testing.T) {
	cases := []struct {
		in           string
		wantModel    string
		wantProvider string
		wantOK       bool
	}{
		{"gpt-4o-mini@openai", "gpt-4o-mini", "openai", true},
		{"bare-model", "bare-model", "", false},
		{"org/model@rev@custom@OpenAI", "org/model@rev", "OpenAI", true},
		{"trailing@", "trailing", "", true},
		{"@leading", "", "leading", true},
		{"", "", "", false},
	}
	for _, tc := range cases {
		t.Run(tc.in, func(t *testing.T) {
			model, provider, ok := extractorDriverPair(tc.in)
			if ok != tc.wantOK {
				t.Errorf("ok = %v, want %v", ok, tc.wantOK)
			}
			if model != tc.wantModel {
				t.Errorf("model = %q, want %q", model, tc.wantModel)
			}
			if provider != tc.wantProvider {
				t.Errorf("provider = %q, want %q", provider, tc.wantProvider)
			}
		})
	}
}

// TestTryParseJSONObject covers the best-effort JSON parser
// independently of the LLM seam so its matrix of edge cases is
// easy to attribute.
func TestTryParseJSONObject(t *testing.T) {
	cases := []struct {
		name    string
		in      string
		wantOK  bool
		wantKey string // when wantOK=true, expected key in the parsed map
	}{
		{name: "object", in: `{"a":1}`, wantOK: true, wantKey: "a"},
		{name: "object with fence", in: "```json\n{\"a\":1}\n```", wantOK: true, wantKey: "a"},
		{name: "fence without json tag", in: "```\n{\"a\":1}\n```", wantOK: true, wantKey: "a"},
		{name: "plain string", in: "hello", wantOK: false},
		{name: "array", in: `[1,2]`, wantOK: false},
		{name: "empty object", in: `{}`, wantOK: false},
		{name: "empty", in: ``, wantOK: false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			parsed, ok := tryParseJSONObject(tc.in)
			if ok != tc.wantOK {
				t.Fatalf("ok = %v, want %v (got %v)", ok, tc.wantOK, parsed)
			}
			if ok && tc.wantKey != "" {
				if _, has := parsed[tc.wantKey]; !has {
					t.Errorf("parsed map missing %q: %v", tc.wantKey, parsed)
				}
			}
		})
	}
}

// TestExtractorComponent_ConcurrentInvoke verifies the chat
// invoker swap is safe under concurrent Invoke calls. This is
// the canary for SetExtractorChatInvoker and the package-level
// RWMutex contract — a data race here breaks race detector.
func TestExtractorComponent_ConcurrentInvoke(t *testing.T) {
	withStubChatInvoker(t,
		stubResponse{Content: "1"},
		stubResponse{Content: "2"},
		stubResponse{Content: "3"},
		stubResponse{Content: "4"},
	)
	c := &ExtractorComponent{Param: schema.ExtractorParam{
		FieldName: "out",
	}}
	chunks := []map[string]any{
		{"text": "a"}, {"text": "b"}, {"text": "c"}, {"text": "d"},
	}
	var wg sync.WaitGroup
	errs := make(chan error, len(chunks))
	for _, ck := range chunks {
		ck := ck
		wg.Add(1)
		go func() {
			defer wg.Done()
			_, err := c.Invoke(context.Background(), nil, map[string]any{
				"chunks": []map[string]any{ck},
			})
			if err != nil {
				errs <- err
			}
		}()
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		t.Errorf("Invoke error under concurrency: %v", err)
	}
}

// silence unused-import vet warnings for eschema in case the
// test file is built without the import ever being referenced
// (it currently isn't, but pinning the import keeps test-side
// imports honest if helpers move around in future revisions).
var _ = eschema.Message{}

func TestExtractorTagParameters(t *testing.T) {
	for _, bad := range []any{-1, 1.5, true, "2", nil} {
		if _, err := NewExtractorComponent(map[string]any{"auto_tags": bad}); err == nil {
			t.Fatalf("invalid auto_tags %v", bad)
		}
	}
	if _, err := NewExtractorComponent(map[string]any{"tag_file_id": 1}); err == nil {
		t.Fatal("numeric file id accepted")
	}
	node, err := NewExtractorComponent(map[string]any{"auto_tags": float64(3), "tag_file_id": " example "})
	if err != nil {
		t.Fatal(err)
	}
	p := node.(*ExtractorComponent).Param
	if p.AutoTags != 3 || p.TagFileID != "example" {
		t.Fatal(p)
	}
}

func TestExtractorPromptAliasesAndCallDeadline(t *testing.T) {
	stub := withStubChatInvoker(t)
	c, err := NewExtractorComponent(map[string]any{
		"field_name": "summary", "llm_id": "test@provider", "sys_prompt": "stored short",
		"prompts": []any{map[string]any{"content": "First user prompt"}},
	})
	if err != nil {
		t.Fatal(err)
	}
	if _, err = c.Invoke(t.Context(), nil, map[string]any{"sys_prompt": "run short"}); err != nil {
		t.Fatal(err)
	}
	if msg := stub.lastReq.Messages; len(msg) != 2 || msg[0].Content != "run short" || msg[1].Content != "First user prompt" {
		t.Errorf("runtime prompt mismatch: %v", msg)
	}
	if remain := time.Until(stub.deadline); remain < 9*time.Minute || remain > 10*time.Minute {
		t.Errorf("call budget %v", remain)
	}
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	if _, err = c.Invoke(ctx, nil, map[string]any{"sys_prompt": "run short", "system_prompt": "run long", "prompt": "override"}); err != nil {
		t.Fatal(err)
	}
	if msg := stub.lastReq.Messages; len(msg) != 2 || msg[0].Content != "run long" || msg[1].Content != "override" {
		t.Errorf("runtime priority: %v", msg)
	}
	if deadline, _ := ctx.Deadline(); !stub.deadline.Equal(deadline) {
		t.Fatalf("shorter deadline lost: %v", stub.deadline)
	}
	cancel()
	if _, err = c.Invoke(ctx, nil, nil); !errors.Is(err, context.Canceled) {
		t.Errorf("cancel lost: %v", err)
	}
}

func TestExtractorPromptSelection(t *testing.T) {
	messages := []any{map[string]any{"role": "assistant", "content": "previous"}, map[string]any{"role": "user", "content": "user text"}}
	for _, tc := range []struct {
		params         map[string]any
		system, prompt string
	}{
		{map[string]any{"prompts": messages, "sys_prompt": "short"}, "short", "user text"},
		{map[string]any{"prompts": "plain", "sys_prompt": "short", "system_prompt": ""}, "", "plain"},
		{map[string]any{"prompts": messages, "prompt": "", "sys_prompt": "short", "system_prompt": "long"}, "long", ""},
		{map[string]any{"prompts": []any{messages[0]}}, "", ""},
	} {
		tc.params["field_name"] = "summary"
		c, err := NewExtractorComponent(tc.params)
		if err != nil {
			t.Fatal(err)
		}
		p := c.(*ExtractorComponent).Param
		if p.SystemPrompt != tc.system || p.Prompt != tc.prompt {
			t.Fatalf("%#v got %q %q", tc.params, p.SystemPrompt, p.Prompt)
		}
	}
}

func TestExtractorSubstitutesOnlyTheTemplate(t *testing.T) {
	chunks := []map[string]any{{"text": "body {Other:x@chunks}"}, {"text": "second"}}
	for _, tc := range []struct{ prompt, want string }{
		{"read {Title:x@chunks}", "read body {Other:x@chunks}\n\nsecond"},
		{"read", "read\n\nbody {Other:x@chunks}"},
	} {
		got := buildExtractorMessages("", tc.prompt, getChunkText(chunks[0]), chunks)
		if len(got) != 1 || got[0].Content != tc.want {
			t.Errorf("template was expanded twice: %v", got)
		}
	}
}

// TestNewExtractorComponent_PromptsString verifies that a bare-string
// "prompts" (the shape emitted by the front-end graph.nodes form and
// the dsl/testdata templates) is normalized into Param.Prompt, mirroring
// Python agent/component/llm.py:119-120 which coerces a string prompts
// into [{"role":"user","content":prompts}]. Without this normalization
// the string form is silently dropped (the .([]any) assertion fails).
func TestNewExtractorComponent_PromptsString(t *testing.T) {
	withStubChatInvoker(t, stubResponse{Content: "ok"})
	comp, err := NewExtractorComponent(map[string]any{
		"field_name": "out",
		"prompts":    "Content: {TitleChunker:FlatMiceFix@chunks}",
	})
	if err != nil {
		t.Fatalf("NewExtractorComponent: %v", err)
	}
	ec := comp.(*ExtractorComponent)
	want := "Content: {TitleChunker:FlatMiceFix@chunks}"
	if ec.Param.Prompt != want {
		t.Errorf("Prompt = %q, want %q (string prompts should be normalized)", ec.Param.Prompt, want)
	}
}

// TestNewExtractorComponent_PromptsString_PromptWins verifies that
// "prompt" (string) still takes priority over a string-form "prompts"
// when both are present, matching the prompt>prompts precedence of
// the list-form path (TestNewExtractorComponent_PromptsArray_PromptWins).
func TestNewExtractorComponent_PromptsString_PromptWins(t *testing.T) {
	withStubChatInvoker(t, stubResponse{Content: "ok"})
	comp, err := NewExtractorComponent(map[string]any{
		"field_name": "out",
		"prompt":     "Direct prompt wins.",
		"prompts":    "Should be ignored.",
	})
	if err != nil {
		t.Fatalf("NewExtractorComponent: %v", err)
	}
	ec := comp.(*ExtractorComponent)
	if ec.Param.Prompt != "Direct prompt wins." {
		t.Errorf("Prompt = %q, want %q", ec.Param.Prompt, "Direct prompt wins.")
	}
}

func TestChunkFieldTemplatesAndVisibleAnswer(t *testing.T) {
	inv := withStubChatInvoker(t, stubResponse{Content: "front<think>secret</think> end"}, stubResponse{Content: "<think>unfinished"})
	node, err := NewExtractorComponent(map[string]any{"field_name": "out", "sys_prompt": "read {chunks}", "prompt": "{name}/{n}/{missing}"})
	if err != nil {
		t.Fatal(err)
	}
	rows := []map[string]any{{"text": "{name}", "name": "{n}", "n": 0}}
	got, err := node.Invoke(t.Context(), nil, map[string]any{"chunks": rows})
	if err != nil {
		t.Fatal(err)
	}
	msg := inv.lastReq.Messages
	if len(msg) != 2 || msg[0].Content != "read {name}" || msg[1].Content != "{n}/0/{missing}" || got["chunks"].([]map[string]any)[0]["out"] != "front end" {
		t.Errorf("%v %v", msg, got)
	}
	if _, err = node.Invoke(t.Context(), nil, map[string]any{"prompt": "empty {text} {chunks}"}); err != nil {
		t.Fatal(err)
	}
	if strings.TrimSpace(inv.lastReq.Messages[1].Content) != "empty" {
		t.Error(inv.lastReq.Messages)
	}
}

func TestExtractorRetryPolicy(t *testing.T) {
	for _, err := range []error{context.Canceled, context.DeadlineExceeded, errors.New("HTTP 400"), errors.New("HTTP 405"), errors.New("HTTP 404"), errors.New("invalid API key"), errors.New("no driver")} {
		if retryExtractorError(err) {
			t.Error("retried", err)
		}
	}
	if got := visibleExtractorAnswer("<think>a</think>mid<think>b</think>final output"); got != "final output" {
		t.Fatal(got)
	}
	synctest.Test(t, func(t *testing.T) {
		last := errors.New("503 private error")
		inv := withStubChatInvoker(t, stubResponse{Err: errors.New("after 400ms")}, stubResponse{Err: errors.New("HTTP 429")}, stubResponse{Err: errors.New("503")}, stubResponse{Err: last})
		start := time.Now()
		_, err := new(ExtractorComponent).call(t.Context(), nil, extractorInputs{}, "")
		if time.Since(start) != 14*time.Second || inv.Calls() != 4 || !errors.Is(err, last) || strings.Contains(err.Error(), "private") {
			t.Fatal(err, time.Since(start), inv.Calls())
		}
	})
}

func TestExtractorScopedMetadata(t *testing.T) {
	stub := withStubChatInvoker(t, stubResponse{Content: "<think>private</think>\n```json\n{\"owner\":[\"A，B\"],\"amount\":0,\"approved\":false,\"other\":\"unexpected\",\"file_name\":\"invented\"}\n```"})
	fields := []any{map[string]any{"key": "owner", "enum": []any{"A", "B"}}, map[string]any{"key": "amount", "type": "number"}, map[string]any{"key": "approved", "type": "boolean"}}
	c, err := NewExtractorComponent(map[string]any{"enable_metadata": true, "metadata": fields})
	if err != nil {
		t.Fatal(err)
	}
	old := map[string]any{"existing": "from parser"}
	source := []map[string]any{{"text": "row one", "metadata": old}, {"text": "row one"}, {"text": " "}}
	out, err := c.Invoke(t.Context(), nil, map[string]any{"chunks": source})
	if err != nil {
		t.Fatal(err)
	}
	if stub.Calls() != 1 || !strings.Contains(stub.lastReq.Messages[0].Content, "enum") {
		t.Fatal("metadata model call missing, duplicated, or missing schema")
	}
	rows := out["chunks"].([]map[string]any)
	for _, row := range rows[:2] {
		m, ok := row["metadata"].(map[string]any)
		if !ok || fmt.Sprint(m["owner"]) != "[A B]" || m["amount"] != float64(0) || m["approved"] != false || m["other"] != nil || m["file_name"] != nil {
			t.Fatalf("invalid extracted metadata: %#v", row)
		}
	}
	a, b := rows[0]["metadata"].(map[string]any), rows[1]["metadata"].(map[string]any)
	a["change"] = true
	if a["existing"] != "from parser" || b["existing"] != nil || b["change"] != nil || len(old) != 1 || rows[2]["metadata"] != nil {
		t.Fatal("metadata crossed chunk or input boundaries")
	}
}

func TestExtractorMetadataRejectsInvalidAndSkipsUnused(t *testing.T) {
	stub := withStubChatInvoker(t)
	for _, bad := range []map[string]any{
		{"enable_metadata": -1}, {"enable_metadata": "off"}, {"enable_metadata": 1, "metadata": []any{map[string]any{"type": "string"}}},
	} {
		if _, err := NewExtractorComponent(bad); err == nil {
			t.Fatalf("accepted %v", bad)
		}
	}
	for _, params := range []map[string]any{
		{"enable_metadata": 1}, {"enable_metadata": false, "metadata": []any{map[string]any{"key": "a"}}},
	} {
		c, err := NewExtractorComponent(params)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := c.Invoke(t.Context(), nil, map[string]any{"chunks": []map[string]any{{"text": "one"}}}); err != nil {
			t.Fatal(err)
		}
	}
	if stub.Calls() != 0 {
		t.Fatal("unused model call")
	}
	schema := []byte("private schema")
	key := metadataCacheKey("tenant", "model", schema, "secret")
	if strings.Contains(key, "secret") || strings.Contains(key, "tenant") || key == metadataCacheKey("x", "model", schema, "secret") || key == metadataCacheKey("tenant", "other", schema, "secret") || key == metadataCacheKey("tenant", "model", nil, "secret") || key == metadataCacheKey("tenant", "model", schema, "other") {
		t.Fatal("unscoped key")
	}
}

func TestExtractorMetadataFailureAndMalformedOutput(t *testing.T) {
	c, err := NewExtractorComponent(map[string]any{"enable_metadata": 1, "metadata": []any{map[string]any{"key": "a"}}})
	if err != nil {
		t.Fatal(err)
	}
	input := map[string]any{"chunks": []map[string]any{{"text": "original"}}}
	stub := withStubChatInvoker(t, stubResponse{Content: "invalid JSON"}, stubResponse{Err: errors.New("HTTP 400: private model detail")})
	out, err := c.Invoke(t.Context(), nil, input)
	if err != nil || out["chunks"].([]map[string]any)[0]["metadata"] != nil {
		t.Fatalf("unexpected result: %v %v", out, err)
	}
	out, err = c.Invoke(t.Context(), nil, input)
	if err == nil || strings.Contains(err.Error(), "private") || out != nil || stub.Calls() != 2 {
		t.Fatalf("provider error: %v %v", out, err)
	}
}
