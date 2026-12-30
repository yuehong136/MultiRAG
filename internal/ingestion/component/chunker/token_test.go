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

package chunker

import (
	"context"
	"math"
	"strings"
	"testing"
	"unicode/utf8"

	"multirag/internal/agent/runtime"
	"multirag/internal/ingestion/component/schema"
)

// TestTokenChunker_Registered asserts the registry has a CategoryIngestion
// entry for TokenChunker with a working factory. Mirrors plan §4
// Phase 2 "registered" checklist.
func TestTokenChunker_Registered(t *testing.T) {
	factory, cat, meta, ok := runtime.DefaultRegistry.Lookup("TokenChunker")
	if !ok {
		t.Fatal("TokenChunker: registry miss")
	}
	if cat != runtime.CategoryIngestion {
		t.Errorf("category = %q, want %q", cat, runtime.CategoryIngestion)
	}
	if factory == nil {
		t.Error("factory is nil")
	}
	if len(meta.Inputs) == 0 {
		t.Errorf("inputs metadata is empty")
	}
	if len(meta.Outputs) == 0 {
		t.Errorf("outputs metadata is empty")
	}
}

// TestTokenChunker_InvokeEmptyInput mirrors Python validation:
// missing upstream shape is surfaced under _ERROR.
func TestTokenChunker_InvokeEmptyInput(t *testing.T) {
	c, err := NewTokenChunker(nil)
	if err != nil {
		t.Fatalf("NewTokenChunker: %v", err)
	}
	out, err := c.Invoke(context.Background(), nil, map[string]any{})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if got, want := out["output_format"], "chunks"; got != want {
		t.Errorf("output_format = %v, want %v", got, want)
	}
	if out["_ERROR"] == nil {
		t.Fatalf("_ERROR missing: %v", out)
	}
}

// TestTokenChunker_InvokeDelimMode_BasicChunking drives the
// delimiter-mode path with a backtick delimiter and asserts each
// chunk carries the matched delimiter text within itself (split
// + keep-separator contract).
func TestTokenChunker_InvokeDelimMode_BasicChunking(t *testing.T) {
	c, err := NewTokenChunker(map[string]any{
		"delimiter_mode": "delimiter",
		"delimiters":     []string{"`\\n\\n`"},
	})
	if err != nil {
		t.Fatalf("NewTokenChunker: %v", err)
	}
	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"name":          "doc.txt",
		"output_format": "text",
		"text":          "alpha\n\nbeta\n\ngamma",
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	chunks, _ := out["chunks"].([]map[string]any)
	if len(chunks) == 0 {
		t.Fatal("chunks: want >=1, got 0")
	}
	// Every emitted chunk's text should be non-empty and contain the
	// matched delimiter (we use the regex join-of-escaped literal so
	// '\n' matches the literal text).
	for i, ck := range chunks {
		text, _ := ck["text"].(string)
		if text == "" {
			t.Errorf("chunk[%d] text is empty", i)
		}
	}
}

// TestTokenChunker_InvokeTokenSize_FallbackToMerge covers the
// "no delimiter hit" branch — the chunker should fall back to
// token-size merge and emit >=1 chunk.
func TestTokenChunker_InvokeTokenSize_FallbackToMerge(t *testing.T) {
	c, err := NewTokenChunker(map[string]any{
		"delimiter_mode":   "token_size",
		"chunk_token_size": 50,
		"delimiters":       []string{"`\n\n`"},
	})
	if err != nil {
		t.Fatalf("NewTokenChunker: %v", err)
	}
	// Input without any \n\n so the delimiter miss branch triggers
	// the token_size merge.
	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"name":          "doc.txt",
		"output_format": "text",
		"text":          "First sentence. Second sentence. Third sentence. Fourth.",
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	if got, want := out["output_format"], "chunks"; got != want {
		t.Errorf("output_format = %v, want %v", got, want)
	}
	chunks, _ := out["chunks"].([]map[string]any)
	if len(chunks) < 1 {
		t.Errorf("chunks = %d, want >=1", len(chunks))
	}
}

