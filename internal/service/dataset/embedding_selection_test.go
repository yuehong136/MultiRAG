package dataset

import (
	"errors"
	"testing"

	"multirag/internal/entity"
	coresvc "multirag/internal/service"
)

func TestDatasetEmbeddingModels(t *testing.T) {
	for _, tc := range []struct {
		a, b  string
		mixed bool
	}{
		{"", "", false},
		{"embed@one@provider", "embed@two@other", false},
		{"embed@provider", "embed", false},
		{"embed@revision@one@provider", "embed@revision@two@provider", false},
		{"embed@revision@one@provider", "embed@other@one@provider", true},
		{"embed", "", true}, {"", "embed", true}, {"embed", "other", true},
	} {
		kbs := []*entity.Knowledgebase{{EmbdID: tc.a}, {EmbdID: tc.b}}
		got, err := coresvc.ValidateDatasetEmbeddingModels(t.Context(), kbs, nil, false)
		if tc.mixed && !errors.Is(err, coresvc.ErrMixedEmbeddingModels) || !tc.mixed && (err != nil || got != tc.a) {
			t.Fatalf("%+v got %q %v", tc, got, err)
		}
	}
	if got, err := coresvc.ValidateDatasetEmbeddingModels(t.Context(), []*entity.Knowledgebase{{}, {}}, nil, true); err != nil || got != "" {
		t.Fatalf("lexical retrieval tried to bind a default: %q %v", got, err)
	}
}
