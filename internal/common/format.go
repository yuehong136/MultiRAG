package common

import (
	"encoding/base64"
	"fmt"
	"github.com/cespare/xxhash/v2"
	"strings"
	"unicode/utf8"
)

func EncodeToBase64(value string) string {
	return base64.StdEncoding.EncodeToString([]byte(value))
}

func DecodeFromBase64(encoded string) (string, error) {
	// The standard decoder ignores CR and LF, even in strict mode. Path
	// identifiers must have exactly one canonical encoding.
	if strings.ContainsAny(encoded, "\r\n") {
		return "", fmt.Errorf("invalid base64 path encoding")
	}
	decoded, err := base64.StdEncoding.Strict().DecodeString(encoded)
	if err != nil {
		return "", err
	}
	if !utf8.Valid(decoded) || strings.ContainsRune(string(decoded), 0) {
		return "", fmt.Errorf("invalid base64 text")
	}
	return string(decoded), nil
}

// ChunkID matches Python xxh64.hexdigest(), including leading zeros.
func ChunkID(docID, text string) string {
	return fmt.Sprintf("%016x", xxhash.Sum64String(text+docID))
}

// IsValidString checks if a value is a non-empty string
func IsValidString(v interface{}) bool {
	str, ok := v.(string)
	return ok && str != ""
}
