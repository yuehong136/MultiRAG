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
	"fmt"
	"testing"
)

// tagChunksOf drives TagChunker.Invoke and returns the emitted chunk maps.
func tagChunksOf(t *testing.T, inputs map[string]any) []map[string]any {
	t.Helper()
	comp, err := NewTagChunker(nil)
	if err != nil {
		t.Fatalf("NewTagChunker: %v", err)
	}
	out, err := comp.Invoke(context.Background(), nil, inputs)
	if err != nil {
		t.Fatalf("TagChunker.Invoke: %v", err)
	}
	chunks, ok := out["chunks"].([]map[string]any)
	if !ok {
		t.Fatalf("chunks not []map[string]any: %T", out["chunks"])
	}
	return chunks
}

// tagKwdOf reads the tag_kwd field from a chunk map. After the
// ChunkDoc -> JSON -> map round-trip, the string slice arrives as
// []any, so we normalise it here.
func tagKwdOf(t *testing.T, m map[string]any) []string {
	t.Helper()
	raw, ok := m["tag_kwd"]
	if !ok {
		t.Fatalf("tag_kwd missing: %v", m)
	}
	arr, ok := raw.([]any)
	if !ok {
		t.Fatalf("tag_kwd not []any: %T", raw)
	}
	out := make([]string, 0, len(arr))
	for _, v := range arr {
		s, ok := v.(string)
		if !ok {
			t.Fatalf("tag_kwd entry not string: %T", v)
		}
		out = append(out, s)
	}
	return out
}

// TestTagChunker_TextTabDelimited ports tag.py's txt path: one chunk per
// content+tags row, content_with_weight = content, tag_kwd = comma-split
// (dots sanitsed) tags.
func TestTagChunker_TextTabDelimited(t *testing.T) {
	chunks := tagChunksOf(t, map[string]any{
		"name":          "tags.txt",
		"output_format": "text",
		"text":          "what is ragflow\tRAG,LLM\nhow to deploy\tGUIDE,ops.example",
	})
	if len(chunks) != 2 {
		t.Fatalf("want 2 chunks, got %d", len(chunks))
	}

	c0 := chunks[0]
	if got := c0["content_with_weight"]; got != "what is ragflow" {
		t.Errorf("chunk0 content_with_weight = %q", got)
	}
	tags0 := tagKwdOf(t, c0)
	if len(tags0) != 2 || tags0[0] != "RAG" || tags0[1] != "LLM" {
		t.Errorf("chunk0 tag_kwd = %v, want [RAG LLM]", tags0)
	}

	c1 := chunks[1]
	tags1 := tagKwdOf(t, c1)
	// "ops.example" -> "ops_example": dots are sanitsed for keyword storage.
	if len(tags1) != 2 || tags1[0] != "GUIDE" || tags1[1] != "ops_example" {
		t.Errorf("chunk1 tag_kwd = %v, want [GUIDE ops_example]", tags1)
	}
}

// TestTagChunker_TextCommaDelimited verifies comma wins when the file has
// no tab-structured rows (mirrors tag.py:detectDelimiter).
func TestTagChunker_TextCommaDelimited(t *testing.T) {
	chunks := tagChunksOf(t, map[string]any{
		"name":          "tags.csv",
		"output_format": "text",
		"text":          "what is ragflow,RAG\nhow to deploy,GUIDE",
	})
	if len(chunks) != 2 {
		t.Fatalf("want 2 chunks, got %d", len(chunks))
	}
	if got := chunks[0]["content_with_weight"]; got != "what is ragflow" {
		t.Errorf("chunk0 content_with_weight = %q", got)
	}
	tags0 := tagKwdOf(t, chunks[0])
	if len(tags0) != 1 || tags0[0] != "RAG" {
		t.Errorf("chunk0 tag_kwd = %v, want [RAG]", tags0)
	}
}