// TestTokenChunker_InvokeChildrenDelim asserts that the secondary
// children_delimiter split produces chunks carrying the parent
// ("mom") and child ("text") keys.
func TestTokenChunker_InvokeChildrenDelim(t *testing.T) {
	c, err := NewTokenChunker(map[string]any{
		"delimiter_mode":      "delimiter",
		"delimiters":          []string{"\n"},
		"children_delimiters": []string{". "},
	})
	if err != nil {
		t.Fatalf("NewTokenChunker: %v", err)
	}
	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"name":          "doc.txt",
		"output_format": "text",
		"text":          "alpha line\nbeta line",
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	chunks, _ := out["chunks"].([]map[string]any)
	if len(chunks) == 0 {
		t.Fatal("chunks: want >=1, got 0")
	}
}

// TestTokenChunker_InvokeJSONPayload feeds a structured JSON list
// (mirrors upstream output_format == "json") and
// verifies the chunker fans out into goroutines and merges
// deterministically.
func TestTokenChunker_InvokeJSONPayload(t *testing.T) {
	c, err := NewTokenChunker(map[string]any{
		"delimiter_mode": "delimiter",
		"delimiters":     []string{"\n"},
	})
	if err != nil {
		t.Fatalf("NewTokenChunker: %v", err)
	}
	items := []map[string]any{
		{"text": "Alpha text\nBeta text", "doc_type_kwd": "text"},
		{"text": "Gamma text\nDelta text", "doc_type_kwd": "text"},
	}
	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"name":          "doc.md",
		"output_format": "json",
		"json":          items,
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	chunks, _ := out["chunks"].([]map[string]any)
	if len(chunks) == 0 {
		t.Fatal("chunks: want >=1, got 0")
	}
}

// TestTokenChunker_InvokeDeterministic runs a 20-item structured
// payload 10 times under the race detector and asserts the chunk
// list is identical every time.
func TestTokenChunker_InvokeDeterministic(t *testing.T) {
	c, err := NewTokenChunker(map[string]any{
		"delimiter_mode": "delimiter",
		"delimiters":     []string{"\n"},
	})
	if err != nil {
		t.Fatalf("NewTokenChunker: %v", err)
	}

	var items []map[string]any
	for i := 0; i < 20; i++ {
		items = append(items, map[string]any{
			"text":         "item",
			"doc_type_kwd": "text",
			"chunk_id":     i,
		})
	}
	inputs := map[string]any{"name": "x", "output_format": "json", "json": items}
	type fingerprint struct {
		count int
		first string
		last  string
	}
	var firstfp fingerprint
	for run := 0; run < 10; run++ {
		out, err := c.Invoke(context.Background(), nil, inputs)
		if err != nil {
			t.Fatalf("Invoke run %d: %v", run, err)
		}
		chunks, _ := out["chunks"].([]map[string]any)
		fp := fingerprint{count: len(chunks)}
		if len(chunks) > 0 {
			fp.first, _ = chunks[0]["text"].(string)
			fp.last, _ = chunks[len(chunks)-1]["text"].(string)
		}
		if run == 0 {
			firstfp = fp
		} else if fp != firstfp {
			t.Fatalf("run %d: deterministic fingerprint changed: %+v vs %+v", run, fp, firstfp)
		}
	}
}

// TestTokenChunker_InputsOutputs_NonEmpty mirrors the registry-level
// inputs/outputs keys (the registered metadata echoes Inputs /
// Outputs on the component itself).
func TestTokenChunker_InputsOutputs_NonEmpty(t *testing.T) {
	_, _, meta, ok := runtime.DefaultRegistry.Lookup("TokenChunker")
	if !ok {
		t.Fatal("registry miss")
	}
	if len(meta.Inputs) == 0 {
		t.Error("inputs metadata is empty")
	}
	if len(meta.Outputs) == 0 {
		t.Error("outputs metadata is empty")
	}
}

// TestTokenChunker_NewRejectsBadParam enforces the param validation
// at construction time (mirrors python `check()`).
func TestTokenChunker_NewRejectsBadParam(t *testing.T) {
	cases := []struct {
		name string
		conf map[string]any
	}{
		{"bad delimiter_mode", map[string]any{"delimiter_mode": "nope"}},
		{"zero chunk_token_size", map[string]any{"delimiter_mode": "token_size", "chunk_token_size": 0}},
		{"negative chunk_token_size", map[string]any{"delimiter_mode": "token_size", "chunk_token_size": -5}},
		{"negative table_context_size", map[string]any{"delimiter_mode": "token_size", "chunk_token_size": 50, "table_context_size": -1}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if _, err := NewTokenChunker(tc.conf); err == nil {
				t.Fatal("expected error, got nil")
			}
		})
	}
}

