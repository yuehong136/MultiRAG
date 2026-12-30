package tokenizer

import (
	"strings"
	"testing"
	"unicode/utf8"
)

func TestCL100KMatchesPython(t *testing.T) {
	for _, tc := range []struct {
		text string
		want int
	}{
		{"", 0},
		{"hello", 1},
		{"hello world", 2},
		{"hello, world!", 4},
		{"世界", 3},
		{"Hello 世界 🌍", 8},
		{"RAGFlow", 3},
		{"1234567890", 4},
		{"a  b", 3},
		{"hello\nworld", 3},
		{"user@example.com", 3},
		{"https://example.com/path?x=1", 9},
		{"func main() {}", 4},
		{"aaaaaaaaaa", 2},
		{"中文字符测试", 4},
		{"🚀🔥", 6},
		{"state-of-the-art", 4},
		{"\"quoted\"", 3},
		{"The quick brown fox jumps over the lazy dog.", 10},
		{"Café naïve résumé", 8},
		{"x² + y² = z²", 8},
		{"混合 English 和 中文 的 sentence。", 10},
		{"tokenization is the process of splitting text into tokens", 10},
		{"人工智能正在改变世界，这是毫无疑问的事实。", 25},
		{"SELECT * FROM users WHERE id = 1;", 10},
		{"こんにちは世界", 4},
		{"안녕하세요", 5},
	} {
		if got := NumTokensFromString(tc.text); got != tc.want {
			t.Errorf("NumTokensFromString(%q)=%d, want %d", tc.text, got, tc.want)
		}
	}
	text := strings.Repeat("Hello 世界 こんにちは 🚀 안녕하세요 ", 6)
	parts := SplitByTokenLimit(text, 7)
	if len(parts) < 2 || strings.Join(parts, "") != text {
		t.Fatal("split changed the original text")
	}
	for _, s := range parts {
		if !utf8.ValidString(s) || NumTokensFromString(s) > 7 {
			t.Fatalf("invalid split %q", s)
		}
	}
	if fragment := TrimContentToTokenLimit(text, 8); !utf8.ValidString(fragment) || !strings.HasPrefix(text, fragment) || NumTokensFromString(fragment) > 8 {
		t.Fatalf("invalid prefix %q", fragment)
	}
}
