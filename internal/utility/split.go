package utility

import (
	"regexp"
	"strings"
	"unicode/utf8"
)

var keywordSeparators = regexp.MustCompile("[,，;；、\\r\\n|]+")

// SplitKeywords matches Python split_and_sanitize_terms for the index's
// important_kwd field, including its UTF-8 byte and term-count limits.
func SplitKeywords(text string) []string {
	var result []string
	seen := make(map[string]bool)
	for _, part := range keywordSeparators.Split(text, -1) {
		part = strings.Trim(strings.Trim(strings.TrimSpace(part), "\""), "'")
		if len(part) > 256 {
			part = part[:256]
			for !utf8.ValidString(part) {
				part = part[:len(part)-1]
			}
			part = strings.TrimSpace(part)
		}
		if part == "" || seen[part] {
			continue
		}
		result = append(result, part)
		seen[part] = true
		if len(result) == 4096 {
			break
		}
	}
	return result
}

// SplitQuestions omits blank lines without treating punctuation as a separator.
func SplitQuestions(text string) []string {
	var result []string
	for _, line := range strings.Split(text, "\n") {
		if question := strings.TrimSpace(line); question != "" {
			result = append(result, question)
		}
	}
	return result
}