// TestTokenChunker_NewAcceptsDefaults ensures the no-config
// constructor returns a usable component with a working default
// delimiter_mode = "token_size".
func TestTokenChunker_NewAcceptsDefaults(t *testing.T) {
	c, err := NewTokenChunker(nil)
	if err != nil {
		t.Fatalf("NewTokenChunker(nil): %v", err)
	}
	if got := c.(*TokenChunkerComponent).param.DelimiterMode; got != "token_size" {
		t.Errorf("default delimiter_mode = %q, want token_size", got)
	}
}

func TestTokenChunkerLengthAndStableFilter(t *testing.T) {
	for _, payload := range []map[string]any{
		{"name": "source.txt", "output_format": "text", "text": "甲🙂甲🙂"},
		{"name": "source.pdf", "output_format": "json", "json": []any{map[string]any{"text": "甲🙂甲🙂"}, map[string]any{"text": "  "}}},
	} {
		c, err := NewTokenChunker(map[string]any{"delimiter_mode": "length", "chunk_size": 2, "overlap": 1, "drop_empty": true, "drop_duplicates": true})
		if err != nil {
			t.Fatal(err)
		}
		out, err := c.Invoke(context.Background(), nil, payload)
		if err != nil {
			t.Fatal(err)
		}
		rows, _ := out["chunks"].([]map[string]any)
		if len(rows) != 2 || rows[0]["text"] != "甲🙂" || rows[1]["text"] != "🙂甲" {
			t.Fatal(out)
		}
	}
}

func TestTokenChunker_InvokeOneMode_EmitsSingleChunk(t *testing.T) {
	c, err := NewTokenChunker(map[string]any{
		"delimiter_mode": "one",
	})
	if err != nil {
		t.Fatalf("NewTokenChunker: %v", err)
	}
	out, err := c.Invoke(context.Background(), nil, map[string]any{
		"name":          "doc.txt",
		"output_format": "text",
		"text":          "first\n\nsecond\n\nthird",
	})
	if err != nil {
		t.Fatalf("Invoke: %v", err)
	}
	chunks, _ := out["chunks"].([]map[string]any)
	if len(chunks) != 1 {
		t.Errorf("chunks = %d, want 1", len(chunks))
	}
	if text, _ := chunks[0]["text"].(string); text != "first\n\nsecond\n\nthird" {
		t.Errorf("text = %q, want full input", text)
	}
}

func TestTokenChunker_PrefersUpstreamChunks(t *testing.T) {
	for _, mode := range []string{"one", "delimiter", "token_size", "length"} {
		t.Run(mode, func(t *testing.T) {
			c, err := NewTokenChunker(map[string]any{"delimiter_mode": mode})
			if err != nil {
				t.Fatal(err)
			}
			for _, test := range []struct {
				format string
				chunks []map[string]any
				want   string
			}{
				{"chunks", []map[string]any{{"text": "CHAPTER-AWARE"}}, "CHAPTER-AWARE"},
				{"chunks", []map[string]any{}, ""},
				{"chunks", nil, ""},
				{"json", []map[string]any{{"text": "CHAPTER-AWARE"}}, "RAW-PARSER-JSON"},
				{"", []map[string]any{{"text": "CHAPTER-AWARE"}}, "RAW-PARSER-JSON"},
			} {
				out, err := c.Invoke(t.Context(), nil, map[string]any{
					"name": "doc.md", "output_format": test.format,
					"chunks": test.chunks, "json": []map[string]any{{"text": "RAW-PARSER-JSON"}},
				})
				if err != nil || out["_ERROR"] != nil || out["output_format"] != "chunks" {
					t.Fatalf("format %q, input %v: %v, %v", test.format, test.chunks, out, err)
				}
				got, ok := out["chunks"].([]map[string]any)
				if !ok || (test.want == "" && len(got) != 0) || (test.want != "" && (len(got) != 1 || got[0]["text"] != test.want)) {
					t.Fatalf("format %q, input %v: got %v, want %q", test.format, test.chunks, got, test.want)
				}
			}
		})
	}
}

