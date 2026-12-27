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
	"multirag/internal/tokenizer"
	"net/http"
	"net/url"
	"strings"
	"testing"
)

func TestGoogle_BuildURL(t *testing.T) {
	t.Parallel()

	cases := []struct {
		name     string
		params   googleParams
		wantNum  string
		wantHost string
	}{
		{
			name:     "python defaults",
			params:   googleParams{APIKey: "KEY", Q: "ragflow"},
			wantNum:  "6",
			wantHost: "serpapi.com",
		},
		{
			name:     "canvas num country language",
			params:   googleParams{APIKey: "K", Q: "x y", Num: 12, Start: 10, Country: "cn", Language: "zh-cn"},
			wantNum:  "12",
			wantHost: "serpapi.com",
		},
		{
			name:     "agent aliases",
			params:   googleParams{APIKey: "K", Q: "x", Num: 3},
			wantNum:  "3",
			wantHost: "serpapi.com",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			got := buildGoogleURL(tc.params)
			u, err := url.Parse(got)
			if err != nil {
				t.Fatalf("url.Parse(%q): %v", got, err)
			}
			if u.Host != tc.wantHost {
				t.Errorf("host = %q, want %q", u.Host, tc.wantHost)
			}
			if u.Path != "/search.json" {
				t.Errorf("path = %q, want /search.json", u.Path)
			}
			q := u.Query()
			if q.Get("api_key") != tc.params.APIKey {
				t.Errorf("api_key = %q, want %q", q.Get("api_key"), tc.params.APIKey)
			}
			if q.Get("engine") != "google" {
				t.Errorf("engine = %q, want google", q.Get("engine"))
			}
			if q.Get("num") != tc.wantNum {
				t.Errorf("num = %q, want %q", q.Get("num"), tc.wantNum)
			}
		})
	}
}

