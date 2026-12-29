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
	"errors"
	"net/http"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/cloudwego/eino/schema"
)

func TestTavily_BuildRequest(t *testing.T) {
	t.Parallel()

	var gotPath, gotAuth, gotCT, gotMethod string
	var gotBody map[string]any

	srv := toolTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.Path
		gotMethod = r.Method
		gotAuth = r.Header.Get("Authorization")
		gotCT = r.Header.Get("Content-Type")
		_ = json.NewDecoder(r.Body).Decode(&gotBody)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"results":[]}`))
	}))
	defer srv.Close()

	// Point the hard-coded tavily endpoint at the test server via a
	// transport that rewrites the host. Avoids the global-package-var
	// race that breaks parallel tests.
	helper := NewHTTPHelper().WithClient(&http.Client{
		Transport: rewriteHostTransport(srv.URL),
	})
	tool := NewTavilyToolWith(helper)
	out, err := tool.InvokableRun(context.Background(),
		`{"query":"ragflow","api_key":"key-xyz","max_results":3,"search_depth":"advanced","include_raw_content":true,"include_images":true}`)
	if err != nil {
		t.Fatalf("InvokableRun: %v", err)
	}
	if out == "" {
		t.Fatal("InvokableRun returned empty string")
	}

	if gotMethod != http.MethodPost {
		t.Errorf("method = %q, want POST", gotMethod)
	}
	if !strings.HasSuffix(gotPath, "search") {
		t.Errorf("path = %q, want .../search", gotPath)
	}
	if gotAuth != "Bearer key-xyz" {
		t.Errorf("Authorization = %q, want %q", gotAuth, "Bearer key-xyz")
	}
	if !strings.HasPrefix(gotCT, "application/json") {
		t.Errorf("Content-Type = %q, want application/json", gotCT)
	}
	if gotBody["query"] != "ragflow" {
		t.Errorf("body.query = %v, want ragflow", gotBody["query"])
	}
	if n, ok := gotBody["max_results"].(float64); !ok || int(n) != 3 {
		t.Errorf("body.max_results = %v, want 3", gotBody["max_results"])
	}
	if gotBody["include_images"] != false || gotBody["include_raw_content"] != false {
		t.Fatal("search should disable images and raw content", gotBody)
	}
	if gotBody["search_depth"] != "advanced" {
		t.Errorf("body.search_depth = %v, want advanced", gotBody["search_depth"])
	}
}

func TestTavily_ParseResponse(t *testing.T) {
	t.Parallel()

	srv := toolTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{
			"results": [
				{"url":"https://a.example/","title":"A","content":"alpha"},
				{"url":"https://b.example/","title":"B","content":"beta"}
			],
			"answer": "ignored"
		}`))
	}))
	defer srv.Close()

	helper := NewHTTPHelper().WithClient(&http.Client{
		Transport: rewriteHostTransport(srv.URL),
	})
	tool := NewTavilyToolWith(helper)
	out, err := tool.InvokableRun(context.Background(),
		`{"query":"x","api_key":"k"}`)
	if err != nil {
		t.Fatalf("InvokableRun: %v", err)
	}

	var env tavilyEnvelope
	if jerr := json.Unmarshal([]byte(out), &env); jerr != nil {
		t.Fatalf("output is not valid JSON: %v (raw=%s)", jerr, out)
	}
	if env.Error != "" {
		t.Errorf("Error = %q, want empty", env.Error)
	}
	if len(env.Results) != 2 {
		t.Fatalf("Results len = %d, want 2", len(env.Results))
	}
	if env.Results[0].URL != "https://a.example/" || env.Results[0].Title != "A" {
		t.Errorf("Results[0] = %+v, want url=https://a.example/ title=A", env.Results[0])
	}
	if env.Results[1].Content != "beta" {
		t.Errorf("Results[1].Content = %q, want beta", env.Results[1].Content)
	}
}

func TestTavily_RequiresAPIKey(t *testing.T) {
	t.Parallel()

	// envKey always returns "" so we know the failure is from the
	// missing api_key, not from a stray process env var.
	tool := NewTavilyToolWithEnvKey(NewHTTPHelper(), func() string { return "" })
	out, err := tool.InvokableRun(context.Background(), `{"query":"x"}`)
	if err != nil || !strings.Contains(out, "api_key") {
		t.Fatal("missing credential must reach the model", out, err)
	}
}

