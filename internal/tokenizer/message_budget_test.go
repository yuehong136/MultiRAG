package tokenizer

import (
	"slices"
	"strings"
	"testing"
	"unicode/utf8"
)

func TestTrimContentToTokenLimitUnicode(t *testing.T) {
	const text = "界😀🙂日本語 hello"
	for n := -1; n <= NumTokensFromString(text)+1; n++ {
		got := TrimContentToTokenLimit(text, n)
		if !utf8.ValidString(got) || !strings.HasPrefix(text, got) || NumTokensFromString(got) > max(n, 0) {
			t.Fatalf("limit %d produced %q", n, got)
		}
		if n >= NumTokensFromString(text) && text != got {
			t.Fatalf("changed exact fit %q", got)
		}
	}
}

func TestMessageTokenLimits(t *testing.T) {
	for _, tc := range []struct {
		costs  []MessageCost
		window int
		want   []int
	}{
		{[]MessageCost{{System: true, Tokens: 85}, {Tokens: 300}, {Tokens: 15}}, 100, []int{82, -1, 15}},
		{[]MessageCost{{System: true, Tokens: 60}, {Tokens: 80}}, 100, []int{60, 37}},
		{[]MessageCost{{System: true, Tokens: 30}, {System: true, Tokens: 20}, {Tokens: 100}}, 100, []int{30, 20, 47}},
		{[]MessageCost{{Tokens: 50, Fixed: 100}, {Tokens: 10}}, 100, []int{-1, 10}},
		{[]MessageCost{{Tokens: 9999}}, 0, []int{7946}},
		{[]MessageCost{{Tokens: 9999}}, -1, []int{7946}},
	} {
		got, err := MessageTokenLimits(tc.costs, tc.window, 0)
		if err != nil || !slices.Equal(got, tc.want) {
			t.Fatalf("%+v => %v, %v", tc, got, err)
		}
	}
	if _, err := MessageTokenLimits([]MessageCost{{Tokens: 1}}, 4, 4); err == nil {
		t.Fatal("overhead exceeds window")
	}
}
