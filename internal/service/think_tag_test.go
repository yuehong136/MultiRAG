package service

import (
	"slices"
	"strings"
	"testing"
)

func TestAfter10bbeThinkTagsAtEverySplit(t *testing.T) {
	raw := "before <think>private <think>nested</think> thought</think> visible <think>unclosed secret"
	for split := 0; split <= len(raw); split++ {
		var parser ThinkStreamState
		a, r := parser.Feed(raw[:split])
		b, s := parser.Feed(raw[split:])
		parser.Finish()
		if a+b != "before  visible " || r+s != "private nested thoughtunclosed secret" {
			t.Fatalf("split %d: visible=%q reasoning=%q", split, a+b, r+s)
		}
		if strings.Contains(a, "private") || strings.Contains(b, "secret") {
			t.Fatal("private content escaped")
		}
	}
	var parser ThinkStreamState
	var visible, thought strings.Builder
	for _, r := range "<think>中文思考</think>可见答案" {
		a, b := parser.Feed(string(r))
		visible.WriteString(a)
		thought.WriteString(b)
	}
	if visible.String() != "可见答案" || thought.String() != "中文思考" {
		t.Fatal(visible.String(), thought.String())
	}
	for _, raw := range []string{"<thi", "<think>hidden", "<think>hidden</thi", "<THINK>hidden"} {
		if answer := ExtractVisibleAnswer(raw); answer != "" {
			t.Fatalf("unclosed private tag exposed %q", answer)
		}
	}
}

func TestNextThinkDeltaTokenBatches(t *testing.T) {
	var state ThinkStreamState
	run := func(frame AnswerFrame, want ...ThinkDelta) {
		t.Helper()
		got := NextThinkDelta(&state, frame, 16)
		if !slices.Equal(got, want) {
			t.Fatalf("got %#v want %#v", got, want)
		}
	}
	run(AnswerFrame{ReasoningContent: "思"}, ThinkDelta{ThinkDeltaMarker, thinkOpen})
	run(AnswerFrame{ReasoningContent: "思考"})
	run(AnswerFrame{ReasoningContent: "思考", Answer: "甲"}, ThinkDelta{ThinkDeltaText, "思考"}, ThinkDelta{ThinkDeltaMarker, thinkClose}, ThinkDelta{ThinkDeltaText, "甲"})
	run(AnswerFrame{ReasoningContent: "思考", Answer: "甲乙"})
	run(AnswerFrame{ReasoningContent: "思考", Answer: "甲乙丙"})
	run(AnswerFrame{ReasoningContent: "思考", Answer: "甲乙丙"})
	if got := FlushRemaining(&state); !slices.Equal(got, []ThinkDelta{{ThinkDeltaText, "乙丙"}}) || len(FlushRemaining(&state)) != 0 {
		t.Fatal(got)
	}
	run(AnswerFrame{Answer: "citation replacement"})
	run(AnswerFrame{ReasoningContent: "思考。"}, ThinkDelta{ThinkDeltaMarker, thinkOpen})
	if got := FlushRemaining(&state); !slices.Equal(got, []ThinkDelta{{ThinkDeltaText, "。"}, {ThinkDeltaMarker, thinkClose}}) {
		t.Fatal(got)
	}
}

func TestNextThinkDeltaRepeatedTokens(t *testing.T) {
	var state ThinkStreamState
	first := NextThinkDelta(&state, AnswerFrame{Answer: "ha"}, 1)
	second := NextThinkDelta(&state, AnswerFrame{Answer: "haha"}, 1)
	if !slices.Equal(first, []ThinkDelta{{ThinkDeltaText, "ha"}}) || !slices.Equal(first, second) || len(FlushRemaining(&state)) != 0 {
		t.Fatal(first, second)
	}
}