func TestTavily_APIKeyFromEnv(t *testing.T) {
	t.Parallel()

	var gotAuth string
	srv := toolTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth = r.Header.Get("Authorization")
		_, _ = w.Write([]byte(`{"results":[]}`))
	}))
	defer srv.Close()

	helper := NewHTTPHelper().WithClient(&http.Client{
		Transport: rewriteHostTransport(srv.URL),
	})
	tool := NewTavilyToolWithEnvKey(helper, func() string { return "from-env" })
	if _, err := tool.InvokableRun(context.Background(), `{"query":"x"}`); err != nil {
		t.Fatalf("InvokableRun: %v", err)
	}
	if gotAuth != "Bearer from-env" {
		t.Errorf("Authorization = %q, want Bearer from-env", gotAuth)
	}
}

func TestTavily_InfoArraySchemasIncludeStringItems(t *testing.T) {
	t.Parallel()
	search, err := NewTavilyTool().Info(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	assertToolArrayItemType(t, search, "include_domains", false)
	assertToolArrayItemType(t, search, "exclude_domains", false)
	extract, err := NewTavilyExtractTool().Info(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	assertToolArrayItemType(t, extract, "urls", true)
}

func assertToolArrayItemType(t *testing.T, info *schema.ToolInfo, fieldName string, required bool) {
	t.Helper()
	params, err := info.ParamsOneOf.ToJSONSchema()
	if err != nil {
		t.Fatal(err)
	}
	data, err := json.Marshal(params)
	if err != nil {
		t.Fatal(err)
	}
	var exported struct {
		Properties map[string]struct {
			Type  string
			Items struct{ Type string }
		}
		Required []string
	}
	if err := json.Unmarshal(data, &exported); err != nil {
		t.Fatal(err)
	}
	field := exported.Properties[fieldName]
	if field.Type != "array" || field.Items.Type != "string" || slices.Contains(exported.Required, fieldName) != required {
		t.Fatalf("%s.%s must be an array of strings (required=%t), got %s", info.Name, fieldName, required, data)
	}
}

func TestTavily_Info(t *testing.T) {
	t.Parallel()

	tool := NewTavilyTool()
	info, err := tool.Info(context.Background())
	if err != nil {
		t.Fatalf("Info: %v", err)
	}
	if info.Name != "tavily" {
		t.Errorf("Name = %q, want tavily", info.Name)
	}
	if !strings.Contains(info.Desc, "Tavily") {
		t.Errorf("Desc = %q, want to mention Tavily", info.Desc)
	}
}

func TestTavilyExtract_BuildRequest(t *testing.T) {
	t.Parallel()

	var gotPath, gotAuth, gotMethod string
	var gotBody map[string]any
	srv := toolTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.Path
		gotMethod = r.Method
		gotAuth = r.Header.Get("Authorization")
		_ = json.NewDecoder(r.Body).Decode(&gotBody)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"results":[{"url":"https://example.com","raw_content":"hello"}]}`))
	}))
	defer srv.Close()

	helper := NewHTTPHelper().WithClient(&http.Client{Transport: rewriteHostTransport(srv.URL)})
	tool := NewTavilyExtractToolWith(helper)
	out, err := tool.InvokableRun(context.Background(),
		`{"urls":"https://a.example, https://b.example","api_key":"key-xyz","extract_depth":"advanced","format":"text"}`)
	if err != nil {
		t.Fatalf("InvokableRun: %v", err)
	}
	if out == "" {
		t.Fatal("InvokableRun returned empty string")
	}
	if gotMethod != http.MethodPost {
		t.Errorf("method = %q, want POST", gotMethod)
	}
	if !strings.HasSuffix(gotPath, "extract") {
		t.Errorf("path = %q, want .../extract", gotPath)
	}
	if gotAuth != "Bearer key-xyz" {
		t.Errorf("Authorization = %q, want %q", gotAuth, "Bearer key-xyz")
	}
	urls, ok := gotBody["urls"].([]any)
	if !ok || len(urls) != 2 || urls[0] != "https://a.example" || urls[1] != "https://b.example" {
		t.Errorf("body.urls = %#v, want two trimmed URLs", gotBody["urls"])
	}
	if gotBody["include_images"] != false {
		t.Fatal("extract should disable images", gotBody)
	}
	if gotBody["extract_depth"] != "advanced" {
		t.Errorf("body.extract_depth = %v, want advanced", gotBody["extract_depth"])
	}
	if gotBody["format"] != "text" {
		t.Errorf("body.format = %v, want text", gotBody["format"])
	}
}

func TestTavilyExtract_ParseResponse(t *testing.T) {
	t.Parallel()

	srv := toolTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"results":[{"url":"https://a.example/","raw_content":"alpha"}]}`))
	}))
	defer srv.Close()

	helper := NewHTTPHelper().WithClient(&http.Client{Transport: rewriteHostTransport(srv.URL)})
	tool := NewTavilyExtractToolWith(helper)
	out, err := tool.InvokableRun(context.Background(), `{"urls":["https://a.example/"],"api_key":"k"}`)
	if err != nil {
		t.Fatalf("InvokableRun: %v", err)
	}

	var env tavilyExtractEnvelope
	if jerr := json.Unmarshal([]byte(out), &env); jerr != nil {
		t.Fatalf("output is not valid JSON: %v (raw=%s)", jerr, out)
	}
	if env.Error != "" {
		t.Errorf("Error = %q, want empty", env.Error)
	}
	if len(env.Results) != 1 {
		t.Fatalf("Results len = %d, want 1", len(env.Results))
	}
	if env.Results[0].URL != "https://a.example/" || env.Results[0].RawContent != "alpha" {
		t.Errorf("Results[0] = %+v, want url and raw_content", env.Results[0])
	}
}