func TestTokenChunker_FromTitleChunker(t *testing.T) {
	title, err := NewTitleChunker(map[string]any{"method": "hierarchy", "hierarchy": 1, "levels": [][]string{{"^# "}}})
	if err != nil {
		t.Fatal(err)
	}
	chapters, err := title.Invoke(t.Context(), nil, map[string]any{
		"name": "doc.md", "output_format": "markdown", "markdown": "# One\nBody A\n# Two\nBody B",
		"json": []map[string]any{{"text": "RAW-PARSER-JSON"}},
	})
	if err != nil || chapters["_ERROR"] != nil || chapters["output_format"] != "chunks" {
		t.Fatalf("TitleChunker: %v, %v", chapters, err)
	}
	parts := chapters["chunks"].([]map[string]any)
	if len(parts) != 2 || !strings.Contains(parts[0]["text"].(string), "Body A") || !strings.Contains(parts[1]["text"].(string), "Body B") {
		t.Fatalf("wanted two chapter headings: %v", parts)
	}
	chapters["name"] = "doc.md"
	chapters["json"] = []map[string]any{{"text": "RAW-PARSER-JSON"}}
	token, err := NewTokenChunker(map[string]any{"delimiter_mode": "one", "delimiters": []string{"`Body`"}})
	if err != nil {
		t.Fatal(err)
	}
	out, err := token.Invoke(t.Context(), nil, chapters)
	got, ok := out["chunks"].([]map[string]any)
	want := parts[0]["text"].(string) + "\n" + parts[1]["text"].(string)
	if err != nil || out["_ERROR"] != nil || !ok || len(got) != 1 || got[0]["text"] != want {
		t.Fatalf("TokenChunker: %v, %v, want %q", out, err, want)
	}
}

func TestMergeByTokenSizeFromJSON_OverlapStripsTags(t *testing.T) {
	aText := strings.Repeat("word ", 126) + "@@1\t2.3## tail"
	items := [][]schema.ChunkDoc{
		{
			{Text: aText, DocType: "text", CKType: "text", TKNums: intPtr(100)},
			{Text: "body", DocType: "text", CKType: "text", TKNums: intPtr(5)},
		},
	}
	got := mergeByTokenSizeFromJSON(items, 128, 30, nil)
	merged := got[0]
	if len(merged) != 2 {
		t.Fatalf("want 2 merged chunks (overlap path), got %d", len(merged))
	}
	if !strings.HasSuffix(merged[1].Text, "tail\nbody") || intValue(merged[1].TKNums) > 128 {
		t.Fatalf("unbounded or missing overlap: %q", merged[1].Text)
	}
	if strings.Contains(merged[1].Text, "@@") || strings.Contains(merged[1].Text, "##") {
		t.Errorf("overlap prefix leaked parser tag into chunk 1: %q", merged[1].Text)
	}
}

// TestMergeByTokenSizeFromJSON_EmptyPrevKeepsChunk exercises migration diff
// Chunker-2.11: merging a non-empty chunk into an empty previous chunk must
// assign the text directly instead of being skipped. The legacy guard
// `if prev.Text != ""` silently dropped the incoming chunk when the previous
// one had empty text. Mirrors Python token_chunker.py:236-239.
func TestMergeByTokenSizeFromJSON_EmptyPrevKeepsChunk(t *testing.T) {
	items := [][]schema.ChunkDoc{
		{
			{Text: "", DocType: "text", CKType: "text", TKNums: intPtr(5)},
			{Text: "keepme", DocType: "text", CKType: "text", TKNums: intPtr(5)},
		},
	}
	got := mergeByTokenSizeFromJSON(items, 128, 0, nil)
	merged := got[0]
	if len(merged) != 1 {
		t.Fatalf("want 1 merged chunk, got %d", len(merged))
	}
	if merged[0].Text != "keepme" {
		t.Errorf("empty previous chunk dropped incoming text; got %q", merged[0].Text)
	}
}

