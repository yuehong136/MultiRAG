package audio

import (
	"regexp"
	"strings"
)

var speechTag = regexp.MustCompile(`(?i)<(/?)([a-z][a-z0-9:_-]*)(?:\s(?:"[^"]*"|'[^']*'|[^"'<>])*)?/?>`)
var speechThought = regexp.MustCompile(`(?i)</?think>`)
var speechNoise = regexp.MustCompile(`[\x00-\x08\x0B\x0C\x0E-\x1F\x7F\x{1F1E0}-\x{1F1FF}\x{1F300}-\x{1F64F}\x{1F680}-\x{1F6FF}\x{2700}-\x{27BF}\x{1F900}-\x{1F9FF}\x{1FA70}-\x{1FAFF}]`)

// SpeechText is the text sent to a voice for a model answer. Preserve the
// original answer for display and storage, including unpaired comparisons.
func SpeechText(answer string) string {
	text := strings.ToValidUTF8(answer, "")
	var visible strings.Builder
	cursor, thinking := 0, false
	for _, mark := range speechThought.FindAllStringIndex(text, -1) {
		if !thinking {
			visible.WriteString(text[cursor:mark[0]])
		}
		if text[mark[0]+1] == '/' {
			// Some models only delimit the end of the private thought.
			if !thinking {
				visible.Reset()
			}
			thinking = false
		} else {
			thinking = true
			visible.WriteByte(' ')
		}
		cursor = mark[1]
	}
	if !thinking {
		visible.WriteString(text[cursor:])
	}
	text = stripSpeechTags(visible.String())
	text = strings.Join(strings.Fields(speechNoise.ReplaceAllString(text, "")), " ")
	count := 0
	for i := range text {
		if count == 500 {
			return text[:i]
		}
		count++
	}
	return text
}

func stripSpeechTags(text string) string {
	tags := speechTag.FindAllStringSubmatchIndex(text, -1)
	if len(tags) == 0 {
		return text
	}
	opened := map[string][]int{}
	remove := make([]bool, len(tags))
	for i, m := range tags {
		name := strings.ToLower(text[m[4]:m[5]])
		if strings.HasSuffix(text[m[0]:m[1]], "/>") || name == "br" || name == "hr" {
			remove[i] = true
		} else if m[2] == m[3] {
			opened[name] = append(opened[name], i)
		} else if stack := opened[name]; len(stack) > 0 {
			remove[stack[len(stack)-1]], remove[i] = true, true
			opened[name] = stack[:len(stack)-1]
		}
	}
	var plain strings.Builder
	cursor := 0
	for i, m := range tags {
		if !remove[i] {
			continue
		}
		plain.WriteString(text[cursor:m[0]])
		if strings.EqualFold(text[m[4]:m[5]], "br") || strings.EqualFold(text[m[4]:m[5]], "hr") {
			plain.WriteByte(' ')
		}
		cursor = m[1]
	}
	plain.WriteString(text[cursor:])
	return plain.String()
}
