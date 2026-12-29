package chunk

import (
	"regexp"
	"sort"
	"strings"
	"unicode"
	"unicode/utf8"
)

var wrappedDelimiter = regexp.MustCompile("`([^`]+)`")

func NormalizeTextNewlines(text string) string {
	return strings.ReplaceAll(strings.ReplaceAll(text, "\r\n", "\n"), "\r", "\n")
}

// ParseDelimiterField keeps explicitly wrapped separators intact for splitting.
func ParseDelimiterField(value string) []string {
	value = NormalizeTextNewlines(value)
	parts := []string{}
	seen := make(map[string]bool)
	add := func(item string) {
		if !seen[item] {
			seen[item] = true
			parts = append(parts, item)
		}
	}
	start := 0
	for _, loc := range wrappedDelimiter.FindAllStringIndex(value, -1) {
		for _, r := range value[start:loc[0]] {
			add(string(r))
		}
		add(value[loc[0]:loc[1]])
		start = loc[1]
	}
	for _, r := range value[start:] {
		add(string(r))
	}
	return parts
}

type DelimiterPattern struct {
	re      *regexp.Regexp
	wrapped map[string]bool
}

func (p *DelimiterPattern) HasCustomDelimiter() bool {
	return p != nil && len(p.wrapped) != 0
}

// CompileDelimiterPatternList treats each canvas item as a literal. A pair of
// backticks cannot span two items. Longer literals win on a shared prefix.
func CompileDelimiterPatternList(values []string) *DelimiterPattern {
	seen := make(map[string]bool)
	wrapped := make(map[string]bool)
	var parts []string
	for _, value := range values {
		items := []string{NormalizeTextNewlines(value)}
		if wrappedDelimiter.MatchString(value) {
			items = ParseDelimiterField(value)
		}
		for _, item := range items {
			if loc := wrappedDelimiter.FindStringSubmatchIndex(item); loc != nil && loc[0] == 0 && loc[1] == len(item) {
				item = item[loc[2]:loc[3]]
				wrapped[item] = true
			}
			if item != "" && !seen[item] {
				parts = append(parts, item)
				seen[item] = true
			}
		}
	}
	if len(parts) == 0 {
		return nil
	}
	sort.SliceStable(parts, func(i, j int) bool { return utf8.RuneCountInString(parts[i]) > utf8.RuneCountInString(parts[j]) })
	for i, literal := range parts {
		parts[i] = regexp.QuoteMeta(literal)
	}
	return &DelimiterPattern{re: regexp.MustCompile(strings.Join(parts, "|")), wrapped: wrapped}
}

// Split returns byte ranges in normalized text. Adjacent bare delimiters stay
// with their sentence. Wrapped delimiters and empty records disappear.
func (p *DelimiterPattern) Split(text string) [][2]int {
	var spans [][2]int
	start, end := 0, 0
	hasText := false
	emit := func(stop int) {
		left := start
		// When end has advanced past start, the span includes bare separators.
		// Trimming that span would drop literal whitespace delimiters.
		if len(p.wrapped) > 0 && end == start {
			raw := text[start:stop]
			left += len(raw) - len(strings.TrimLeftFunc(raw, unicode.IsSpace))
			stop = start + len(strings.TrimRightFunc(raw, unicode.IsSpace))
		}
		if left < stop {
			spans = append(spans, [2]int{left, stop})
		}
	}
	for _, loc := range p.re.FindAllStringIndex(text, -1) {
		if strings.TrimSpace(text[end:loc[0]]) != "" {
			if hasText {
				emit(end)
				start = end
			}
			hasText = true
		}
		if p.wrapped[text[loc[0]:loc[1]]] {
			if hasText {
				emit(loc[0])
			}
			start, hasText = loc[1], false
		}
		end = loc[1]
	}
	if strings.TrimSpace(text[end:]) != "" {
		if hasText {
			emit(end)
			start = end
		}
		hasText = true
	}
	if hasText {
		emit(len(text))
	}
	return spans
}

// JoinParagraphs returns the joined text and the byte start of each source.
// Newlines between parser rows must not break a literal split by a byte limit.
func JoinParagraphs(rows []string, p *DelimiterPattern) (string, []int) {
	var matches [][]int
	size := 0
	for _, row := range rows {
		size += len(row)
	}
	if p != nil {
		matches = p.re.FindAllStringIndex(strings.Join(rows, ""), -1)
	}
	starts := make([]int, len(rows))
	var text strings.Builder
	text.Grow(size)
	cursor := 0
	for i, row := range rows {
		for len(matches) > 0 && matches[0][1] <= cursor {
			matches = matches[1:]
		}
		crosses := len(matches) > 0 && matches[0][0] < cursor
		if i > 0 && !crosses && !strings.HasSuffix(rows[i-1], "\n") && !strings.HasPrefix(row, "\n") {
			text.WriteByte('\n')
		}
		starts[i] = text.Len()
		text.WriteString(row)
		cursor += len(row)
	}
	return text.String(), starts
}
