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
	"strings"
	"testing"

	"multirag/internal/agent/runtime"
)

// TestDocsGenerator_Registered: the component is registered under
// its canonical name. The param check requires output_format and
// content; we provide a minimal valid params map.
func TestDocsGenerator_Registered(t *testing.T) {
	c, err := New("DocsGenerator", map[string]any{
		"output_format": "pdf",
		"content":       "Hello world",
	})
	if err != nil {
		t.Fatalf("New(DocsGenerator): %v", err)
	}
	if c.Name() != "DocsGenerator" {
		t.Errorf("Name=%q, want DocsGenerator", c.Name())
	}
	if c.Inputs() == nil {
		t.Error("Inputs() should be non-nil")
	}
	if c.Outputs() == nil {
		t.Error("Outputs() should be non-nil")
	}
}

func TestDocsGenerator_Invoke_HappyPath(t *testing.T) {
	c, err := New("DocsGenerator", map[string]any{
		"output_format": "txt",
		"content":       "Hello world",
		"filename":      "test",
	})
	if err != nil {
		t.Fatalf("New(DocsGenerator): %v", err)
	}
	out, err := c.Invoke(context.Background(), nil, nil)
	if err != nil || out["filename"] != "test.txt" || !strings.Contains(string(out["bytes"].([]byte)), "Hello world") || out["stored"] != false || out["download_info"] != nil {
		t.Fatalf("unexpected document: %v, %v", out, err)
	}
}

func TestDocGenerator_TemplateAndOverrides(t *testing.T) {
	node, err := New("DocGenerator", map[string]any{
		"output_format": "txt", "content": "Summary {writer@content}", "header": "Header",
		"footer": "old", "footer_text": "End", "add_timestamp": false, "include_download_info_in_content": true,
	})
	if err != nil {
		t.Fatal(err)
	}
	form := node.(*DocsGenerator).GetInputForm()["content"].(map[string]any)
	if form["name"] != "Content" || form["type"] != "line" || node.(*DocsGenerator).param.AsDict()["include_download_info_in_content"] != true {
		t.Fatalf("form=%v", form)
	}
	state := runtime.NewCanvasState("run", "canvas")
	state.SetVar("writer", "content", "<think>private</think>visible")
	ctx := runtime.WithState(context.Background(), state)
	for _, tc := range []struct {
		inputs map[string]any
		want   string
	}{
		{map[string]any{"query": "unused"}, "Summary visible"},
		{map[string]any{"content": "other {{writer@content}}"}, "other visible"},
	} {
		out, err := node.Invoke(ctx, nil, tc.inputs)
		if err != nil || string(out["bytes"].([]byte)) != "Header\n\n"+tc.want+"\nEnd" {
			t.Fatalf("output=%v err=%v", out, err)
		}
	}
	for _, input := range []string{"{missing@content}", "<think>private", "<think>secret</think>"} {
		if out, err := node.Invoke(ctx, nil, map[string]any{"content": input}); err == nil || out != nil {
			t.Fatalf("unexpected success %v", out)
		}
	}
}

func TestDocGenerator_RuntimeFallback(t *testing.T) {
	node, err := New("DocGenerator", map[string]any{"output_format": "txt", "add_timestamp": false})
	if err != nil {
		t.Fatal(err)
	}
	for _, key := range []string{"content", "query", "output", "text"} {
		out, err := node.Invoke(context.Background(), nil, map[string]any{key: "report"})
		if err != nil || string(out["bytes"].([]byte)) != "\nreport" {
			t.Fatalf("%s: output=%v err=%v", key, out, err)
		}
	}
	if out, err := node.Invoke(context.Background(), nil, map[string]any{"content": "  "}); err == nil || out != nil {
		t.Fatalf("empty content generated %v", out)
	}
}
