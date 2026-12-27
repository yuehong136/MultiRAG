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
	"reflect"
	"testing"

	"multirag/internal/agent/runtime"
)

func TestCompile_OverrideParams(t *testing.T) {
	captured := map[string]map[string]any{} // component_name -> params received by factory
	factory := func(name string, params map[string]any) (runtime.Component, error) {
		captured[name] = params
		return &stubComponent{params: params}, nil
	}

	dsl := &Canvas{
		Components: map[string]CanvasComponent{
			"parser_0": {
				Obj: CanvasComponentObj{
					ComponentName: "Parser",
					Params: map[string]any{
						"pdf": map[string]any{"output_format": "one", "parse_method": "naive"},
						"doc": map[string]any{"output_format": "one"},
					},
				},
				Upstream:   []string{},
				Downstream: []string{"sink_0"},
			},
			"sink_0": {
				Obj: CanvasComponentObj{
					ComponentName: "Sink",
					Params:        map[string]any{"name": "sink"},
				},
				Upstream:   []string{"parser_0"},
				Downstream: []string{},
			},
		},
		Path: []string{"parser_0", "sink_0"},
	}

	// Override is keyed by cpnID. Only "parser_0" is present, so its
	// "pdf" entry is fully replaced (parse_method dropped) and "docx" is
	// injected; "doc" survives from the base. "sink_0" is absent and must
	// keep its base params untouched.
	override := map[string]any{
		"parser_0": map[string]any{
			"pdf": map[string]any{
				"output_format": "two",
			},
			"docx": map[string]any{
				"output_format": "one",
			},
		},
	}

	ctx := WithComponentFactory(context.Background(), factory)
	if _, err := Compile(ctx, dsl, WithOverrideParams(override)); err != nil {
		t.Fatalf("Compile: %v", err)
	}

	want := map[string]any{
		"pdf":  map[string]any{"output_format": "two"},
		"doc":  map[string]any{"output_format": "one"},
		"docx": map[string]any{"output_format": "one"},
	}
	if !reflect.DeepEqual(captured["Parser"], want) {
		t.Errorf("Parser params = %#v, want %#v", captured["Parser"], want)
	}
	if !reflect.DeepEqual(captured["Sink"], map[string]any{"name": "sink"}) {
		t.Errorf("unexpected Sink params: %#v", captured["Sink"])
	}

	for _, invalid := range []map[string]any{{"absent": map[string]any{}}, {"parser_0": "wrong-type"}} {
		if _, err := Compile(ctx, dsl, WithOverrideParams(invalid)); err == nil {
			t.Errorf("invalid overrides accepted: %#v", invalid)
		}
	}
}
