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
	"strings"
	"testing"

	"multirag/internal/agent/runtime"
	"multirag/internal/parser/parser"
)

func TestQAChunker_Registered(t *testing.T) {
	factory, _, _, ok := runtime.DefaultRegistry.Lookup("QAChunker")
	if !ok {
		t.Fatal("QAChunker not found in registry")
	}
	comp, err := factory("QAChunker", nil)
	if err != nil {
		t.Fatalf("factory failed: %v", err)
	}
	if comp == nil {
		t.Fatal("component is nil")
	}
}

func TestQAChunker_DelimiterTab(t *testing.T) {
	comp, err := NewQAChunker(map[string]any{"lang": "English"})
	if err != nil {
		t.Fatal(err)
	}
	inputs := map[string]any{
		"name":          "test.txt",
		"output_format": "text",
		"text":          "What is Go?\tGo is a programming language.",
	}
	out, err := comp.Invoke(context.Background(), nil, inputs)
	if err != nil {
		t.Fatalf("Invoke failed: %v", err)
	}
	chunks, _ := out["chunks"].([]map[string]any)
	if len(chunks) != 1 {
		t.Fatalf("expected 1 chunk, got %d", len(chunks))
	}
	chunk := chunks[0]
	cww, _ := chunk["content_with_weight"].(string)
	if cww != "Question: What is Go?\tAnswer: Go is a programming language." {
		t.Fatalf("unexpected content: %q", cww)
	}
}

func TestQAChunker_DelimiterComma(t *testing.T) {
	comp, err := NewQAChunker(map[string]any{"lang": "English"})
	if err != nil {
		t.Fatal(err)
	}
	inputs := map[string]any{
		"name":          "test.csv",
		"output_format": "text",
		"text":          "What is Rust?,Rust is a systems language.",
	}
	out, err := comp.Invoke(context.Background(), nil, inputs)
	if err != nil {
		t.Fatalf("Invoke failed: %v", err)
	}
	chunks, _ := out["chunks"].([]map[string]any)
	if len(chunks) != 1 {
		t.Fatalf("expected 1 chunk, got %d", len(chunks))
	}
	chunk := chunks[0]
	cww, _ := chunk["content_with_weight"].(string)
	if cww != "Question: What is Rust?\tAnswer: Rust is a systems language." {
		t.Fatalf("unexpected content: %q", cww)
	}
}

func TestQAChunker_Markdown(t *testing.T) {
	comp, err := NewQAChunker(map[string]any{"lang": "English"})
	if err != nil {
		t.Fatal(err)
	}
	inputs := map[string]any{
		"name":          "test.md",
		"output_format": "markdown",
		"markdown":      "# What is Go?\nGo is a programming language.\n\n# What is Rust?\nRust is a systems language.",
	}
	out, err := comp.Invoke(context.Background(), nil, inputs)
	if err != nil {
		t.Fatalf("Invoke failed: %v", err)
	}
	chunks, _ := out["chunks"].([]map[string]any)
	if len(chunks) != 2 {
		t.Fatalf("expected 2 chunks, got %d", len(chunks))
	}
}

func TestQAChunker_HTMLTable(t *testing.T) {
	comp, err := NewQAChunker(map[string]any{"lang": "English"})
	if err != nil {
		t.Fatal(err)
	}
	inputs := map[string]any{
		"name":          "test.xlsx",
		"output_format": "html",
		"html":          "<table><tr><td>Q1</td><td>A1</td></tr><tr><td>Q2</td><td>A2</td></tr></table>",
	}
	out, err := comp.Invoke(context.Background(), nil, inputs)
	if err != nil {
		t.Fatalf("Invoke failed: %v", err)
	}
	chunks, _ := out["chunks"].([]map[string]any)
	if len(chunks) != 2 {
		t.Fatalf("expected 2 chunks, got %d", len(chunks))
	}
}

func TestQAChunker_RmQAPrefix(t *testing.T) {
	comp, err := NewQAChunker(map[string]any{"lang": "English"})
	if err != nil {
		t.Fatal(err)
	}
	inputs := map[string]any{
		"name":          "test.txt",
		"output_format": "text",
		"text":          "Question: What is Go?\tAnswer: Go is a language.",
	}
	out, err := comp.Invoke(context.Background(), nil, inputs)
	if err != nil {
		t.Fatalf("Invoke failed: %v", err)
	}
	chunks, _ := out["chunks"].([]map[string]any)
	cww, _ := chunks[0]["content_with_weight"].(string)
	if cww != "Question: What is Go?\tAnswer: Go is a language." {
		t.Fatalf("prefix not stripped: %q", cww)
	}
}

