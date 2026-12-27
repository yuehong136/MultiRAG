package dataset

import (
	"strings"
	"testing"

	"github.com/google/uuid"

	coresvc "multirag/internal/service"
	"multirag/internal/utility"
)

func TestDatasetIDAcceptsNewAndHistoricalEntities(t *testing.T) {
	historical, err := uuid.NewUUID()
	if err != nil {
		t.Fatal(err)
	}
	for _, id := range []string{historical.String(), utility.GenerateToken()} {
		normalized, err := coresvc.NormalizeDatasetID(id)
		if err != nil || len(normalized) != 32 || strings.Contains(normalized, "-") {
			t.Fatal(id, normalized, err)
		}
	}
	for _, id := range []string{"", uuid.Nil.String(), strings.Repeat("0", 32), "not-a-dataset", "9007199254740993"} {
		if _, err := coresvc.NormalizeDatasetID(id); err == nil {
			t.Fatal("invalid entity ID accepted", id)
		}
	}
}

func TestNormalizeDatasetIDAllVersions(t *testing.T) {
	for _, version := range "0123456789abcdef" {
		id := "018f42ce-5f00-" + string(version) + "b44-b337-43e18f115169"
		want := strings.ReplaceAll(id, "-", "")
		for _, raw := range []string{id, strings.ToUpper(id), want, strings.ToUpper(want)} {
			if got, err := coresvc.NormalizeDatasetID(raw); err != nil || got != want {
				t.Fatalf("%q => %q, %v", raw, got, err)
			}
		}
	}
}
