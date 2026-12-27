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
	"testing"

	"multirag/internal/agent/canvas"
	"multirag/internal/agent/runtime"
)

// TestMessage_ResolveTemplate asserts the canonical {{sys.x}} substitution
// flow: a state with sys.query="world" and a template "hello {{sys.query}}"
// must resolve to "hello world". streamed_chunks must NOT be set when
// stream=false.
func TestMessage_ResolveTemplate(t *testing.T) {
	c, _ := NewMessageComponent(nil)
	state := canvas.NewCanvasState("run-1", "task-1")
	state.Sys["query"] = "world"
	ctx := withStateForTest(context.Background(), state)

	out, err := c.Invoke(ctx, nil, map[string]any{
		"text":   "hello {{sys.query}}",
		"stream": false,
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	got, _ := out["content"].(string)
	if got != "hello world" {
		t.Errorf("content: got %q, want %q", got, "hello world")
	}
	if _, ok := out["streamed_chunks"]; ok {
		t.Errorf("streamed_chunks must not be present when stream=false, got %v", out["streamed_chunks"])
	}
}

// TestMessage_Stream confirms the Stream() contract: the returned channel
// receives the resolved content once and closes without a workflow marker.
func TestMessage_Stream(t *testing.T) {
	c, _ := NewMessageComponent(nil)
	state := canvas.NewCanvasState("run-2", "task-2")
	state.Sys["query"] = "alice"
	ctx := withStateForTest(context.Background(), state)

	ch, err := c.Stream(ctx, nil, map[string]any{
		"text":   "hi {{sys.query}}",
		"stream": true,
	})
	if err != nil {
		t.Fatalf("Stream: %v", err)
	}
	ev, ok := <-ch
	if !ok {
		t.Fatal("expected at least one chunk on the channel, got none (channel closed early)")
	}
	if _, open := <-ch; open {
		t.Error("Stream channel should close after completion")
	}
	if got, _ := ev["content"].(string); got != "hi alice" {
		t.Errorf("chunk[content]: got %q, want %q", got, "hi alice")
	}
	if _, present := ev["streamed_chunks"]; present || ev["done"] != nil || ev["thinking"] != "" {
		t.Fatalf("unexpected message frame: %v", ev)
	}
}

// TestMessage_NoTemplate verifies the no-ref passthrough: a plain text
// without any {{...}} reference is returned verbatim.
func TestMessage_NoTemplate(t *testing.T) {
	c, _ := NewMessageComponent(nil)
	state := canvas.NewCanvasState("run-3", "task-3")
	ctx := withStateForTest(context.Background(), state)

	out, err := c.Invoke(ctx, nil, map[string]any{"text": "no refs here", "stream": false})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if got, _ := out["content"].(string); got != "no refs here" {
		t.Errorf("content: got %q, want %q", got, "no refs here")
	}
}

// withStateForTest is a thin alias for canvas.WithState kept for
// readability at the test call sites (also defined in begin_test.go).
// Same package → same symbol; defining it twice is a compile error,
// so the canonical declaration lives in begin_test.go.

func TestMessage_FormalizedContentFallback(t *testing.T) {
	c, _ := NewMessageComponent(nil)
	state := canvas.NewCanvasState("run-5", "task-5")
	ctx := withStateForTest(context.Background(), state)

	out, err := c.Invoke(ctx, nil, map[string]any{
		"formalized_content": "retrieved answer",
		"_created_time":      "2026-07-15T00:00:00Z",
		"_elapsed_time":      0.01,
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if got, _ := out["content"].(string); got != "retrieved answer" {
		t.Errorf("content: got %q, want %q", got, "retrieved answer")
	}
}
func TestMessage_SingleStringFallback(t *testing.T) {
	c, _ := NewMessageComponent(nil)
	state := canvas.NewCanvasState("run-6", "task-6")
	ctx := withStateForTest(context.Background(), state)

	out, err := c.Invoke(ctx, nil, map[string]any{
		"value":         "single upstream text",
		"_elapsed_time": 0.01,
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if got, _ := out["content"].(string); got != "single upstream text" {
		t.Errorf("content: got %q, want %q", got, "single upstream text")
	}
}

func TestMessage_FallbackTreatsExcerptsAsLiteralData(t *testing.T) {
	c, _ := NewMessageComponent(nil)
	state := canvas.NewCanvasState("run", "task")
	state.SetSys("query", "private")
	ctx := withStateForTest(t.Context(), state)
	literal := "excerpt {sys.query} {{sys.query}}"
	for _, tc := range []struct {
		input map[string]any
		want  string
	}{
		{map[string]any{"formalized_content": literal, "other": "also present"}, literal},
		{map[string]any{"content": literal, "__cpn_id__": "model"}, literal},
		{map[string]any{"text": literal, "__cpn_id__": "model"}, literal},
		{map[string]any{"report": literal, "_created_time": "now", "voice": "ignore"}, literal},
		{map[string]any{"a": "one", "b": "two"}, ""},
		{map[string]any{"api_key": "ignore", "__cpn_id__": "node"}, ""},
	} {
		out, err := c.Invoke(ctx, nil, tc.input)
		if err != nil || out["content"] != tc.want {
			t.Fatalf("fallback=%v; error=%v", out, err)
		}
	}
	configured, _ := NewMessageComponent(map[string]any{"content": "saved"})
	out, err := configured.Invoke(ctx, nil, map[string]any{"formalized_content": literal, "__cpn_id__": "search"})
	if err != nil || out["content"] != "saved" {
		t.Fatal(out, err)
	}
}

func TestMessageRendersStructuredHistoryAndEmptyDownloads(t *testing.T) {
	state := canvas.NewCanvasState("message", "task")
	state.SetSys("history", []string{"user: <甲>", "assistant: {{sys.secret}}"})
	state.SetSys("secret", "must not appear")
	state.SetVar("previous", "structured", map[string]any{"ready": false, "id": 0})
	node, err := NewMessageComponent(map[string]any{"text": "{{sys.history}} | {{previous@structured}} | {{sys.absent}}!"})
	if err != nil {
		t.Fatal(err)
	}
	out, err := node.Invoke(withStateForTest(t.Context(), state), nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	if out["content"] != "[\"user: <甲>\",\"assistant: {{sys.secret}}\"] | {\"id\":0,\"ready\":false} | !" {
		t.Fatal(out)
	}
	if items, ok := out["downloads"].([]map[string]any); !ok || items == nil || len(items) != 0 {
		t.Fatalf("downloads: %#v", out["downloads"])
	}
}

func TestMessagePrefersScopedCanvasOutput(t *testing.T) {
	c, _ := NewMessageComponent(nil)
	ctx := withStateForTest(t.Context(), canvas.NewCanvasState("run", "task"))
	var model, rendered []string
	ctx = runtime.WithMessageEmitter(ctx, func(text, thinking string) error {
		if thinking != "" {
			t.Fatal("unexpected thinking")
		}
		model = append(model, text)
		return nil
	})
	input := map[string]any{"content": "tick"}
	if _, err := c.Invoke(ctx, nil, input); err != nil {
		t.Fatal(err)
	}
	scoped := runtime.WithCanvasMessageEmitter(ctx, func(message map[string]any) error {
		rendered = append(rendered, message["content"].(string))
		delete(message, "content")
		return nil
	})
	for range 3 {
		out, err := c.Invoke(scoped, nil, input)
		if err != nil || out["content"] != "tick" {
			t.Fatal(out, err)
		}
	}
	if len(rendered) != 3 || len(model) != 1 || model[0] != "tick" {
		t.Fatal(rendered, model)
	}
	if _, err := c.Invoke(runtime.WithCanvasMessageEmitter(ctx, func(map[string]any) error { return context.Canceled }), nil, input); err != context.Canceled {
		t.Fatal(err)
	}
}
