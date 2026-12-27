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
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	einotool "github.com/cloudwego/eino/components/tool"

	"multirag/internal/agent/runtime"
)

type fakeKeenableInvoker struct {
	args map[string]any
}

func (f *fakeKeenableInvoker) InvokableRun(_ context.Context, argsJSON string, _ ...einotool.Option) (string, error) {
	if err := json.Unmarshal([]byte(argsJSON), &f.args); err != nil {
		return "", err
	}
	return `{"results":[{"title":"Keenable result","url":"https://example.com/item","description":"Fresh search result"}]}`, nil
}

func TestKeenableSearch_RegisteredFactory(t *testing.T) {
	t.Parallel()

	c, err := New("KeenableSearch", map[string]any{"api_key": "key-1", "mode": "realtime", "top_n": float64(3)})
	if err != nil {
		t.Fatalf("New(KeenableSearch) errored: %v", err)
	}
	kc, ok := c.(*ToolBackedComponent)
	if !ok {
		t.Fatalf("New(KeenableSearch) returned %T, want *ToolBackedComponent", c)
	}
	if kc.params["mode"] != "realtime" {
		t.Fatalf("mode = %q, want realtime", kc.params["mode"])
	}
	if toIntParam(kc.params["top_n"]) != 3 {
		t.Fatalf("topN = %d, want 3", toIntParam(kc.params["top_n"]))
	}

	formGetter, ok := c.(interface{ GetInputForm() map[string]any })
	if !ok {
		t.Fatal("KeenableSearch component does not expose GetInputForm")
	}
	form := formGetter.GetInputForm()
	query, ok := form["query"].(map[string]any)
	if !ok {
		t.Fatalf("GetInputForm()[query] has type %T, want map", form["query"])
	}
	if query["type"] != "line" {
		t.Fatalf("GetInputForm()[query][type] = %v, want line", query["type"])
	}
	site, ok := form["site"].(map[string]any)
	if !ok {
		t.Fatalf("GetInputForm()[site] has type %T, want map", form["site"])
	}
	if site["type"] != "line" {
		t.Fatalf("GetInputForm()[site][type] = %v, want line", site["type"])
	}
	if _, ok := c.Outputs()["formalized_content"]; !ok {
		t.Fatal("Outputs() missing formalized_content")
	}
	if _, ok := c.Outputs()["json"]; !ok {
		t.Fatal("Outputs() missing json")
	}
}

func TestKeenableSearch_InvokeAdaptsCanvasInputsAndOutputs(t *testing.T) {
	t.Parallel()

	fake := &fakeKeenableInvoker{}
	c := fixtureToolComponent("KeenableSearch", fake, map[string]any{
		"mode":  "pro",
		"top_n": 5,
		"site":  "example.com",
	})

	state := runtime.NewCanvasState("run-keenable", "task-keenable")
	ctx := runtime.WithState(context.Background(), state)

	out, err := c.Invoke(ctx, nil, map[string]any{
		"query": "  agent search  ",
		"mode":  "realtime",
		"top_n": float64(2),
	})
	if err != nil {
		t.Fatalf("Invoke errored: %v", err)
	}

	if got := fake.args["query"]; got != "agent search" {
		t.Errorf("query arg = %v, want trimmed query", got)
	}
	if got := fake.args["mode"]; got != "pro" {
		t.Errorf("mode arg = %v, want saved pro", got)
	}
	if got := fake.args["top_n"]; got != float64(5) && got != 5 {
		t.Errorf("top_n arg = %v, want saved 5", got)
	}
	if got := fake.args["site"]; got != "example.com" {
		t.Errorf("site arg = %v, want default site", got)
	}

	formalized, _ := out["formalized_content"].(string)
	for _, want := range []string{"Keenable result", "https://example.com/item", "Fresh search result"} {
		if !strings.Contains(formalized, want) {
			t.Errorf("formalized_content missing %q: %s", want, formalized)
		}
	}

	results, ok := out["json"].([]any)
	if !ok {
		t.Fatalf("json output has type %T, want []any", out["json"])
	}
	if len(results) != 1 {
		t.Fatalf("json output length = %d, want 1", len(results))
	}

	reference := state.GetRetrievalReference()
	chunks, _ := reference["chunks"].([]any)
	if len(chunks) != 1 {
		t.Fatalf("reference chunks length = %d, want 1", len(chunks))
	}
	chunk, _ := chunks[0].(map[string]any)
	if chunk["document_name"] != "Keenable result" || chunk["url"] != "https://example.com/item" {
		t.Fatalf("reference chunk metadata = %#v", chunk)
	}
	docAggs, _ := reference["doc_aggs"].([]any)
	if len(docAggs) != 1 {
		t.Fatalf("reference doc_aggs length = %d, want 1", len(docAggs))
	}
}