func TestTavilyExtract_RequiresAPIKey(t *testing.T) {
	t.Parallel()

	tool := NewTavilyExtractToolWithEnvKey(NewHTTPHelper(), func() string { return "" })
	out, err := tool.InvokableRun(context.Background(), `{"urls":["https://a.example/"]}`)
	if err != nil || !strings.Contains(out, "api_key") {
		t.Fatal("missing credential must reach the model", out, err)
	}
}

func TestTavilyExtract_Info(t *testing.T) {
	t.Parallel()

	tool := NewTavilyExtractTool()
	info, err := tool.Info(context.Background())
	if err != nil {
		t.Fatalf("Info: %v", err)
	}
	if info.Name != "tavily_extract" {
		t.Errorf("Name = %q, want tavily_extract", info.Name)
	}
	if !strings.Contains(info.Desc, "Tavily Extract") {
		t.Errorf("Desc = %q, want to mention Tavily Extract", info.Desc)
	}
}

func TestTavilyRegistryCredentialScopeAndFailures(t *testing.T) {
	t.Setenv("TAVILY_API_KEY", "unrelated-server-secret")
	for _, kind := range []string{"tavily", "tavily_extract"} {
		t.Run(kind, func(t *testing.T) {
			for _, mode := range []string{"missing", "valid", "badResponse", "errorStatus", "rateLimited", "unavailable", "missingResults", "invalidJSON", "cancelled"} {
				var params map[string]any
				if mode != "missing" {
					params = map[string]any{"api_key": "configured"}
				}
				instance, err := BuildByName(kind, params)
				if err != nil {
					t.Fatal(err)
				}
				calls := 0
				server := toolTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					calls++
					if r.Header.Get("Authorization") != "Bearer configured" {
						t.Error("wrong request credential")
					}
					switch mode {
					case "invalidJSON":
						_, _ = w.Write([]byte("private-provider-error"))
						return
					case "missingResults":
						_, _ = w.Write([]byte(`{"error":"private-provider-error"}`))
						return
					case "errorStatus", "rateLimited", "unavailable":
						w.WriteHeader(map[string]int{"errorStatus": 403, "rateLimited": 429, "unavailable": 500}[mode])
						_, _ = w.Write([]byte("private-provider-error"))
						return
					}
					if mode == "badResponse" {
						_, _ = w.Write([]byte(`{"results":[]}{}`))
						return
					}
					_, _ = w.Write([]byte(`{"results":[]}`))
				}))
				helper := NewHTTPHelperWithRetry(RetryConfig{MaxAttempts: 1}).WithClient(&http.Client{Transport: rewriteHostTransport(server.URL)})
				ctx, cancel := context.WithCancel(t.Context())
				if mode == "cancelled" {
					cancel()
				}
				var result string
				switch tt := instance.(type) {
				case *TavilyTool:
					tt.helper = helper
					result, err = tt.InvokableRun(ctx, `{"query":"test"}`)
				case *TavilyExtractTool:
					tt.helper = helper
					result, err = tt.InvokableRun(ctx, `{"urls":"https://example.org"}`)
				default:
					t.Fatal("invalid tool")
				}
				cancel()
				server.Close()
				if mode == "cancelled" {
					if !errors.Is(err, context.Canceled) {
						t.Fatal("lost cancellation", err)
					}
				} else {
					var env tavilyEnvelope
					if err != nil || json.Unmarshal([]byte(result), &env) != nil || strings.Contains(result, "private-provider-error") || strings.Contains(result, "configured") {
						t.Fatal("unsafe tool result", mode, err)
					}
					if mode == "valid" {
						if env.Error != "" || env.Results == nil || len(env.Results) != 0 {
							t.Fatal("empty success", result)
						}
					} else if env.Error == "" || len(env.Results) != 0 {
						t.Fatal("expected recoverable failure", mode, result)
					}
				}
				if (mode == "missing" || mode == "cancelled") && calls != 0 {
					t.Fatal("unauthorized call")
				}
			}
		})
	}
}

