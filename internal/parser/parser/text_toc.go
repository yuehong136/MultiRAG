package parser

import (
	"regexp"
	"strings"
)

// Use the same character set and threshold as the Python parser. Sampling
// the first non-empty items keeps repeated runs on the same file stable.
var englishTOCText = regexp.MustCompile("^[`a-zA-Z0-9\\s.,':;/\"?<>!()-]+$")

func itemText(item map[string]any) string {
	text, _ := item["text"].(string)
	return strings.TrimSpace(text)
}

func isEnglishItems(items []map[string]any) bool {
	total, english := 0, 0
	for _, item := range items {
		text := itemText(item)
		if text == "" {
			continue
		}
		total++
		if englishTOCText.MatchString(text) {
			english++
		}
		if total == 200 {
			break
		}
	}
	return english*5 > total*4
}

func isTOCHeading(text string) bool {
	title, _, _ := strings.Cut(text, "@@")
	switch strings.ToLower(strings.Join(strings.Fields(title), "")) {
	case "contents", "目录", "目次", "tableofcontents", "致谢", "acknowledge":
		return true
	}
	return false
}

func tocPrefix(text string, english bool) string {
	if english {
		words := strings.Fields(text)
		return strings.Join(words[:min(2, len(words))], " ")
	}
	runes := []rune(text)
	return string(runes[:min(3, len(runes))])
}

// removeContentsTable keeps the original maps, including body heading
// types, media and position data. The repeated title starts the body and
// must itself survive. A missing match only consumes the first entry.
func removeContentsTable(items []map[string]any) []map[string]any {
	english := isEnglishItems(items)
	out := items[:0]
	for i := 0; i < len(items); {
		if !isTOCHeading(itemText(items[i])) {
			out = append(out, items[i])
			i++
			continue
		}
		i++
		for i < len(items) && itemText(items[i]) == "" {
			if items[i]["image"] != nil {
				out = append(out, items[i])
			}
			i++
		}
		if i == len(items) {
			break
		}
		prefix := tocPrefix(itemText(items[i]), english)
		i++
		for j := i; j < min(i+128, len(items)); j++ {
			if strings.HasPrefix(itemText(items[j]), prefix) {
				i = j
				break
			}
		}
	}
	return out
}
