package utility

import (
	"fmt"
	"slices"
	"strings"
	"testing"
)

func TestSplitKeywords(t *testing.T) {
	for input, want := range map[string][]string{"a, ,b": {"a", "b"}, "a，\t,b": {"a", "b"}, " , , ": nil, "kw1,  ,kw2": {"kw1", "kw2"}, "": nil, ",，;；、\r\n": nil, "a,b;c": {"a", "b", "c"}, "a|| b；'c'、 d，a;; \r\ne|f": {"a", "b", "c", "d", "e", "f"}, strings.Repeat("词", 90): {strings.Repeat("词", 85)}} {
		got := SplitKeywords(input)
		if !slices.Equal(got, want) || (want == nil && got != nil) {
			t.Errorf("%q = %q want %q", input, got, want)
		}
	}
	var many strings.Builder
	for i := 0; i < 5000; i++ {
		fmt.Fprintf(&many, "%d,", i)
	}
	if got := SplitKeywords(many.String()); len(got) != 4096 || got[4095] != "4095" {
		t.Fatal("keyword limit")
	}
}

func TestSplitQuestions(t *testing.T) {
	if got := SplitQuestions("Q1\r\n\n Q2 \nQ3?\n"); !slices.Equal(got, []string{"Q1", "Q2", "Q3?"}) {
		t.Fatal(got)
	}
	if SplitQuestions("") != nil || SplitQuestions(" \r\n") != nil {
		t.Fatal("blank questions")
	}
	if got := SplitQuestions("one"); len(got) != 1 || got[0] != "one" {
		t.Fatal(got)
	}
}
