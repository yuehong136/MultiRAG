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

package tool

import (
	"context"
	"encoding/json"
	"strings"
	"testing"
)

func TestWencai_StubsUnsupported(t *testing.T) {
	t.Parallel()

	cases := []struct {
		name string
		args string
	}{
		{
			name: "well-formed args",
			args: `{"query":"近期涨停股","page":1,"per_page":20}`,
		},
		{
			name: "minimal args",
			args: `{"query":"高股息低估值"}`,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			tool := NewWencaiTool()
			out, err := tool.InvokableRun(context.Background(), tc.args)
			if err == nil {
				t.Fatalf("expected error, got nil (out=%s)", out)
			}
			if !strings.Contains(err.Error(), "同花顺") {
				t.Errorf("err = %q, want to mention 同花顺", err.Error())
			}
			var env wencaiEnvelope
			if jerr := json.Unmarshal([]byte(out), &env); jerr != nil {
				t.Fatalf("output is not valid JSON: %v (raw=%s)", jerr, out)
			}
			if env.Error == "" {
				t.Errorf("env.Error = empty, want populated")
			}
			if !strings.Contains(env.Error, "同花顺") {
				t.Errorf("env.Error = %q, want to mention 同花顺", env.Error)
			}
		})
	}
}

func TestWencai_RejectsMalformedJSON(t *testing.T) {
	t.Parallel()

	tool := NewWencaiTool()
	_, err := tool.InvokableRun(context.Background(), `{not json`)
	if err == nil {
		t.Fatal("expected error for malformed JSON, got nil")
	}
	if !strings.Contains(err.Error(), "parse arguments") {
		t.Errorf("err = %q, want malformed arguments error", err.Error())
	}
}

func TestWencai_Info(t *testing.T) {
	node, err := NewWencaiNodeTool(nil)
	if err != nil || node.defaults.TopN != 10 || node.defaults.QueryType != "stock" {
		t.Fatalf("defaults: %v %v", node, err)
	}
	info, err := node.Info(t.Context())
	if err != nil || info.Name != "iwencai" {
		t.Fatalf("metadata: %v %v", info, err)
	}
	params, err := info.ParamsOneOf.ToJSONSchema()
	if err != nil || params.Properties.Len() != 1 || len(params.Required) != 1 || params.Required[0] != "query" {
		t.Fatalf("parameters: %v %v", params, err)
	}
	for _, args := range []string{`{}`, `{"query":"  "}`} {
		if result, err := node.InvokableRun(t.Context(), args); err != nil || result != `{"report":""}` {
			t.Fatalf("empty query %v %v", result, err)
		}
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err = node.InvokableRun(ctx, `{}`); err != context.Canceled {
		t.Fatal(err)
	}
}