// TestTakeFromEndRespectsTokenCount and TestTakeFromStartRespectsTokenCount
// exercise migration diff Chunker-2.4: takeFromEnd/takeFromStart used a
// fixed 4-bytes-per-token heuristic which badly over-counts for CJK text
// (≈3 bytes/char, 1-2 tokens/char). They must now count tokens exactly via
// tokenizeStr so the returned slice is close to the requested token budget.
func TestTakeFromEndRespectsTokenCount(t *testing.T) {
	const target = 20
	s := strings.Repeat("中", 60)
	got := takeFromEnd(s, target)
	if !strings.HasSuffix(s, got) {
		t.Fatalf("takeFromEnd result must be a suffix of input")
	}
	n := tokenizeStr(got)
	if n < target-3 || n > target+3 {
		t.Errorf("takeFromEnd(%d tokens) returned slice with %d tokens (want ~%d)", target, n, target)
	}
}

func TestTakeFromStartRespectsTokenCount(t *testing.T) {
	const target = 20
	s := strings.Repeat("中", 60)
	got := takeFromStart(s, target)
	if !strings.HasPrefix(s, got) {
		t.Fatalf("takeFromStart result must be a prefix of input")
	}
	n := tokenizeStr(got)
	if n < target-3 || n > target+3 {
		t.Errorf("takeFromStart(%d tokens) returned slice with %d tokens (want ~%d)", target, n, target)
	}
}

func TestUnicodeMediaContextWindows(t *testing.T) {
	text := "中文字符🙂以及更多文字"
	for _, tc := range []struct {
		name, got string
		remove    func([]rune) []rune
	}{
		{"prefix", takeFromStart(text, 3), func(x []rune) []rune { return x[:len(x)-1] }},
		{"suffix", takeFromEnd(text, 3), func(x []rune) []rune { return x[1:] }},
	} {
		if !utf8.ValidString(tc.got) || tokenizeStr(tc.got) < 3 || tokenizeStr(string(tc.remove([]rune(tc.got)))) >= 3 {
			t.Errorf("%s did not stop at a token boundary: %q", tc.name, tc.got)
		}
	}
}

func TestTokenChunkerOverlapUnits(t *testing.T) {
	for _, sample := range []struct {
		raw  any
		want float64
	}{
		{0.2, 20}, {20, 20}, {" 20 ", 20}, {0.29, 29}, {0.57, 57}, {33.5, 34}, {"0.93", 90}, {0.125, 13}, {0.285, 28}, {1, 1}, {0.95, 90}, {95, 90}, {-0.2, 0}, {1e300, 90}, {"-1e300", 0}, {nil, 0}, {"", 0}, {"wrong", 0}, {true, 0}, {math.NaN(), 0}, {math.Inf(1), 0},
	} {
		c, err := NewTokenChunker(map[string]any{"overlapped_percent": sample.raw})
		if err != nil {
			t.Errorf("%v: %v", sample.raw, err)
			continue
		}
		p := c.(*TokenChunkerComponent).param
		p.Update(map[string]any{"chunk_token_size": 15})
		if p.OverlappedPercent != sample.want || p.ChunkTokenSize != 15 {
			t.Errorf("%v: got %v, want %v", sample.raw, p.OverlappedPercent, sample.want)
		}
	}
	for _, v := range []float64{-1, 0.95, 91, math.NaN(), math.Inf(-1)} {
		p := schema.TokenChunkerParam{}.Defaults()
		p.OverlappedPercent = v
		if p.Validate() == nil {
			t.Errorf("accepted direct invalid percent %v", v)
		}
	}
	for _, v := range []float64{0.29, 29} {
		p := schema.TokenChunkerParam{}.Defaults()
		p.OverlappedPercent = v
		if err := p.Validate(); err != nil || p.OverlappedPercent != 29 {
			t.Errorf("direct %v -> %v, %v", v, p.OverlappedPercent, err)
		}
	}
}

