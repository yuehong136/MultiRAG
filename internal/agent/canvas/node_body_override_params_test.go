//
//  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
//
//  Licensed under the Apache License, Version 2.0 (the "License");
//  you may not use this file except in the License.
//  You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
//  Unless required by applicable law or agreed to in writing, software
//  distributed under the License is distributed on an "AS IS" BASIS,
//  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//  See the License for the specific language governing permissions and
//  limitations under the License.

package canvas

import (
	"context"
	"errors"
	"reflect"
	"testing"

	"gorm.io/gorm"
	"multirag/internal/agent/runtime"
)

type stubComponent struct {
	params map[string]any
}

func (s *stubComponent) Invoke(_ context.Context, _ *gorm.DB, in map[string]any) (map[string]any, error) {
	return in, nil
}

func TestBuildNodeBody_OverrideParams(t *testing.T) {
	captured := map[string]any{}
	factory := func(name string, params map[string]any) (runtime.Component, error) {
		captured = params
		return &stubComponent{params: params}, nil
	}

	baseParams := map[string]any{
		"pdf":       map[string]any{"output_format": "one", "parse_method": "naive"},
		"doc":       map[string]any{"output_format": "one"},
		"formats":   []any{"a", "b"},
		"enabled":   true,
		"threshold": 1,
	}
	// Run-level override is keyed by cpnID. For "cpn-parser": the whole
	// "pdf" entry is replaced (parse_method is dropped), and a new "docx"
	// entry is injected. "doc" is untouched because it is absent from the
	// override. The entry for a different cpnID must not leak in.
	override := map[string]any{
		"cpn-parser": map[string]any{
			"formats":   []any{"x"},
			"enabled":   false,
			"threshold": 0,
			"pdf": map[string]any{
				"output_format": "detailed",
			},
			"docx": map[string]any{
				"output_format": "one",
			},
		},
		"cpn-other": map[string]any{
			"pdf": map[string]any{
				"output_format": "should-not-apply",
			},
		},
	}

	ctx := WithComponentFactory(context.Background(), factory)
	ctx = withOverrideParams(ctx, override)

	body, err := buildNodeBody(ctx, "cpn-parser", "Parser", baseParams)
	if err != nil {
		t.Fatalf("buildNodeBody: %v", err)
	}
	if _, err := body(context.Background(), map[string]any{"x": 1}); err != nil {
		t.Fatalf("body: %v", err)
	}

	want := map[string]any{
		"pdf":       map[string]any{"output_format": "detailed"},
		"doc":       map[string]any{"output_format": "one"},
		"docx":      map[string]any{"output_format": "one"},
		"formats":   []any{"x"},
		"enabled":   false,
		"threshold": 0,
	}
	if !reflect.DeepEqual(captured, want) {
		t.Fatalf("params=%#v want=%#v", captured, want)
	}
}

func TestBuildNodeBody_OverrideParamsNilIsNoOp(t *testing.T) {
	captured := map[string]any{}
	factory := func(name string, params map[string]any) (runtime.Component, error) {
		captured = params
		return &stubComponent{params: params}, nil
	}
	baseParams := map[string]any{"name": "x"}

	ctx := WithComponentFactory(context.Background(), factory)
	body, err := buildNodeBody(ctx, "cpn", "Parser", baseParams)
	if err != nil {
		t.Fatalf("buildNodeBody: %v", err)
	}
	if _, err := body(context.Background(), map[string]any{}); err != nil {
		t.Fatalf("body: %v", err)
	}
	if !reflect.DeepEqual(captured, map[string]any{"name": "x"}) || !reflect.DeepEqual(captured, baseParams) {
		t.Fatalf("unexpected params=%#v base=%#v", captured, baseParams)
	}
}

func TestCompile_OverrideParamsIsolatedAfterFactoryFailure(t *testing.T) {
	base := map[string]any{"doc": map[string]any{"tags": []string{"base"}}}
	patch := map[string]any{"pdf": map[string]any{"tags": []string{"override"}}}
	graph := &Canvas{
		Components: map[string]CanvasComponent{
			"parser": {Obj: CanvasComponentObj{ComponentName: "Parser", Params: base}},
		},
		Path: []string{"parser"},
	}
	originalBase := runtime.CloneComponentParams(base)
	originalPatch := runtime.CloneComponentParams(patch)
	failure := errors.New("invalid parser settings")
	runs := 0
	ctx := WithComponentFactory(context.Background(), func(_ string, params map[string]any) (runtime.Component, error) {
		runs++
		for key, want := range map[string]string{"doc": "base", "pdf": "override"} {
			item, _ := params[key].(map[string]any)
			tags, _ := item["tags"].([]string)
			if len(tags) != 1 || tags[0] != want {
				t.Fatalf("run %d %s tags=%#v want %q", runs, key, tags, want)
			}
			tags[0] = "changed"
		}
		if runs == 1 {
			return nil, failure
		}
		return &stubComponent{params: params}, nil
	})
	option := WithOverrideParams(map[string]any{"parser": patch})
	if _, err := Compile(ctx, graph, option); !errors.Is(err, failure) {
		t.Fatalf("first compile: %v", err)
	}
	if _, err := Compile(ctx, graph, option); err != nil {
		t.Fatalf("second compile: %v", err)
	}
	if runs != 2 || !reflect.DeepEqual(base, originalBase) || !reflect.DeepEqual(patch, originalPatch) {
		t.Fatalf("factory runs=%d base=%#v override=%#v", runs, base, patch)
	}
}
