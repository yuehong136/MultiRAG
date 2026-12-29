package agenticrag

import (
	"regexp"
	"strings"
)

var separator = regexp.MustCompile(`[,，;；、\n]+`)

func SearchTerms(query, keywords string) (string, []string) {
	terms := []string{}
	query = strings.Join(strings.Fields(query), " ")
	seen := map[string]bool{}
	for _, raw := range separator.Split(keywords, -1) {
		term := strings.Join(strings.Fields(raw), " ")
		if term == "" || seen[strings.ToLower(term)] {
			continue
		}
		seen[strings.ToLower(term)] = true
		terms = append(terms, term)
		if !strings.Contains(strings.ToLower(query), strings.ToLower(term)) {
			query += " " + term
		}
		if len(terms) >= 16 {
			break
		}
	}
	return query, terms
}

// Preview narrows only the model input. The citation still owns the full,
// unmodified chunk and source positions.
func Preview(content string, keywords []string) string {
	lines := strings.Split(content, "\n")
	var selected []string
	for _, line := range lines {
		for _, word := range keywords {
			if strings.Contains(strings.ToLower(line), strings.ToLower(word)) {
				selected = append(selected, line)
				break
			}
		}
	}
	if len(selected) > 0 {
		content = strings.Join(selected, "\n")
	}
	r := []rune(strings.TrimSpace(content))
	if len(r) <= 1200 {
		return string(r)
	}
	for n := 1199; n >= 800; n-- {
		if strings.ContainsRune("。？！!?\n", r[n]) || r[n] == '.' && (r[n+1] < '0' || r[n+1] > '9') {
			return string(r[:n+1])
		}
	}
	return string(r[:1200]) + "…"
}