func TestTavily_ComponentReferencesAndOutputs(t *testing.T) {
	t.Parallel()

	tavily := NewTavilyTool()
	spec := tavily.ComponentSpec()
	for key, name := range map[string]string{
		"query": "Query", "topic": "Topic", "include_domains": "Include domains", "exclude_domains": "Exclude domains",
	} {
		field, ok := spec.InputForm[key].(map[string]any)
		if !ok || field["name"] != name || field["type"] != "line" {
			t.Fatalf("%s input form = %#v", key, spec.InputForm[key])
		}
	}
	envelope := map[string]any{"results": []any{map[string]any{
		"title":       "RAGFlow",
		"url":         "https://ragflow.io",
		"raw_content": "raw article",
		"content":     "fallback article",
		"score":       float64(0.75),
		"custom":      "preserved",
	}}}
	chunks, docAggs := tavily.BuildReferences(context.Background(), envelope)
	if len(chunks) != 1 || len(docAggs) != 1 {
		t.Fatalf("references = %#v / %#v", chunks, docAggs)
	}
	if chunks[0]["content"] != "raw article" || chunks[0]["similarity"] != float64(0.75) || docAggs[0]["doc_name"] != "RAGFlow" {
		t.Fatalf("reference metadata = %#v / %#v", chunks[0], docAggs[0])
	}
	outputs := tavily.BuildComponentOutputs(envelope)
	results, ok := outputs["json"].([]any)
	if !ok || len(results) != 1 || results[0].(map[string]any)["custom"] != "preserved" {
		t.Fatalf("json output = %#v", outputs["json"])
	}
	rendered, _ := outputs["formalized_content"].(string)
	for _, want := range []string{"Title: RAGFlow", "URL: https://ragflow.io", "raw article"} {
		if !strings.Contains(rendered, want) {
			t.Fatalf("formalized_content missing %q: %q", want, rendered)
		}
	}
	if _, exists := envelope["chunks"]; exists {
		t.Fatalf("output conversion mutated envelope: %#v", envelope)
	}
}

func TestTavilyExtract_ComponentContract(t *testing.T) {
	t.Parallel()

	tavily := NewTavilyExtractTool()
	spec := tavily.ComponentSpec()
	for _, input := range []string{"urls", "extract_depth", "format"} {
		if _, ok := spec.Inputs[input]; !ok {
			t.Fatalf("component inputs missing %s: %#v", input, spec.Inputs)
		}
	}
	if _, ok := spec.Outputs["json"]; !ok {
		t.Fatalf("component outputs missing json: %#v", spec.Outputs)
	}
	for key, name := range map[string]string{
		"urls": "URLs", "extract_depth": "Extract depth", "format": "Format",
	} {
		field, ok := spec.InputForm[key].(map[string]any)
		if !ok || field["name"] != name || field["type"] != "line" {
			t.Fatalf("%s input form = %#v", key, spec.InputForm[key])
		}
	}

	envelope := map[string]any{
		"results": []any{map[string]any{
			"url":         "https://example.com",
			"raw_content": "content",
			"custom":      "preserved",
		}},
	}
	outputs := tavily.BuildComponentOutputs(envelope)
	results, ok := outputs["json"].([]any)
	if !ok || len(results) != 1 || results[0].(map[string]any)["custom"] != "preserved" {
		t.Fatalf("component outputs = %#v", outputs)
	}
	if _, exists := envelope["chunks"]; exists {
		t.Fatalf("component output conversion mutated envelope: %#v", envelope)
	}
}

