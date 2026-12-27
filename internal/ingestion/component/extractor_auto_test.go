package component

import (
	"errors"
	"multirag/internal/tokenizer"
	"reflect"
	"strings"
	"testing"
)

func TestExtractorDisabled(t *testing.T) {
	inv := withStubChatInvoker(t)
	c, err := NewExtractorComponent(map[string]any{"llm_id": "unused"})
	if err != nil {
		t.Fatal(err)
	}
	for _, chunks := range [][]map[string]any{{}, {{"text": "existing"}}} {
		out, err := c.Invoke(t.Context(), nil, map[string]any{"chunks": chunks})
		if err != nil || !reflect.DeepEqual(out["chunks"], chunks) || inv.Calls() != 0 {
			t.Fatalf("unexpected output %v: %v", out, err)
		}
	}
}

func TestExtractorAutoTerms(t *testing.T) {
	requireTokenizerPool(t)
	inv := withStubChatInvoker(t, stubResponse{Prompt: "keywords", Content: "<think>ignore</think>a，b;c"}, stubResponse{Prompt: "questions", Content: "One, two?\n\nSecond?\nThird?"})
	c, err := NewExtractorComponent(map[string]any{"auto_keywords": 2.0, "auto_questions": 2})
	if err != nil {
		t.Fatal(err)
	}
	orig := []map[string]any{{"text": "  ", "content_with_weight": "body"}, {"text": "keep", "important_kwd": []string{}, "question_kwd": []string{"saved"}}, {"text": ""}}
	out, err := c.Invoke(t.Context(), nil, map[string]any{"chunks": orig})
	if err != nil {
		t.Fatal(err)
	}
	got := out["chunks"].([]map[string]any)
	if len(got) != 3 || !reflect.DeepEqual(orig[1:], got[1:]) || len(orig[0]) != 2 || inv.Calls() != 2 {
		t.Fatal(got, orig, inv.Calls())
	}
	if !reflect.DeepEqual(got[0]["important_kwd"], []string{"a", "b"}) || !reflect.DeepEqual(got[0]["question_kwd"], []string{"One, two?", "Second?"}) {
		t.Fatal(got[0])
	}
	if got[0]["important_tks"] == nil || got[0]["question_tks"] == nil || !strings.Contains(inv.lastReq.Messages[0].Content, "body") {
		t.Fatal("missing tokens or source")
	}
}

func TestExtractorAutoAndCustom(t *testing.T) {
	requireTokenizerPool(t)
	inv := withStubChatInvoker(t, stubResponse{Content: "**ERROR** unavailable"}, stubResponse{Content: "custom result"})
	c, err := NewExtractorComponent(map[string]any{"field_name": "summary", "auto_keywords": 2, "sys_prompt": "Summarize", "prompts": []any{map[string]any{"role": "user", "content": "Topic"}}})
	if err != nil {
		t.Fatal(err)
	}
	out, err := c.Invoke(t.Context(), nil, map[string]any{"chunks": []map[string]any{{"content_with_weight": "paragraph"}}})
	if err != nil {
		t.Fatal(err)
	}
	row := out["chunks"].([]map[string]any)[0]
	if row["summary"] != "custom result" || row["important_kwd"] != nil || inv.Calls() != 2 || !strings.Contains(inv.lastReq.Messages[1].Content, "paragraph") {
		t.Fatal(row)
	}
}

func TestExtractorAutoFailureLeavesSourceUntouched(t *testing.T) {
	requireTokenizerPool(t)
	failure := errors.New("HTTP 403 provider offline")
	withStubChatInvoker(t, stubResponse{Content: "a"}, stubResponse{Err: failure})
	c, err := NewExtractorComponent(map[string]any{"auto_keywords": 1, "auto_questions": 1})
	if err != nil {
		t.Fatal(err)
	}
	source := []map[string]any{{"text": "body"}}
	if _, err := c.Invoke(t.Context(), nil, map[string]any{"chunks": source}); !errors.Is(err, failure) || len(source[0]) != 1 {
		t.Fatal(err, source)
	}
}

func TestExtractorWebPrompt(t *testing.T) {
	component, err := NewExtractorComponent(map[string]any{"field_name": "summary", "prompts": "Summarize this text"})
	if err != nil || component.(*ExtractorComponent).Param.Prompt != "Summarize this text" {
		t.Fatalf("string prompt lost: %#v %v", component, err)
	}
}

func TestExtractorRejectsMalformedInput(t *testing.T) {
	if _, err := NewExtractorComponent(map[string]any{"field_name": false}); err == nil {
		t.Fatal("accepted a non-string destination")
	}
	c, err := NewExtractorComponent(nil)
	if err != nil {
		t.Fatal(err)
	}
	for _, input := range []any{"text", []any{map[string]any{"text": "first"}, false}, []map[string]any{nil}} {
		if _, err := c.Invoke(t.Context(), nil, map[string]any{"chunks": input, "json": []any{}}); err == nil {
			t.Fatalf("silently discarded malformed chunks %#v", input)
		}
	}
}

func TestExtractorUsesRequestLanguage(t *testing.T) {
	requireTokenizerPool(t)
	const sample = "fietsen huizen"
	want, err := tokenizer.New("Dutch").Tokenize(sample)
	if err != nil || want == "" {
		t.Fatal(want, err)
	}
	inv := withStubChatInvoker(t, stubResponse{Content: sample}, stubResponse{Content: sample})
	c, err := NewExtractorComponent(map[string]any{"auto_keywords": 1, "auto_questions": 1})
	if err != nil {
		t.Fatal(err)
	}
	out, err := c.Invoke(t.Context(), nil, map[string]any{"lang": "Dutch", "chunks": []map[string]any{{"text": "source"}}})
	if err != nil {
		t.Fatal(err)
	}
	row := out["chunks"].([]map[string]any)[0]
	if inv.Calls() != 2 || row["important_tks"] != want || row["question_tks"] != want {
		t.Fatalf("wanted %q in %#v", want, row)
	}
}

func TestExtractorContentPriorityAcrossPrompts(t *testing.T) {
	requireTokenizerPool(t)
	inv := withStubChatInvoker(t, stubResponse{Content: "topic"}, stubResponse{Content: "summary"})
	node, err := NewExtractorComponent(map[string]any{"auto_keywords": 1, "field_name": "summary", "prompt": "{Reader:One@chunks}"})
	if err != nil {
		t.Fatal(err)
	}
	source := []map[string]any{{"content_with_weight": "canonical $1", "text": "wrong"}}
	got, err := node.Invoke(t.Context(), nil, map[string]any{"chunks": source})
	if err != nil {
		t.Fatal(err)
	}
	rows := got["chunks"].([]map[string]any)
	last := inv.lastReq.Messages[len(inv.lastReq.Messages)-1].Content
	if inv.Calls() != 2 || last != "canonical $1" || rows[0]["summary"] != "summary" || len(source[0]) != 2 {
		t.Fatal(rows, last, source)
	}
}
