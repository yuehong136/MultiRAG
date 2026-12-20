package utility

import (
	"encoding/hex"
	"strings"
	"testing"
)

func TestIdentifierAndAPITokenFormats(t *testing.T) {
	seen := make(map[string]bool)
	for range 100 {
		primary := GenerateAPIToken()
		if !strings.HasPrefix(primary, "multirag-") || len(primary) != len("multirag-")+43 {
			t.Fatal("unexpected primary token format")
		}
		for _, id := range []string{GenerateUUID(), GenerateToken(), GenerateBetaAPIToken()} {
			if raw, err := hex.DecodeString(id); err != nil || len(raw) != 16 || hex.EncodeToString(raw) != id || seen[id] || strings.HasPrefix(strings.TrimPrefix(primary, "multirag-"), id) {
				t.Fatal("expected independent lowercase hex IDs")
			}
			seen[id] = true
		}
	}
}