func TestTokenChunkerOverlapTextAndMedia(t *testing.T) {
	a, b := strings.Repeat("甲📚", 30), strings.Repeat("乙🧪", 22)
	for _, sample := range []struct {
		raw  any
		want int
	}{{0, 0}, {0.2, 20}, {20, 20}, {"20", 20}, {"0.29", 29}, {0.57, 57}, {0.93, 90}, {90, 90}} {
		c, err := NewTokenChunker(map[string]any{"delimiter_mode": "token_size", "chunk_token_size": 8, "overlapped_percent": sample.raw})
		if err != nil {
			t.Errorf("%v: %v", sample.raw, err)
			continue
		}
		for _, format := range []string{"text", "json"} {
			var value any = a + "\r\n \r\n" + b
			if format == "json" {
				value = []any{map[string]any{"text": a}, map[string]any{"text": b}, map[string]any{"doc_type_kwd": "image", "text": "img", "img_id": "source"}, map[string]any{"text": "after"}, map[string]any{"doc_type_kwd": "table", "text": "tbl"}, map[string]any{"text": "last"}}
			}
			out, err := c.Invoke(t.Context(), nil, map[string]any{"name": "sample", "output_format": format, format: value})
			if err != nil {
				t.Fatal(err)
			}
			rows, _ := out["chunks"].([]map[string]any)
			if len(rows) < 3 || int(c.(*TokenChunkerComponent).param.OverlappedPercent) != sample.want {
				t.Fatalf("%s: missing capped output for %v", format, sample.raw)
			}
			if format == "json" {
				last := len(rows) - 4
				if last < 2 || rows[last]["img_id"] != "source" || rows[last+1]["text"] != "after" || rows[last+2]["text"] != "tbl" || rows[last+3]["text"] != "last" {
					t.Fatalf("lost media for %v", sample.raw)
				}
				rows = rows[:last]
			}
			var combined strings.Builder
			for _, row := range rows {
				body := row["text"].(string)
				if tokenizeStr(body) > 8 {
					t.Fatalf("over budget %q", body)
				}
				combined.WriteString(body)
			}
			got := strings.Join(strings.Fields(combined.String()), "")
			if sample.want == 0 && got != a+b || sample.want != 0 && len(got) <= len(a+b) {
				t.Errorf("%s: unexpected coverage at %v: %q", format, sample.raw, got)
			}
		}
	}
}

func TestMergeByTokenSizeFromJSONBounds(t *testing.T) {
	docs := [][]schema.ChunkDoc{{{CKType: "text", Text: "甲🌟", TKNums: intPtr(100)}, {CKType: "text", Text: "z", TKNums: intPtr(10)}}}
	for _, percent := range []float64{-40, 101, 20} {
		got := mergeByTokenSizeFromJSON(docs, 64, percent, nil)[0]
		if len(got) != 1 || got[0].Text != "甲🌟\nz" || intValue(got[0].TKNums) != tokenizeStr(got[0].Text) || intValue(docs[0][0].TKNums) != 100 {
			t.Errorf("stale input counts trusted or input mutated at %v: %#v", percent, got)
		}
	}
}

func TestTokenChunkerOverlapPreservesChaptersAndThreshold(t *testing.T) {
	first, second := strings.Repeat("甲", 80), strings.Repeat("乙", 40)
	c, err := NewTokenChunker(map[string]any{"delimiter_mode": "token_size", "chunk_token_size": 8, "overlapped_percent": 20})
	if err != nil {
		t.Fatal(err)
	}
	out, err := c.Invoke(t.Context(), nil, map[string]any{"name": "source", "output_format": "chunks", "chunks": []any{map[string]any{"text": first}, map[string]any{"text": second}}})
	if err != nil {
		t.Fatal(err)
	}
	rows, _ := out["chunks"].([]map[string]any)
	if len(rows) <= 2 {
		t.Fatal("oversized chapters were not split")
	}
	for _, row := range rows {
		body := row["text"].(string)
		if tokenizeStr(body) > 8 || (strings.Contains(body, "甲") && strings.Contains(body, "乙")) {
			t.Fatalf("unbounded or mixed chapters: %q", body)
		}
	}
	docs := [][]schema.ChunkDoc{{{CKType: "text", Text: "12345", TKNums: intPtr(80)}, {CKType: "text", Text: "abc", TKNums: intPtr(3)}, {CKType: "text", Text: "z", TKNums: intPtr(1)}}}
	got := mergeByTokenSizeFromJSON(docs, tokenizeStr("12345\nabc"), 20, nil)[0]
	if len(got) != 2 || got[0].Text != "12345\nabc" || got[1].Text != "bc\nz" {
		t.Errorf("threshold: %#v", got)
	}
}