func TestKeenableSearch_InvokeEmptyQueryReturnsEmptyPayload(t *testing.T) {
	t.Parallel()

	c := fixtureToolComponent("KeenableSearch", &fakeKeenableInvoker{}, nil)
	out, err := c.Invoke(context.Background(), nil, map[string]any{"query": "   "})
	if err != nil {
		t.Fatalf("Invoke errored: %v", err)
	}
	if got := out["formalized_content"]; got != "" {
		t.Errorf("formalized_content = %v, want empty string", got)
	}
	results, ok := out["json"].([]any)
	if !ok || len(results) != 0 {
		t.Fatalf("json output = %#v, want empty []any", out["json"])
	}
}

func TestKeenableSearchCanvas(t *testing.T) {
	params := map[string]any{"query": "{sys.query}", "site": "example.org", "mode": "realtime", "use_server_key": true, "top_n": json.Number("1")}
	t.Setenv("KEENABLE_API_KEY", "")
	if _, err := New("KeenableSearch", params); err == nil {
		t.Fatal("requested server key silently missing")
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		if json.NewDecoder(r.Body).Decode(&body) != nil || body["query"] != "搜索" || body["site"] != "example.org" || body["mode"] != "realtime" || body["api_key"] != nil || r.Header.Get("X-API-Key") != "fixture" || r.URL.Path != "/v1/search" {
			t.Error("invalid request")
		}
		_, _ = w.Write([]byte(`{"results":[{"title":"first","url":"https://example.org","snippet":"one\ntwo"},{"title":"second"}]}`))
	}))
	defer srv.Close()
	t.Setenv("KEENABLE_API_URL", srv.URL)
	t.Setenv("KEENABLE_API_KEY", "fixture")
	node, err := New("KeenableSearch", params)
	if err != nil {
		t.Fatal(err)
	}
	state := runtime.NewCanvasState("run", "canvas")
	state.SetSys("query", "搜索")
	out, err := node.Invoke(runtime.WithState(t.Context(), state), nil, map[string]any{"api_key": "override", "top_n": 20})
	if err != nil {
		t.Fatal(err)
	}
	reference := state.GetRetrievalReference()
	if reference["total"] != 1 || reference["chunks"].([]any)[0].(map[string]any)["content"] != "one two" || len(reference["doc_aggs"].([]any)) != 1 {
		t.Fatalf("missing search references: %v", reference)
	}
	content := out["formalized_content"].(string)
	if !strings.Contains(content, "one two") || strings.Contains(content, "second") || len(out["json"].([]any)) != 1 {
		t.Fatal(out)
	}
}

func TestKeenableSearch_PublicAndMalformed(t *testing.T) {
	calls := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		var body map[string]any
		if json.NewDecoder(r.Body).Decode(&body) != nil || body["query"] != "query" || body["mode"] != "pro" || body["site"] != "example.org" || r.Header.Get("X-API-Key") != "" || r.URL.Path != "/v1/search/public" {
			t.Error("invalid public request")
		}
		if calls == 1 {
			_, _ = w.Write([]byte(`{"results":[{"title":"first","url":"https://example.org","snippet":"  ","description":"summary"},{"title":"empty"}]}`))
		} else {
			_, _ = w.Write([]byte(`{}`))
		}
	}))
	defer srv.Close()
	t.Setenv("KEENABLE_API_URL", srv.URL)
	node, err := New("KeenableSearch", map[string]any{"site": "{begin@site}"})
	if err != nil {
		t.Fatal(err)
	}
	state := runtime.NewCanvasState("run", "canvas")
	state.SetVar("begin", "site", " example.org ")
	ctx := runtime.WithState(t.Context(), state)
	out, err := node.Invoke(ctx, nil, map[string]any{"query": " query ", "api_key": "user", "site": "other.invalid"})
	if err != nil || !strings.Contains(out["formalized_content"].(string), "summary") || state.GetRetrievalReference()["total"] != 1 {
		t.Fatal(out, err)
	}
	second := runtime.NewCanvasState("second", "canvas")
	second.SetVar("begin", "site", "example.org")
	if out, err := node.Invoke(runtime.WithState(t.Context(), second), nil, map[string]any{"query": "query"}); err == nil || out != nil || second.GetRetrievalReference() != nil {
		t.Fatalf("invalid output %v err=%v", out, err)
	}
}

func TestKeenableSearchResolvesSavedWebPickerValues(t *testing.T) {
	state := runtime.NewCanvasState("run", "task")
	state.SetSys("query", "current question")
	state.SetVar("Agent:writer", "content", "generated query")
	ctx := runtime.WithState(t.Context(), state)
	for _, tc := range []struct{ saved, want string }{
		{"sys.query", "current question"},
		{"Agent:writer@content", "generated query"},
		{"{Agent:writer@content}", "generated query"},
		{"site:example.org", "site:example.org"},
	} {
		fake := &fakeKeenableInvoker{}
		node := fixtureToolComponent("KeenableSearch", fake, map[string]any{"query": tc.saved})
		if _, err := node.Invoke(ctx, nil, nil); err != nil || fake.args["query"] != tc.want {
			t.Fatal(tc.saved, fake.args, err)
		}
		if _, err := node.Invoke(ctx, nil, map[string]any{"query": "sys.query"}); err != nil || fake.args["query"] != "sys.query" {
			t.Fatal("runtime search text resolved as a reference")
		}
	}
}
