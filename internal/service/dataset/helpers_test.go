package dataset

import (
	"strings"
	"testing"

	coresvc "multirag/internal/service"
)

func TestDatasetEmbeddingReferenceSyntax(t *testing.T) {
	for _, ref := range []string{"", " ", "bare", "@provider", "model@", " @provider", "model@ ", strings.Repeat("f", 31)} {
		if err := validateDatasetEmbeddingModel(ref); err == nil {
			t.Fatalf("accepted invalid create model %q", ref)
		}
		if _, _, err := datasetUpdateEmbeddingID(coresvc.UpdateDatasetRequest{EmbeddingModel: &ref}); err == nil {
			t.Fatalf("accepted invalid update model %q", ref)
		}
	}
	for _, ref := range []string{strings.Repeat("9", 32), strings.Repeat("ab", 16), "model@instance@provider", "model@v2@east@provider"} {
		if err := validateDatasetEmbeddingModel(ref); err != nil {
			t.Fatal(ref, err)
		}
		if got, explicit, err := datasetUpdateEmbeddingID(coresvc.UpdateDatasetRequest{EmbeddingModel: &ref}); err != nil || !explicit || got != ref {
			t.Fatal(ref, got, err)
		}
	}
}