func TestQAChunker_Empty(t *testing.T) {
	comp, err := NewQAChunker(map[string]any{"lang": "English"})
	if err != nil {
		t.Fatal(err)
	}
	inputs := map[string]any{
		"name":          "empty.txt",
		"output_format": "text",
		"text":          "",
	}
	out, err := comp.Invoke(context.Background(), nil, inputs)
	if err != nil {
		t.Fatalf("Invoke failed: %v", err)
	}
	chunks, _ := out["chunks"].([]map[string]any)
	if len(chunks) != 0 {
		t.Fatalf("expected 0 chunks, got %d", len(chunks))
	}
}

func TestQAChunker_CaseInsensitivePrefix(t *testing.T) {
	comp, err := NewQAChunker(map[string]any{"lang": "English"})
	if err != nil {
		t.Fatal(err)
	}
	inputs := map[string]any{
		"name":          "test.txt",
		"output_format": "text",
		"text":          "QUESTION: Hello\tANSWER: World",
	}
	out, err := comp.Invoke(context.Background(), nil, inputs)
	if err != nil {
		t.Fatalf("Invoke failed: %v", err)
	}
	chunks, _ := out["chunks"].([]map[string]any)
	if len(chunks) != 1 {
		t.Fatalf("expected 1 chunk, got %d", len(chunks))
	}
	cww, _ := chunks[0]["content_with_weight"].(string)
	if cww != "Question: Hello\tAnswer: World" {
		t.Fatalf("case-insensitive prefix not stripped: %q", cww)
	}
}

func TestQAChunker_PrefixRequiresColonOrTab(t *testing.T) {
	comp, err := NewQAChunker(map[string]any{"lang": "English"})
	if err != nil {
		t.Fatal(err)
	}
	inputs := map[string]any{
		"name":          "test.txt",
		"output_format": "text",
		"text":          "A language model is useful\tQ How does it work",
	}
	out, err := comp.Invoke(context.Background(), nil, inputs)
	if err != nil {
		t.Fatalf("Invoke failed: %v", err)
	}
	chunks, _ := out["chunks"].([]map[string]any)
	if len(chunks) != 1 {
		t.Fatalf("expected 1 chunk, got %d", len(chunks))
	}
	cww, _ := chunks[0]["content_with_weight"].(string)
	if cww != "Question: A language model is useful\tAnswer: Q How does it work" {
		t.Fatalf("space-only separator should not strip prefix: %q", cww)
	}
}

func TestQAChunker_HeadingNoTrailingSpace(t *testing.T) {
	comp, err := NewQAChunker(map[string]any{"lang": "English"})
	if err != nil {
		t.Fatal(err)
	}
	inputs := map[string]any{
		"name":          "test.md",
		"output_format": "markdown",
		"markdown":      "#Hello\nWorld\n",
	}
	out, err := comp.Invoke(context.Background(), nil, inputs)
	if err != nil {
		t.Fatalf("Invoke failed: %v", err)
	}
	chunks, _ := out["chunks"].([]map[string]any)
	if len(chunks) != 1 {
		t.Fatalf("expected 1 chunk, got %d", len(chunks))
	}
}

func TestQAChunker_ChineseLang(t *testing.T) {
	comp, err := NewQAChunker(map[string]any{"lang": "Chinese"})
	if err != nil {
		t.Fatal(err)
	}
	inputs := map[string]any{
		"name":          "test.txt",
		"output_format": "text",
		"text":          "什么是Go？\tGo是一种编程语言。",
	}
	out, err := comp.Invoke(context.Background(), nil, inputs)
	if err != nil {
		t.Fatalf("Invoke failed: %v", err)
	}
	chunks, _ := out["chunks"].([]map[string]any)
	if len(chunks) != 1 {
		t.Fatalf("expected 1 chunk, got %d", len(chunks))
	}
	cww, _ := chunks[0]["content_with_weight"].(string)
	if want := "问题：什么是Go？\t回答：Go是一种编程语言。"; cww != want {
		t.Fatalf("unexpected content: %q, want %q", cww, want)
	}
}