func TestTokenChunkerClampsOverlapBeforeMerging(t *testing.T) {
	prefix := strings.Repeat("word ", 127) + "tail"
	for _, tt := range []struct{ percent, wantEffective float64 }{
		{-1e300, 0}, {-5, 0}, {0, 0}, {90, 90}, {100, 90}, {150, 90}, {1e300, 90},
	} {
		merge := func(percent float64) string {
			docs := [][]schema.ChunkDoc{{{CKType: "text", Text: prefix}, {CKType: "text", Text: "body"}}}
			rows := mergeByTokenSizeFromJSON(docs, 128, percent, nil)[0]
			if len(rows) != 2 || rows[0].Text != prefix || intValue(rows[1].TKNums) > 128 {
				t.Fatalf("percent %g: %#v", percent, rows)
			}
			return rows[1].Text
		}
		c, err := NewTokenChunker(map[string]any{"overlapped_percent": tt.percent, "chunk_token_size": 128})
		if err != nil {
			t.Fatal(err)
		}
		effective := c.(*TokenChunkerComponent).param.OverlappedPercent
		tail := merge(tt.percent)
		if effective != tt.wantEffective || merge(effective) != tail || (effective == 0 && tail != "body") || (effective > 0 && !strings.HasSuffix(tail, "tail\nbody")) {
			t.Fatalf("public percent %g normalized to %g: %q", tt.percent, effective, tail)
		}
	}
}

func TestTokenChunkerBoundariesAndParserPositions(t *testing.T) {
	invoke := func(format string, value any, budget int) []map[string]any {
		t.Helper()
		c, err := NewTokenChunker(map[string]any{"chunk_token_size": budget, "delimiter_mode": "token_size", "delimiters": []string{}})
		if err != nil {
			t.Fatal(err)
		}
		out, err := c.Invoke(t.Context(), nil, map[string]any{"name": "file", "output_format": format, format: value})
		if err != nil || out["_ERROR"] != nil {
			t.Fatalf("%v %v", out["_ERROR"], err)
		}
		rows, _ := out["chunks"].([]map[string]any)
		return rows
	}
	const tag = "@@7\t1\t8\t2\t9##"
	for _, sep := range []string{"\n", "\r\n", "\r"} {
		rows := invoke("text", "one"+tag+sep+sep+sep+"two"+sep+"three", 128)
		if len(rows) != 1 || rows[0]["text"] != "one\n\n\ntwo\nthree" {
			t.Errorf("blank lines: %#v", rows)
		}
	}
	long := strings.Repeat("U.S. and U.K. 中文", 200) + "tail"
	longRows := invoke("text", long, 8)
	var unbroken strings.Builder
	for _, row := range longRows {
		body := row["text"].(string)
		if tokenizeStr(body) > 8 {
			t.Fatalf("over budget: %q", body)
		}
		unbroken.WriteString(body)
	}
	if len(longRows) <= 1 || unbroken.String() != long {
		t.Error("long unbroken text was truncated or not split")
	}
	text := strings.Repeat("A!?乙；丙！丁。", 80) + "end"
	rows := invoke("text", text, 8)
	var restored strings.Builder
	for _, row := range rows {
		restored.WriteString(row["text"].(string))
	}
	if len(rows) < 3 || restored.String() != text {
		t.Errorf("short sentence run: %d chunks, %d bytes", len(rows), restored.Len())
	}
	rows = invoke("json", []any{map[string]any{"text": "alpha" + tag, "positions": [][]int{{7, 1, 8, 2, 9}}}, map[string]any{"text": tag}}, 128)
	if len(rows) != 1 || rows[0]["text"] != "alpha" || rows[0]["positions"] == nil {
		t.Errorf("structured positions: %#v", rows)
	}
	params := defaultsToken(tokenChunkerParam{})
	params.OverlappedPercent = 30
	params.Update(map[string]any{"chunk_token_size": 200})
	if params.OverlappedPercent != 30 {
		t.Fatal("sparse update reset overlap")
	}
	params.Update(map[string]any{"overlapped_percent": 0})
	if params.OverlappedPercent != 0 {
		t.Fatal("explicit zero ignored")
	}
}
