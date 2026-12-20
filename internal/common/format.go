package common

import (
	"encoding/base64"
	"fmt"
	"math"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/cespare/xxhash/v2"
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

func FormatBytes(bytes int64) string {
	const (
		KB = 1024
		MB = KB * 1024
		GB = MB * 1024
		TB = GB * 1024
	)
	switch {
	case bytes >= TB:
		return fmt.Sprintf("%.1f TB", float64(bytes)/float64(TB))
	case bytes >= GB:
		return fmt.Sprintf("%.1f GB", float64(bytes)/float64(GB))
	case bytes >= MB:
		return fmt.Sprintf("%.1f MB", float64(bytes)/float64(MB))
	case bytes >= KB:
		return fmt.Sprintf("%.1f KB", float64(bytes)/float64(KB))
	default:
		return fmt.Sprintf("%d B", bytes)
	}
}

func FormatNumber(n int64) string {
	digits := strconv.FormatInt(n, 10)
	var out strings.Builder
	if n < 0 {
		out.WriteByte('-')
		digits = digits[1:]
	}
	for i := range digits {
		if i != 0 && (len(digits)-i)%3 == 0 {
			out.WriteByte(',')
		}
		out.WriteByte(digits[i])
	}
	return out.String()
}

func ParseBytesString(s string) int64 {
	s = strings.TrimSpace(strings.ToLower(s))
	if s == "" || s == "-" || s == "0" {
		return 0
	}

	var multiplier int64 = 1
	switch {
	case strings.HasSuffix(s, "tb"):
		multiplier = 1024 * 1024 * 1024 * 1024
		s = strings.TrimSuffix(s, "tb")
	case strings.HasSuffix(s, "gb"):
		multiplier = 1024 * 1024 * 1024
		s = strings.TrimSuffix(s, "gb")
	case strings.HasSuffix(s, "mb"):
		multiplier = 1024 * 1024
		s = strings.TrimSuffix(s, "mb")
	case strings.HasSuffix(s, "kb"):
		multiplier = 1024
		s = strings.TrimSuffix(s, "kb")
	case strings.HasSuffix(s, "b"):
		s = strings.TrimSuffix(s, "b")
	}

	s = strings.TrimSpace(s)
	if v, err := strconv.ParseInt(s, 10, 64); err == nil {
		if v < 0 || v > math.MaxInt64/multiplier {
			return 0
		}
		return v * multiplier
	}
	val, err := strconv.ParseFloat(s, 64)
	scaled := val * float64(multiplier)
	if err != nil || math.IsNaN(scaled) || scaled < 0 || scaled >= float64(math.MaxInt64) {
		return 0
	}
	return int64(scaled)
}

func FormatTime(t *int64) string {
	if t == nil {
		return "N/A"
	}
	return time.UnixMilli(*t).Format("2006-01-02 15:04:05")
}