func TestGoogle_ParseResults(t *testing.T) {
	t.Parallel()

	srv := toolTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{
			"organic_results": [
				{"title":"RAGFlow","link":"https://ragflow.io","snippet":"Open source RAG engine"},
				{"title":"GitHub","link":"https://github.com/infiniflow/ragflow","snippet":"Source code"}
			]
		}`))
	}))
	defer srv.Close()

	helper := NewHTTPHelper().WithClient(&http.Client{
		Transport: rewriteHostTransport(srv.URL),
	})
	tool := NewGoogleToolWith(helper)
	out, err := tool.InvokableRun(context.Background(),
		`{"q":"ragflow","api_key":"K","num":5,"country":"us","language":"en"}`)
	if err != nil {
		t.Fatalf("InvokableRun: %v", err)
	}

	var env googleEnvelope
	if jerr := json.Unmarshal([]byte(out), &env); jerr != nil {
		t.Fatalf("output is not valid JSON: %v (raw=%s)", jerr, out)
	}
	if env.Error != "" {
		t.Errorf("Error = %q, want empty", env.Error)
	}
	if len(env.Results) != 2 {
		t.Fatalf("Results len = %d, want 2", len(env.Results))
	}
	if env.Results[0]["title"] != "RAGFlow" {
		t.Errorf("Results[0].title = %q, want RAGFlow", env.Results[0]["title"])
	}
	if env.Results[1]["link"] != "https://github.com/infiniflow/ragflow" {
		t.Errorf("Results[1].link = %q, want https://github.com/infiniflow/ragflow", env.Results[1]["link"])
	}
}

func TestGoogle_RequiresAPIKey(t *testing.T) {
	t.Parallel()

	tool := NewGoogleTool()
	_, err := tool.InvokableRun(context.Background(), `{"q":"x","api_key":""}`)
	if err == nil {
		t.Fatal("expected error for missing api_key")
	}
	if !strings.Contains(err.Error(), "api_key") {
		t.Errorf("err = %v, want to mention api_key", err)
	}
}

func TestGoogle_InfoAndInputForm(t *testing.T) {
	t.Parallel()

	tool := NewGoogleTool()
	info, err := tool.Info(context.Background())
	if err != nil {
		t.Fatalf("Info: %v", err)
	}
	if info.Name != "google" {
		t.Errorf("Name = %q, want google", info.Name)
	}
	if !strings.Contains(info.Desc, "Google") {
		t.Errorf("Desc = %q, want to mention Google", info.Desc)
	}
	form := tool.InputForm()
	if _, ok := form["q"]; !ok {
		t.Fatalf("InputForm missing q: %+v", form)
	}
	if _, ok := form["start"]; !ok {
		t.Fatalf("InputForm missing start: %+v", form)
	}
	if _, ok := form["num"]; !ok {
		t.Fatalf("InputForm missing num: %+v", form)
	}
}

func TestGoogle_MergeDefaultsPrefersExplicitInputs(t *testing.T) {
	t.Parallel()

	got := mergeGoogleDefaults(
		googleParams{
			APIKey:  "DEFAULT_KEY",
			Q:       "default query",
			Num:     6,
			Country: "us",
		},
		googleParams{
			Q:   "agent query",
			Num: 10,
		},
	)

	if got.APIKey != "DEFAULT_KEY" {
		t.Fatalf("APIKey = %q, want DEFAULT_KEY", got.APIKey)
	}
	if got.Q != "agent query" {
		t.Fatalf("Q = %q, want agent query", got.Q)
	}
	if got.Num != 10 {
		t.Fatalf("Num = %d, want 10", got.Num)
	}
	if got.Country != "us" {
		t.Fatalf("Country = %q, want us", got.Country)
	}
}

func TestGoogle_BuildByNameAcceptsNodeParams(t *testing.T) {
	t.Parallel()

	built, err := BuildByName("google", map[string]any{
		"api_key":  "KEY",
		"country":  "cn",
		"language": "zh-cn",
		"num":      12,
	})
	if err != nil {
		t.Fatalf("BuildByName: %v", err)
	}
	tool, ok := built.(*GoogleTool)
	if !ok {
		t.Fatalf("built type = %T, want *GoogleTool", built)
	}
	if tool.defaults.APIKey != "KEY" {
		t.Fatalf("defaults.APIKey = %q, want KEY", tool.defaults.APIKey)
	}
	if tool.defaults.Country != "cn" || tool.defaults.Language != "zh-cn" {
		t.Fatalf("defaults locale = %q/%q, want cn/zh-cn", tool.defaults.Country, tool.defaults.Language)
	}
	if tool.defaults.Num != 12 {
		t.Fatalf("defaults.Num = %d, want 12", tool.defaults.Num)
	}
}

func TestGoogle_BuildByNameRejectsRemovedAliasNodeParams(t *testing.T) {
	t.Parallel()

	_, err := BuildByName("google", map[string]any{
		"query":       "ragflow",
		"max_results": 5,
	})
	if err == nil {
		t.Fatal("expected error for removed google alias node params")
	}
	if !strings.Contains(err.Error(), "does not accept node-level param") {
		t.Fatalf("err = %q, want unsupported node-level param error", err.Error())
	}
}

func TestGoogleExplicitFirstPageAndRejectedSearch(t *testing.T) {
	srv := toolTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()
		if q.Get("api_key") != "stored" || q.Get("start") != "0" || q.Get("num") != "4" || q.Get("q") != "next" {
			t.Error("request did not respect node defaults and per-call overrides")
		}
		_, _ = w.Write([]byte(`{"error":"untrusted stored" }`))
	}))
	helper := NewHTTPHelper().WithClient(&http.Client{Transport: rewriteHostTransport(srv.URL)})
	search := NewGoogleToolWithDefaults(helper, googleParams{Start: 12, Num: 4, Q: "saved", APIKey: "stored"})
	out, err := search.InvokableRun(context.Background(), `{"q":"next","start":0}`)
	if err == nil || strings.Contains(err.Error()+out, "stored") {
		t.Fatalf("expected sanitized failure, got %q %v", out, err)
	}
}

func TestGoogle_ComponentReferencesAndOutputs(t *testing.T) {
	t.Parallel()

	google := NewGoogleTool()
	spec := google.ComponentSpec()
	if query, ok := spec.InputForm["q"].(map[string]any); !ok || query["name"] != "Query" || query["type"] != "line" {
		t.Fatalf("query input form = %#v", spec.InputForm["q"])
	}
	envelope := map[string]any{"results": []any{
		map[string]any{
			"title":   "RAGFlow",
			"link":    "https://ragflow.io",
			"snippet": "Go-first snippet",
			"about_this_result": map[string]any{"source": map[string]any{
				"description": "fallback description",
			}},
			"custom": "preserved",
		},
		map[string]any{
			"title": "Fallback",
			"link":  "https://example.com",
			"about_this_result": map[string]any{"source": map[string]any{
				"description": "about content",
			}},
		},
	}}
	chunks, docAggs := google.BuildReferences(context.Background(), envelope)
	if len(chunks) != 2 || len(docAggs) != 2 {
		t.Fatalf("references = %#v / %#v", chunks, docAggs)
	}
	if chunks[0]["content"] != "Go-first snippet" || chunks[1]["content"] != "about content" || chunks[0]["similarity"] != 1 {
		t.Fatalf("reference content = %#v", chunks)
	}
	outputs := google.BuildComponentOutputs(envelope)
	results, ok := outputs["json"].([]any)
	if !ok || len(results) != 2 || results[0].(map[string]any)["custom"] != "preserved" {
		t.Fatalf("json output = %#v", outputs["json"])
	}
	rendered, _ := outputs["formalized_content"].(string)
	for _, want := range []string{"Title: RAGFlow", "Go-first snippet", "about content"} {
		if !strings.Contains(rendered, want) {
			t.Fatalf("formalized_content missing %q: %q", want, rendered)
		}
	}
	if _, exists := envelope["chunks"]; exists {
		t.Fatalf("output conversion mutated envelope: %#v", envelope)
	}
}

func TestRenderGoogleReferencesStopsBeforeOverBudgetBlock(t *testing.T) {
	t.Parallel()

	chunks := []map[string]any{
		{"id": "1", "document_name": "First", "url": "https://first.example", "content": "first reference content"},
		{"id": "2", "document_name": "Second", "url": "https://second.example", "content": "second reference content"},
	}
	firstBlock := renderGoogleReferences(chunks[:1], 0)
	firstTokens := tokenizer.NumTokensFromString(firstBlock)
	maxTokens := (firstTokens*100 + 96) / 97
	if got := renderGoogleReferences(chunks, maxTokens); got != firstBlock {
		t.Fatalf("rendered = %q, want only first block %q", got, firstBlock)
	}
	if got := renderGoogleReferences(chunks, 1); got != "" {
		t.Fatalf("over-budget first block was appended: %q", got)
	}
	if got := renderGoogleReferences(chunks, 0); !strings.Contains(got, "Title: First") || !strings.Contains(got, "Title: Second") {
		t.Fatalf("unlimited rendering dropped blocks: %q", got)
	}
}

func TestGoogleSearchFailureAndOptionalResults(t *testing.T) {
	for _, tc := range []struct {
		name, body, want string
		status           int
	}{
		{"bad-key", `{"error":"Invalid API key."}`, "Invalid API key.", 401},
		{"quota", `{"error":"Your account has run out of searches."}`, "Your account has run out of searches.", 429},
		{"no-match", `{"error":"Google hasn't returned any results for this query."}`, "Google hasn't returned any results for this query.", 200},
		{"safe-prefix", `{"error":"Invalid API key. https://provider.invalid/search?api_key=private-key"}`, "Invalid API key.", 200},
		{"unsafe", `{"error":"https://provider.invalid/search?api_key=private-key"}`, "search request rejected", 200},
		{"missing", `{}`, "SerpApi returned no organic_results.", 200},
		{"null", `{"organic_results":null}`, "SerpApi returned no organic_results.", 200},
		{"empty", `{"organic_results":[]}`, "", 200},
		{"optional", `{"organic_results":[{"about_this_result":{"source":{"description":"description only"}}},{"snippet":"snippet only","about_this_result":null},{"about_this_result":{"source":null}},{}]}`, "", 200},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := toolTestServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(tc.status)
				_, _ = w.Write([]byte(tc.body))
			}))
			search := NewGoogleToolWith(NewHTTPHelper().WithClient(&http.Client{Transport: rewriteHostTransport(srv.URL)}))
			out, err := search.InvokableRun(t.Context(), `{"api_key":"private-key","q":"stars"}`)
			var envelope map[string]any
			if json.Unmarshal([]byte(out), &envelope) != nil || strings.Contains(out, "private-key") || strings.Contains(out, "provider.invalid") {
				t.Fatal("invalid or sensitive output")
			}
			if tc.want != "" {
				if err == nil || !strings.Contains(err.Error(), tc.want) || envelope["_ERROR"] != err.Error() {
					t.Fatalf("expected sanitized %q, got %v", tc.want, err)
				}
				return
			}
			if err != nil || envelope["_ERROR"] != nil {
				t.Fatal(err)
			}
			results, ok := envelope["results"].([]any)
			if !ok {
				t.Fatal("expected a list of results")
			}
			chunks, _ := search.BuildReferences(t.Context(), envelope)
			if tc.name == "empty" {
				if len(results) != 0 || len(chunks) != 0 {
					t.Fatal(envelope)
				}
			} else if len(results) != 4 || len(chunks) != 2 || chunks[0]["content"] != "description only" || chunks[1]["content"] != "snippet only" || chunks[0]["url"] != "" {
				t.Fatal(envelope, chunks)
			}
		})
	}
}
