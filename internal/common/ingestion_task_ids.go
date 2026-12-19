package common

import (
	"strings"
	"unicode"
	"unicode/utf8"
)

// ValidIngestionTaskIDs enforces the database ID width and CLI token boundaries.
func ValidIngestionTaskIDs(ids []string) bool {
	if len(ids) == 0 || len(ids) > 100 {
		return false
	}
	seen := make(map[string]bool, len(ids))
	for _, id := range ids {
		if id == "" || utf8.RuneCountInString(id) > 32 || strings.ContainsRune(id, 0) || strings.IndexFunc(id, unicode.IsSpace) >= 0 || seen[id] {
			return false
		}
		seen[id] = true
	}
	return true
}