func TestTavilyConfiguredInvocationIsolation(t *testing.T) {
	search, err := BuildByName("tavily", map[string]any{"api_key": "node"})
	if err != nil {
		t.Fatal(err)
	}
	extract, err := BuildByName("tavily_extract", map[string]any{"api_key": "node"})
	if err != nil {
		t.Fatal(err)
	}
	s := search.(*TavilyTool)
	e := extract.(*TavilyExtractTool)
	if s.WithAPIKey("invocation").defaults.APIKey != "invocation" || e.WithAPIKey("invocation").defaults.APIKey != "invocation" || s.defaults.APIKey != "node" || e.defaults.APIKey != "node" {
		t.Fatal("credential isolation failed")
	}
}

func TestTavilyNodeDefaultsAndExplicitAnswer(t *testing.T) {
	requests := make(chan map[string]any, 2)
	srv := toolTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]any
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Error(err)
		}
		requests <- body
		_, _ = w.Write([]byte(`{"results":[]}`))
	}))
	defer srv.Close()
	built, err := BuildByName("tavily", map[string]any{"api_key": "test-key", "include_answer": true, "include_images": true, "include_raw_content": true})
	if err != nil {
		t.Fatal(err)
	}
	search := built.(*TavilyTool)
	search.helper = NewHTTPHelper().WithClient(&http.Client{Transport: rewriteHostTransport(srv.URL)})
	for _, tc := range []struct {
		input string
		want  bool
	}{
		{`{"query":"x","include_answer":false}`, false},
		{`{"query":"x"}`, true},
	} {
		if out, err := search.InvokableRun(t.Context(), tc.input); err != nil || strings.Contains(out, "_ERROR") {
			t.Fatal(out, err)
		}
		body := <-requests
		if body["include_answer"] != tc.want || body["include_images"] != false || body["include_raw_content"] != false {
			t.Fatal(body)
		}
	}
}

func TestTavilyRecoverableErrorsAndRequestCancellation(t *testing.T) {
	for _, kind := range []string{"tavily", "tavily_extract"} {
		t.Run(kind, func(t *testing.T) {
			calls := 0
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			helper := NewHTTPHelperWithRetry(RetryConfig{MaxAttempts: 1}).WithClient(&http.Client{Transport: toolRoundTripFunc(func(r *http.Request) (*http.Response, error) {
				calls++
				if calls == 2 {
					cancel()
				}
				return nil, errors.New("private network details")
			})})
			search := NewTavilyToolWithEnvKey(helper, func() string { return "controlled" })
			extract := NewTavilyExtractToolWithEnvKey(helper, func() string { return "controlled" })
			invoke := search.InvokableRun
			invalid := []string{`{`, `{}`, `{"query":" "}`, `{"query":false}`}
			valid := `{"query":"x"}`
			if kind == "tavily_extract" {
				invoke = extract.InvokableRun
				invalid = []string{`{`, `{}`, `{"urls":[" "]}`, `{"urls":true}`}
				valid = `{"urls":"https://example.org"}`
			}
			for _, args := range append(invalid, valid) {
				result, err := invoke(t.Context(), args)
				var env tavilyEnvelope
				if err != nil || json.Unmarshal([]byte(result), &env) != nil || env.Error == "" || strings.Contains(result, "private") || strings.Contains(result, "controlled") {
					t.Fatal(args, result, err)
				}
			}
			if calls != 1 {
				t.Fatal("invalid request reached the network", calls)
			}
			if _, err := invoke(ctx, valid); !errors.Is(err, context.Canceled) {
				t.Fatal("lost request cancellation", err)
			}
			expired, stop := context.WithDeadline(t.Context(), time.Now().Add(-time.Second))
			defer stop()
			if _, err := invoke(expired, valid); !errors.Is(err, context.DeadlineExceeded) || calls != 2 {
				t.Fatal("lost deadline or unexpected request", err, calls)
			}
		})
	}
}

func TestTavilyExtractAllPagesFailed(t *testing.T) {
	srv := toolTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"results":[],"failed_results":[{"error":"private provider diagnostic"}]}`))
	}))
	defer srv.Close()
	helper := NewHTTPHelper().WithClient(&http.Client{Transport: rewriteHostTransport(srv.URL)})
	out, err := NewTavilyExtractToolWith(helper).InvokableRun(t.Context(), `{"api_key":"controlled","urls":["https://example.org"]}`)
	var result tavilyExtractEnvelope
	if err != nil || json.Unmarshal([]byte(out), &result) != nil || result.Error == "" || strings.Contains(out, "private") || strings.Contains(out, "controlled") {
		t.Fatal("expected safe tool failure", out, err)
	}
}