// TestTagChunker_HTMLTable ports the spreadsheet (xlsx/csv -> html table)
// path: first two <td> columns become content + tags.
func TestTagChunker_HTMLTable(t *testing.T) {
	html := "<table><tr><td>q1</td><td>a1,b1</td></tr><tr><td>q2</td><td>a2</td></tr></table>"
	chunks := tagChunksOf(t, map[string]any{
		"name":          "tags.xlsx",
		"output_format": "html",
		"html":          html,
	})
	if len(chunks) != 2 {
		t.Fatalf("want 2 chunks, got %d", len(chunks))
	}
	if got := chunks[0]["content_with_weight"]; got != "q1" {
		t.Errorf("chunk0 content_with_weight = %q", got)
	}
	tags0 := tagKwdOf(t, chunks[0])
	if len(tags0) != 2 || tags0[0] != "a1" || tags0[1] != "b1" {
		t.Errorf("chunk0 tag_kwd = %v, want [a1 b1]", tags0)
	}
}

func TestTagChunkerQuotedRecords(t *testing.T) {
	const source = "\ufeffprefix\r\n\"RAG,\r\n\"\"guide\"\"\",\"RAG,ops.example\"\r\ncontinuation\r\nsecond,tag"
	for _, name := range []string{"tags.csv", "tags.txt"} {
		rows := tagChunksOf(t, map[string]any{"name": name, "output_format": "text", "text": source})
		if len(rows) != 2 || rows[0]["content_with_weight"] != "prefix\nRAG,\n\"guide\"" || rows[1]["content_with_weight"] != "continuation\nsecond" {
			t.Fatalf("%s records: %+v", name, rows)
		}
		if tags := tagKwdOf(t, rows[0]); len(tags) != 2 || tags[0] != "RAG" || tags[1] != "ops_example" {
			t.Fatalf("tags: %v", tags)
		}
	}
	rows := tagChunksOf(t, map[string]any{"name": "tags.txt", "output_format": "text", "text": "first\t\"literal\nsecond\tcorrect"})
	if len(rows) != 2 || tagKwdOf(t, rows[0])[0] != "\"literal" || rows[1]["content_with_weight"] != "second" {
		t.Fatalf("tab records: %+v", rows)
	}
}

func TestTagChunkerPhysicalStartLines(t *testing.T) {
	for _, tc := range []struct {
		fmt     string
		source  any
		indices []int
	}{
		{"text", "\nstart\nsecond\nthird\ttag\n\nnext\ta.b", []int{1, 5}},
		{"markdown", "\ufeff\n\"first\nitem\",tag\n\n\"raw\r\nline\",extra,column\nnext,a.b", []int{1, 6}},
		{"html", "<table><tr><td>bad</td></tr><tr><td>abc</td><td>a.b</td></tr></table>", []int{1}},
		{"json", []map[string]any{{"text": "\n\nabc\ta.b"}}, []int{2}},
	} {
		rows := tagChunksOf(t, map[string]any{"name": "doc", "output_format": tc.fmt, tc.fmt: tc.source})
		if len(rows) != len(tc.indices) {
			t.Fatalf("%s: %v", tc.fmt, rows)
		}
		for i, index := range tc.indices {
			if fmt.Sprint(rows[i]["top_int"]) != fmt.Sprintf("[%d]", index) {
				t.Errorf("%s %d: %v", tc.fmt, index, rows[i])
			}
		}
		if fmt.Sprint(tagKwdOf(t, rows[len(rows)-1])) != "[a_b]" {
			t.Errorf("last tags: %v", rows)
		}
	}
}

func TestTagChunkerTabQuotedRecords(t *testing.T) {
	const source = "\ufeff\r\n\"a\tb,\r\n\"\"quoted\"\"\"\t\"news,ops.example\"\r\nprefix\r\nsecond\tplain,tag\r\n"
	rows := tagChunksOf(t, map[string]any{"name": "labels.csv", "output_format": "text", "text": source})
	if len(rows) != 2 || rows[0]["content_with_weight"] != "a\tb,\n\"quoted\"" || rows[1]["content_with_weight"] != "prefix\nsecond" ||
		fmt.Sprint(tagKwdOf(t, rows[0])) != "[news ops_example]" || fmt.Sprint(tagKwdOf(t, rows[1])) != "[plain tag]" ||
		fmt.Sprint(rows[0]["top_int"]) != "[1]" || fmt.Sprint(rows[1]["top_int"]) != "[3]" {
		t.Fatal(rows)
	}
}
