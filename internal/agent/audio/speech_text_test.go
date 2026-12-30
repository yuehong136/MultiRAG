package audio

import (
	"strings"
	"testing"
)

func TestSpeechText(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{"<think>never say this</think><b>answer</b>", "answer"},
		{"<think>only a thought", ""},
		{"private</THINK>\nanswer", "answer"},
		{"a < 3 and 4 > 1. a<b>c x<value>y", "a < 3 and 4 > 1. a<b>c x<value>y"},
		{"a&lt;b&gt;c", "a&lt;b&gt;c"},
		{"<i>x<b>unclosed <B>bold</b></I>y", "x<b>unclosed boldy"},
		{`<b title="a > b">first</b><br><span x='c > d'>second</span><br/>`, "first second"},
		{"a</b>c <b title=\"unfinished", "a</b>c <b title=\"unfinished"},
		{"<b></b><hr/>🙂\xff\x00 \t\n", ""},
		{"\xff知\xc3é\xe7\x9f�", "知é�"},
		{"<b>" + strings.Repeat("aé知𐐀", 126) + "</b>", strings.Repeat("aé知𐐀", 125)},
	} {
		if got := SpeechText(tc.in); got != tc.want {
			t.Errorf("SpeechText(%q)=%q, want %q", tc.in, got, tc.want)
		}
	}
}