func TestQAChunker_MarkdownRendersHTML(t *testing.T) {
	comp, err := NewQAChunker(map[string]any{"lang": "English"})
	if err != nil {
		t.Fatal(err)
	}
	inputs := map[string]any{
		"name":          "test.md",
		"output_format": "markdown",
		"markdown":      "# Title\nThis is **bold** text.\n",
	}
	out, err := comp.Invoke(context.Background(), nil, inputs)
	if err != nil {
		t.Fatalf("Invoke failed: %v", err)
	}
	chunks, _ := out["chunks"].([]map[string]any)
	if len(chunks) != 1 {
		t.Fatalf("expected 1 chunk, got %d", len(chunks))
	}
	cww, _ := chunks[0]["content_with_weight"].(string)
	if !strings.Contains(cww, "<strong>bold</strong>") &&
		!strings.Contains(cww, "<b>bold</b>") {
		t.Fatalf("markdown not rendered to HTML: %q", cww)
	}
}

func TestQAChunkerQuotedRecords(t *testing.T) {
	const source = "first,one\n\"second,\nquestion\",\"two\t\"\"words\"\"\ncontinued\"\nthird,three"
	parsed := parser.NewCSVParser().ParseWithResult(t.Context(), "questions.csv", []byte(source))
	if parsed.Err != nil {
		t.Fatal(parsed.Err)
	}
	for _, sample := range []struct {
		format, content, answer string
	}{
		{parsed.OutputFormat, parsed.HTML, "two\t\"words\"\ncontinued"},
		{"text", source, "two\t\"words\"\ncontinued"},
		{"text", "first,one\n\"second,\nquestion\",two\ncontinuation\nthird,three", "two\ncontinuation"},
		{"text", "first\tone\n\"second,\nquestion\"\t\"two,\ncontinued\"\nthird\tthree", "two,\ncontinued"},
	} {
		node, err := NewQAChunker(map[string]any{"lang": "English"})
		if err != nil {
			t.Fatal(err)
		}
		result, err := node.Invoke(t.Context(), nil, map[string]any{"name": "questions.csv", "output_format": sample.format, sample.format: sample.content})
		if err != nil {
			t.Fatal(err)
		}
		chunks, _ := result["chunks"].([]map[string]any)
		want := []string{"Question: first\tAnswer: one", "Question: second,\nquestion\tAnswer: " + sample.answer, "Question: third\tAnswer: three"}
		if len(chunks) != len(want) {
			t.Fatalf("%s: unexpected rows %v", sample.format, chunks)
		}
		for i, row := range chunks {
			if row["content_with_weight"] != want[i] {
				t.Errorf("%s row %d: got %q want %q", sample.format, i, row["content_with_weight"], want[i])
			}
		}
	}
}

func TestQAChunkerTabLiteralQuote(t *testing.T) {
	got := extractQAText("first\t\"literal\nsecond\tcorrect")
	if len(got) != 2 || got[0].Answer != "\"literal" || got[1].Question != "second" || got[1].Answer != "correct" {
		t.Fatalf("tab records: %+v", got)
	}
}

func TestQAChunkerDefaultLanguageAndSource(t *testing.T) {
	c, err := NewQAChunker(nil)
	if err != nil {
		t.Fatal(err)
	}
	for _, sample := range []struct {
		format string
		input  any
		row    int
	}{
		{"text", "\nQ:: 示例？\tA：：回答", 1},
		{"markdown", "start\n# 示例？\n回答", 1},
		{"json", []map[string]any{{"text": "Q: 示例？\tA: 回答", "image": "img", "positions": [][]float64{{2, 1, 2, 3, 4}}, "_pdf_positions": [][]float64{{2, 1, 2, 3, 4}}}}, 0},
	} {
		out, err := c.Invoke(t.Context(), nil, map[string]any{"name": "contract.txt", "output_format": sample.format, sample.format: sample.input})
		if err != nil {
			t.Fatal(err)
		}
		rows := out["chunks"].([]map[string]any)
		if len(rows) != 1 {
			t.Fatalf("%s rows: %v", sample.format, out)
		}
		row := rows[0]
		expected := "问题：示例？\t回答：回答"
		if sample.format == "markdown" {
			expected = "问题：示例？\t回答：<p>回答</p>"
		}
		if row["content_with_weight"] != expected || fmt.Sprint(row["top_int"]) != fmt.Sprintf("[%d]", sample.row) {
			t.Errorf("wrong %s payload: %v", sample.format, row)
		}
		if sample.format == "json" && (row["image"] != "img" || fmt.Sprint(row["positions"]) != "[[2 1 2 3 4]]" || fmt.Sprint(row["_pdf_positions"]) != "[[2 1 2 3 4]]") {
			t.Errorf("source missing: %v", row)
		}
	}
}
